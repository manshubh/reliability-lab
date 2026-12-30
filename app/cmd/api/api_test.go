package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	_ "github.com/jackc/pgx/v5/stdlib" // the "pgx" database/sql driver, for the migrations
	"github.com/prometheus/client_golang/prometheus"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/pgtest"
	"reliability-lab/app/internal/schema"
	"reliability-lab/app/internal/telemetry"
)

var pg *pgtest.Server

// Every test gets a database with the whole schema, the catalog included.
func TestMain(m *testing.M) {
	os.Exit(pgtest.Run(m, &pg, migrate))
}

func migrate(ctx context.Context, url string) error {
	db, err := sql.Open("pgx", url)
	if err != nil {
		return err
	}
	defer func() { _ = db.Close() }()
	_, err = schema.Up(ctx, db)
	return err
}

// testAPI is api's routes, on a database of its own (or none, when url is
// empty), calling orders at ordersURL.
type testAPI struct {
	routes  http.Handler
	catalog *catalog
	db      *pgx.Conn
	reg     *prometheus.Registry
}

func newAPI(t *testing.T, url, ordersURL string, vars map[string]string) *testAPI {
	t.Helper()
	if url == "" {
		url = "postgres://nobody@127.0.0.1:1/none"
	}
	all := map[string]string{"DATABASE_URL": url, "ORDERS_URL": ordersURL}
	for k, v := range vars {
		all[k] = v
	}
	env := config.FromLookup(func(k string) (string, bool) { v, ok := all[k]; return v, ok })
	dbConfig := database.LoadConfig(env)
	s := loadSettings(env)
	if err := env.Err(); err != nil {
		t.Fatal(err)
	}
	pool, err := database.NewPool(dbConfig)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	log := slog.New(slog.DiscardHandler)
	reg := prometheus.NewRegistry()
	m := telemetry.NewClientMetrics(reg)
	c := newCatalog(pool, s, reg, log)
	a := &testAPI{routes: routes(c, newOrders(s, m, log)), catalog: c, reg: reg}
	if !strings.Contains(url, "/none") {
		db, err := pgx.Connect(context.Background(), url)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = db.Close(context.Background()) })
		a.db = db
	}
	return a
}

// calls is how many calls to orders the client metrics counted with this
// method and code.
func (a *testAPI) calls(t *testing.T, method, code string) float64 {
	t.Helper()
	families, err := a.reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"peer": "orders", "method": method, "code": code}
	for _, f := range families {
		if f.GetName() != "http_client_requests_total" {
			continue
		}
		for _, m := range f.GetMetric() {
			found := 0
			for _, l := range m.GetLabel() {
				if want[l.GetName()] == l.GetValue() {
					found++
				}
			}
			if found == len(want) {
				return m.GetCounter().GetValue()
			}
		}
	}
	return 0
}

func (a *testAPI) do(req *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	a.routes.ServeHTTP(rec, req)
	return rec
}

func (a *testAPI) get(path string) *httptest.ResponseRecorder {
	return a.do(httptest.NewRequestWithContext(context.Background(), http.MethodGet, path, nil))
}

func decodePage(t *testing.T, rec *httptest.ResponseRecorder) page {
	t.Helper()
	var p page
	if err := json.Unmarshal(rec.Body.Bytes(), &p); err != nil {
		t.Fatalf("body %q isn't a page: %v", rec.Body, err)
	}
	return p
}

// Following the next links from the first page reads the whole catalog,
// every item once, in order, and the last page has no next link.
func TestTheCatalogPagesThroughEveryItem(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	path, pages, seen := "/catalog?limit=100", 0, 0
	for path != "" {
		rec := a.get(path)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET %s = %d %s", path, rec.Code, rec.Body)
		}
		p := decodePage(t, rec)
		for _, it := range p.Items {
			seen++
			if int(it.ID) != seen {
				t.Fatalf("page %d: item %d where %d was due", pages, it.ID, seen)
			}
		}
		pages++
		path = p.Next
	}
	if pages != 10 || seen != 1000 {
		t.Errorf("read %d items in %d pages, want 1000 in 10", seen, pages)
	}
}

func TestTheCatalogsFirstPage(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	p := decodePage(t, a.get("/catalog"))
	if len(p.Items) != 20 || p.Items[0].ID != 1 || p.Items[19].ID != 20 || p.Next != "/catalog?after=20&limit=20" {
		t.Errorf("first page: %d items, %d to %d, next %q; want 20, 1 to 20, next /catalog?after=20&limit=20",
			len(p.Items), p.Items[0].ID, p.Items[len(p.Items)-1].ID, p.Next)
	}
	// Item 2, as the seed computes it.
	if got := p.Items[1]; got != (item{ID: 2, SKU: "SKU-0002", Name: "Large steel lamp", PriceCents: 6236}) {
		t.Errorf("item 2 = %+v", got)
	}
}

func TestTheCatalogsLastPages(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	for _, tt := range []struct {
		path  string
		items int
	}{
		// Exactly the last 20: no next page, since no row lies beyond.
		{"/catalog?after=980", 20},
		{"/catalog?after=995&limit=10", 5},
		// Past the end: an empty page, not null, and no next.
		{"/catalog?after=1000", 0},
	} {
		rec := a.get(tt.path)
		p := decodePage(t, rec)
		if rec.Code != http.StatusOK || len(p.Items) != tt.items || p.Next != "" || p.Items == nil {
			t.Errorf("GET %s = %d, %d items, next %q; want 200, %d items, no next", tt.path, rec.Code, len(p.Items), p.Next, tt.items)
		}
	}
	if body := a.get("/catalog?after=1000").Body.String(); !strings.Contains(body, `"items":[]`) || strings.Contains(body, "next") {
		t.Errorf("past the end: %s, want items [] and no next", body)
	}
	// The link as it is written, & included, not escaped as \u0026.
	if body := a.get("/catalog?after=500").Body.String(); !strings.Contains(body, `"next":"/catalog?after=520&limit=20"`) {
		t.Errorf("next link written as %s, want /catalog?after=520&limit=20 verbatim", body[strings.LastIndex(body, ","):])
	}
}

func TestBadPageParamsAreRefused(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	for _, q := range []string{"after=-1", "after=x", "after=3000000000", "limit=0", "limit=101", "limit=ten", "limit=1.5"} {
		if rec := a.get("/catalog?" + q); rec.Code != http.StatusBadRequest {
			t.Errorf("GET /catalog?%s = %d, want 400", q, rec.Code)
		}
	}
	if rec := a.get("/catalog?limit=100"); rec.Code != http.StatusOK || len(decodePage(t, rec).Items) != 100 {
		t.Errorf("GET /catalog?limit=100 = %d, want 200 with 100 items", rec.Code)
	}
}

func TestOneItem(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	rec := a.get("/catalog/42")
	var it item
	if err := json.Unmarshal(rec.Body.Bytes(), &it); err != nil || rec.Code != http.StatusOK || it.ID != 42 || it.SKU != "SKU-0042" {
		t.Errorf("GET /catalog/42 = %d %s, want 200 with item 42", rec.Code, rec.Body)
	}
	for path, want := range map[string]int{"/catalog/1001": 404, "/catalog/0": 404, "/catalog/-3": 404, "/catalog/abc": 400, "/catalog/1.5": 400} {
		if rec := a.get(path); rec.Code != want {
			t.Errorf("GET %s = %d, want %d", path, rec.Code, want)
		}
	}
}

// A catalog read that runs past REQUEST_TIMEOUT gets a 503 at the deadline.
// Here another transaction holds a lock on the table that every read waits
// for.
func TestACatalogReadGivesUpAtItsTimeout(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", map[string]string{"REQUEST_TIMEOUT": "200ms"})
	blocker, err := a.db.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = blocker.Rollback(ctx) }()
	if _, err := blocker.Exec(ctx, "LOCK TABLE catalog_items IN ACCESS EXCLUSIVE MODE"); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"/catalog", "/catalog/7"} {
		began := time.Now()
		rec := a.get(path)
		if took := time.Since(began); rec.Code != http.StatusServiceUnavailable || took < 200*time.Millisecond || took > time.Second {
			t.Errorf("GET %s = %d after %s, want 503 after about 200ms", path, rec.Code, took)
		}
	}
}

// call is one request the stand-in for orders received.
type call struct {
	method, path, key, traceparent, body string
}

// fakeOrders stands in for orders: it records each request and answers with
// answer.
type fakeOrders struct {
	url   string
	mu    sync.Mutex
	calls []call
}

func newFakeOrders(t *testing.T, answer http.HandlerFunc) *fakeOrders {
	t.Helper()
	f := &fakeOrders{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		f.mu.Lock()
		f.calls = append(f.calls, call{r.Method, r.URL.Path, r.Header.Get("Idempotency-Key"), r.Header.Get("traceparent"), string(body)})
		f.mu.Unlock()
		answer(w, r)
	}))
	t.Cleanup(server.Close)
	f.url = server.URL
	return f
}

func (f *fakeOrders) received() []call {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]call(nil), f.calls...)
}

func postOrder(a *testAPI, key, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequestWithContext(context.Background(), http.MethodPost, "/orders", strings.NewReader(body))
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	return a.do(req)
}

// Placing an order goes to orders with the key and the body as they came,
// and with the request's trace; orders' answer comes back as it was, with
// its Location in api's terms.
func TestPlacingAnOrderIsForwarded(t *testing.T) {
	t.Parallel()
	shutdown := telemetry.SetupTracing("api", "test")
	t.Cleanup(func() { _ = shutdown(context.Background()) })
	orders := newFakeOrders(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Location", "/internal/orders/0190f00d-0000-7000-8000-000000000001")
		w.WriteHeader(http.StatusCreated)
		_, _ = io.WriteString(w, `{"id":"0190f00d-0000-7000-8000-000000000001","status":"pending"}`)
	})
	a := newAPI(t, "", orders.url, nil)
	// As httpserver serves it: a server span per request, continuing the
	// caller's trace.
	traced := telemetry.TraceRequests(a.routes)
	req := httptest.NewRequestWithContext(context.Background(), http.MethodPost, "/orders", strings.NewReader(`{"item_id": 42, "quantity": 2}`))
	req.Header.Set("Idempotency-Key", "k-1")
	req.Header.Set("traceparent", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	rec := httptest.NewRecorder()
	traced.ServeHTTP(rec, req)

	if rec.Code != http.StatusCreated || rec.Body.String() != `{"id":"0190f00d-0000-7000-8000-000000000001","status":"pending"}` {
		t.Errorf("answer = %d %s, want orders' 201 and body as they were", rec.Code, rec.Body)
	}
	if got := rec.Header().Get("Location"); got != "/orders/0190f00d-0000-7000-8000-000000000001" {
		t.Errorf("Location = %q, want api's /orders/<id>", got)
	}
	if got := rec.Header().Get("Content-Type"); got != "application/json" {
		t.Errorf("Content-Type = %q, want orders' application/json", got)
	}
	calls := orders.received()
	if len(calls) != 1 {
		t.Fatalf("orders got %d calls, want 1", len(calls))
	}
	c := calls[0]
	if c.method != http.MethodPost || c.path != "/internal/orders" || c.key != "k-1" || c.body != `{"item_id": 42, "quantity": 2}` {
		t.Errorf("orders got %+v, want POST /internal/orders with key k-1 and the body unchanged", c)
	}
	if !strings.HasPrefix(c.traceparent, "00-4bf92f3577b34da6a3ce929d0e0e4736-") {
		t.Errorf("traceparent = %q, want the caller's trace 4bf92f3577b34da6a3ce929d0e0e4736 carried on", c.traceparent)
	}
	if got := a.calls(t, "POST", "201"); got != 1 {
		t.Errorf(`http_client_requests_total{peer="orders",method="POST",code="201"} = %v, want 1`, got)
	}
}

func TestOrdersAnswersArePassedOn(t *testing.T) {
	t.Parallel()
	for _, code := range []int{http.StatusOK, http.StatusBadRequest, http.StatusNotFound, http.StatusUnprocessableEntity,
		http.StatusInternalServerError, http.StatusServiceUnavailable} {
		orders := newFakeOrders(t, func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(code)
			_, _ = io.WriteString(w, `{"from":"orders"}`)
		})
		a := newAPI(t, "", orders.url, nil)
		for _, rec := range []*httptest.ResponseRecorder{postOrder(a, "k", `{}`), a.get("/orders/some-id")} {
			if rec.Code != code || rec.Body.String() != `{"from":"orders"}` {
				t.Errorf("orders answered %d; api answered %d %s, want the same", code, rec.Code, rec.Body)
			}
		}
	}
}

func TestViewingAnOrderIsForwarded(t *testing.T) {
	t.Parallel()
	orders := newFakeOrders(t, func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, `{}`) })
	a := newAPI(t, "", orders.url, nil)
	a.get("/orders/0190f00d-0000-7000-8000-000000000001")
	a.get("/orders/a%2Fb")
	calls := orders.received()
	if len(calls) != 2 || calls[0].method != http.MethodGet || calls[0].path != "/internal/orders/0190f00d-0000-7000-8000-000000000001" ||
		calls[0].key != "" || calls[1].path != "/internal/orders/a/b" {
		t.Errorf("orders got %+v, want GET /internal/orders/<id>, with the id escaped, and no key", calls)
	}
}

// api checks the key itself, and no more: no call to orders without one.
func TestAnOrderWithoutAKeyIsRefused(t *testing.T) {
	t.Parallel()
	orders := newFakeOrders(t, func(http.ResponseWriter, *http.Request) {})
	a := newAPI(t, "", orders.url, nil)
	rec := postOrder(a, "", `{"item_id": 1, "quantity": 1}`)
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "Idempotency-Key") {
		t.Errorf("no key: %d %s, want 400 naming the header", rec.Code, rec.Body)
	}
	if rec := postOrder(a, "k", strings.Repeat("x", 70<<10)); rec.Code != http.StatusBadRequest {
		t.Errorf("a 70 KiB body: %d, want 400", rec.Code)
	}
	if n := len(orders.received()); n != 0 {
		t.Errorf("orders got %d calls, want none", n)
	}
}

// When orders doesn't answer within ORDERS_TIMEOUT, api answers 504 at the
// deadline; when it can't be reached at all, 502.
func TestOrdersNotAnswering(t *testing.T) {
	t.Parallel()
	hung := newFakeOrders(t, func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() })
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	refused := "http://" + ln.Addr().String()
	_ = ln.Close()

	for _, tt := range []struct {
		name, url string
		want      int
		code      string
	}{
		{"timeout", hung.url, http.StatusGatewayTimeout, "timeout"},
		{"refused", refused, http.StatusBadGateway, "error"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			a := newAPI(t, "", tt.url, map[string]string{"ORDERS_TIMEOUT": "200ms"})
			began := time.Now()
			rec := postOrder(a, "k", `{"item_id": 1, "quantity": 1}`)
			took := time.Since(began)
			if rec.Code != tt.want || took > time.Second || !strings.HasPrefix(rec.Header().Get("Content-Type"), "application/json") {
				t.Errorf("POST /orders = %d (%s) after %s, want %d, JSON, within the 200ms timeout", rec.Code, rec.Header().Get("Content-Type"), took, tt.want)
			}
			if rec := a.get("/orders/x"); rec.Code != tt.want {
				t.Errorf("GET /orders/x = %d, want %d", rec.Code, tt.want)
			}
			if got := a.calls(t, "POST", tt.code); got != 1 {
				t.Errorf(`http_client_requests_total{peer="orders",method="POST",code=%q} = %v, want 1`, tt.code, got)
			}
		})
	}
}

func TestLoadSettings(t *testing.T) {
	t.Parallel()
	env := config.FromLookup(func(string) (string, bool) { return "", false })
	want := settings{requestTimeout: 2 * time.Second, staleCache: true, ordersURL: "http://orders:8080", ordersTimeout: 3 * time.Second,
		cache: cacheSettings{freshFor: 2 * time.Minute, patience: 100 * time.Millisecond, maxAge: time.Hour, maxItems: 20_000}}
	if got := loadSettings(env); got != want || env.Err() != nil {
		t.Errorf("defaults = %+v, %v; want %+v", got, env.Err(), want)
	}
	vars := map[string]string{"REQUEST_TIMEOUT": "0s", "ORDERS_URL": "orders:8080", "ORDERS_TIMEOUT": "-1s", "STALE_CACHE": "of",
		"CACHE_FRESH_FOR": "0s", "CACHE_PATIENCE": "2s", "CACHE_MAX_AGE": "-1s", "CACHE_MAX_ITEMS": "99"}
	env = config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	loadSettings(env)
	for _, want := range []string{"REQUEST_TIMEOUT: must be positive", "ORDERS_URL:", "ORDERS_TIMEOUT: must be positive",
		`STALE_CACHE: "of" is not a boolean`, "CACHE_FRESH_FOR: must be positive", "CACHE_PATIENCE: 2s isn't shorter than REQUEST_TIMEOUT (0s)",
		"CACHE_MAX_AGE: must be at least CACHE_FRESH_FOR", "CACHE_MAX_ITEMS: must be at least 100"} {
		if err := env.Err(); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
	// Nobody has patience, or an old answer, with the cache switched off.
	vars = map[string]string{"REQUEST_TIMEOUT": "50ms", "STALE_CACHE": "off"}
	env = config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	loadSettings(env)
	if err := env.Err(); err != nil {
		t.Errorf("a timeout of 50ms without the cache: %v, want no complaint", err)
	}
}
