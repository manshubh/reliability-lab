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
	"uuid"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	_ "github.com/jackc/pgx/v5/stdlib" // the "pgx" database/sql driver, for the migrations
	"github.com/prometheus/client_golang/prometheus"
	"github.com/riverqueue/river"
	"github.com/riverqueue/river/riverdriver/riverpgxv5"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/httpserver"
	"reliability-lab/app/internal/pgtest"
	"reliability-lab/app/internal/schema"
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

// testService is orders on a database of its own: its routes, its pool, and a
// direct connection for the tests' own queries.
type testService struct {
	routes *http.ServeMux
	pool   *pgxpool.Pool
	db     *pgx.Conn
}

func newService(t *testing.T, url string, vars map[string]string) *testService {
	t.Helper()
	all := map[string]string{"DATABASE_URL": url}
	for k, v := range vars {
		all[k] = v
	}
	env := config.FromLookup(func(k string) (string, bool) { v, ok := all[k]; return v, ok })
	dbConfig := database.LoadConfig(env)
	timeout := loadRequestTimeout(env)
	if err := env.Err(); err != nil {
		t.Fatal(err)
	}
	pool, err := database.NewPool(dbConfig)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	jobs, err := river.NewClient(riverpgxv5.New(pool), &river.Config{Logger: slog.New(slog.DiscardHandler)})
	if err != nil {
		t.Fatal(err)
	}
	o := &orders{store: &store{pool: pool, jobs: jobs}, timeout: timeout, log: slog.New(slog.DiscardHandler)}
	routes := http.NewServeMux()
	routes.HandleFunc("POST /internal/orders", o.place)
	routes.HandleFunc("GET /internal/orders/{id}", o.get)

	db, err := pgx.Connect(context.Background(), url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close(context.Background()) })
	return &testService{routes: routes, pool: pool, db: db}
}

func (s *testService) do(req *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	s.routes.ServeHTTP(rec, req)
	return rec
}

func (s *testService) post(key, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequestWithContext(context.Background(), http.MethodPost, "/internal/orders", strings.NewReader(body))
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	return s.do(req)
}

func (s *testService) get(id string) *httptest.ResponseRecorder {
	return s.do(httptest.NewRequestWithContext(context.Background(), http.MethodGet, "/internal/orders/"+id, nil))
}

func (s *testService) count(t *testing.T, query string, args ...any) int {
	t.Helper()
	var n int
	if err := s.db.QueryRow(context.Background(), query, args...).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func (s *testService) jobs(t *testing.T) int {
	t.Helper()
	return s.count(t, "SELECT count(*) FROM river_job")
}

func decode(t *testing.T, rec *httptest.ResponseRecorder) orderResponse {
	t.Helper()
	var o orderResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &o); err != nil {
		t.Fatalf("body %q isn't an order: %v", rec.Body, err)
	}
	return o
}

func newKey() string { return uuid.New().String() }

func TestPlaceStoresTheOrderAndItsJobTogether(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	rec := s.post(newKey(), `{"item_id": 2, "quantity": 3}`)
	if rec.Code != http.StatusCreated {
		t.Fatalf("status = %d, want 201; body %s", rec.Code, rec.Body)
	}
	o := decode(t, rec)
	// Item 2 costs 62.36 in the seeded catalog.
	if o.ItemID != 2 || o.Quantity != 3 || o.AmountCents != 3*6236 || o.Status != "pending" || o.CompletedAt != nil {
		t.Errorf("order = %+v, want item 2, quantity 3, 187.08, pending", o)
	}
	if time.Since(o.CreatedAt) > time.Minute {
		t.Errorf("created_at = %s, want about now", o.CreatedAt)
	}
	if got := rec.Header().Get("Location"); got != "/internal/orders/"+o.ID.String() {
		t.Errorf("Location = %q, want the order's URL", got)
	}

	// One job, for this order, written by the very transaction that wrote
	// the order: rows inserted by one transaction share its ID, xmin. It has
	// the attempts that this kind of job gets, not River's 25.
	var kind, orderID string
	var attempts int
	var sameTransaction bool
	if err := s.db.QueryRow(context.Background(), `SELECT j.kind, j.args->>'order_id', j.max_attempts, j.xmin::text = o.xmin::text
		FROM river_job j, orders o WHERE o.id = $1`, o.ID).Scan(&kind, &orderID, &attempts, &sameTransaction); err != nil {
		t.Fatal(err)
	}
	if kind != "process_order" || orderID != o.ID.String() || !sameTransaction || s.jobs(t) != 1 {
		t.Errorf("job: kind %q, order_id %q, same transaction %v, %d job(s); want one process_order job for %s from the same transaction",
			kind, orderID, sameTransaction, s.jobs(t), o.ID)
	}
	if attempts != 100 {
		t.Errorf("the job has %d attempts, want 100", attempts)
	}
}

func TestTheSameRequestAgainGetsTheSameOrder(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	key := newKey()
	first := s.post(key, `{"item_id": 7, "quantity": 1}`)
	// The same values, spaced and ordered differently: the same request.
	again := s.post(key, `{ "quantity":1,"item_id":7 }`)
	if first.Code != http.StatusCreated || again.Code != http.StatusOK {
		t.Fatalf("statuses = %d then %d, want 201 then 200; bodies %s %s", first.Code, again.Code, first.Body, again.Body)
	}
	if first.Body.String() != again.Body.String() {
		t.Errorf("the second answer %s differs from the first %s", again.Body, first.Body)
	}
	if n := s.jobs(t); n != 1 {
		t.Errorf("%d jobs queued, want 1: a repeat must not queue another", n)
	}
}

func TestTheSameKeyForADifferentRequestIsRefused(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	key := newKey()
	first := decode(t, s.post(key, `{"item_id": 7, "quantity": 1}`))
	if rec := s.post(key, `{"item_id": 7, "quantity": 2}`); rec.Code != http.StatusUnprocessableEntity {
		t.Errorf("status = %d, want 422; body %s", rec.Code, rec.Body)
	}
	if got := decode(t, s.get(first.ID.String())); got.Quantity != 1 {
		t.Errorf("the stored order changed to %+v", got)
	}
	if n := s.jobs(t); n != 1 {
		t.Errorf("%d jobs queued, want 1", n)
	}
}

func TestAnUnknownItemIsRefused(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	for _, item := range []string{"0", "1001", "-5"} {
		if rec := s.post(newKey(), `{"item_id": `+item+`, "quantity": 1}`); rec.Code != http.StatusUnprocessableEntity {
			t.Errorf("item %s: status = %d, want 422; body %s", item, rec.Code, rec.Body)
		}
	}
	if n := s.count(t, "SELECT count(*) FROM orders"); n != 0 {
		t.Errorf("%d orders stored, want none", n)
	}
}

func TestBadRequestsAreRefused(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	bodies := []string{
		``,
		`not json`,
		`[]`,
		`{"item_id": 1}`,
		`{"quantity": 1}`,
		`{"item_id": "1", "quantity": 1}`,
		`{"item_id": 1.5, "quantity": 1}`,
		`{"item_id": 3000000000, "quantity": 1}`,
		`{"item_id": 1, "quantity": 0}`,
		`{"item_id": 1, "quantity": 101}`,
		`{"item_id": 1, "quantity": 1, "qty": 2}`,
		`{"item_id": 1, "quantity": 1} {"item_id": 2, "quantity": 1}`,
		`{"item_id": 1, "quantity": 1, "padding": "` + strings.Repeat("x", 70<<10) + `"}`,
	}
	for _, body := range bodies {
		if rec := s.post(newKey(), body); rec.Code != http.StatusBadRequest {
			t.Errorf("body %.60q: status = %d, want 400", body, rec.Code)
		}
	}
	good := `{"item_id": 1, "quantity": 1}`
	for _, key := range []string{"", strings.Repeat("k", 256), "bad-\xff-utf8"} {
		if rec := s.post(key, good); rec.Code != http.StatusBadRequest {
			t.Errorf("key %.20q: status = %d, want 400", key, rec.Code)
		}
	}
	for _, key := range []string{strings.Repeat("k", 255), strings.Repeat("é", 255)} {
		if rec := s.post(key, good); rec.Code != http.StatusCreated {
			t.Errorf("key of 255 characters (%d bytes): status = %d, want 201; body %s", len(key), rec.Code, rec.Body)
		}
	}
}

func TestGet(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	placed := s.post(newKey(), `{"item_id": 1000, "quantity": 2}`)
	o := decode(t, placed)
	rec := s.get(o.ID.String())
	if rec.Code != http.StatusOK || rec.Body.String() != placed.Body.String() {
		t.Errorf("GET = %d %s, want 200 and the order as placed, %s", rec.Code, rec.Body, placed.Body)
	}
	if rec := s.get(uuid.New().String()); rec.Code != http.StatusNotFound {
		t.Errorf("GET of an unknown order = %d, want 404", rec.Code)
	}
	if rec := s.get("not-a-uuid"); rec.Code != http.StatusBadRequest {
		t.Errorf("GET of a malformed ID = %d, want 400", rec.Code)
	}
}

// Once the worker has completed an order, reading it shows when, and which
// charge paid for it. Here the test completes it, as the worker would.
func TestGetShowsACompletedOrdersCharge(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	s := newService(t, pg.NewDatabase(t), nil)
	o := decode(t, s.post(newKey(), `{"item_id": 9, "quantity": 1}`))
	if _, err := s.db.Exec(ctx, `UPDATE orders SET status = 'completed', completed_at = now(), charge_id = 'ch-42'
		WHERE id = $1`, o.ID); err != nil {
		t.Fatal(err)
	}
	got := decode(t, s.get(o.ID.String()))
	if got.Status != "completed" || got.CompletedAt == nil || got.ChargeID == nil || *got.ChargeID != "ch-42" {
		t.Errorf("order = %+v, want completed, with completed_at and charge_id ch-42", got)
	}
	if strings.Contains(s.get(decode(t, s.post(newKey(), `{"item_id": 9, "quantity": 1}`)).ID.String()).Body.String(), "charge_id") {
		t.Error("a pending order's JSON has a charge_id, want none until it is charged")
	}
}

// Many requests with the same key at once: one places the order, every
// other waits for it and gets the same order back, and one job is queued.
func TestConcurrentRequestsWithTheSameKeyPlaceOneOrder(t *testing.T) {
	t.Parallel()
	s := newService(t, pg.NewDatabase(t), nil)
	const n = 20
	key := newKey()
	start := make(chan struct{})
	codes := make([]int, n)
	ids := make([]uuid.UUID, n)
	var wg sync.WaitGroup
	for i := range n {
		wg.Go(func() {
			<-start
			rec := s.post(key, `{"item_id": 3, "quantity": 2}`)
			codes[i] = rec.Code
			if rec.Code == http.StatusCreated || rec.Code == http.StatusOK {
				ids[i] = decode(t, rec).ID
			}
		})
	}
	close(start)
	wg.Wait()
	created := 0
	for i, code := range codes {
		switch code {
		case http.StatusCreated:
			created++
		case http.StatusOK:
		default:
			t.Errorf("request %d: status %d, want 201 or 200", i, code)
		}
		if ids[i] != ids[0] {
			t.Errorf("request %d got order %s, request 0 got %s", i, ids[i], ids[0])
		}
	}
	if created != 1 {
		t.Errorf("%d requests created the order, want exactly 1", created)
	}
	if orders, jobs := s.count(t, "SELECT count(*) FROM orders"), s.jobs(t); orders != 1 || jobs != 1 {
		t.Errorf("%d orders and %d jobs stored, want 1 of each", orders, jobs)
	}
}

// When the job can't be queued, the order isn't stored either, and the key
// is free for the client's retry. A check constraint that refuses every new
// job, added to this test's database only, makes River's insert fail.
func TestNoOrderIsStoredWhenItsJobCannotBeQueued(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	s := newService(t, pg.NewDatabase(t), nil)
	if _, err := s.db.Exec(ctx, "ALTER TABLE river_job ADD CONSTRAINT refuse_jobs CHECK (false) NOT VALID"); err != nil {
		t.Fatal(err)
	}
	key := newKey()
	if rec := s.post(key, `{"item_id": 5, "quantity": 1}`); rec.Code != http.StatusInternalServerError {
		t.Errorf("status = %d, want 500; body %s", rec.Code, rec.Body)
	}
	if n := s.count(t, "SELECT count(*) FROM orders"); n != 0 {
		t.Errorf("%d orders stored without their job, want none", n)
	}

	if _, err := s.db.Exec(ctx, "ALTER TABLE river_job DROP CONSTRAINT refuse_jobs"); err != nil {
		t.Fatal(err)
	}
	if rec := s.post(key, `{"item_id": 5, "quantity": 1}`); rec.Code != http.StatusCreated {
		t.Errorf("the retry: status = %d, want 201; body %s", rec.Code, rec.Body)
	}
}

// A request whose database work runs past REQUEST_TIMEOUT gets a 503 at the
// deadline. Here another transaction holds the key, uncommitted, so the
// request's insert waits for it.
func TestARequestGivesUpAtItsTimeout(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	url := pg.NewDatabase(t)
	s := newService(t, url, map[string]string{"REQUEST_TIMEOUT": "200ms"})
	blocker, err := s.db.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = blocker.Rollback(ctx) }()
	key := newKey()
	if _, err := blocker.Exec(ctx, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents)
		VALUES ($1, $2, 1, 1, 100)`, key, requestHash(1, 1)); err != nil {
		t.Fatal(err)
	}
	began := time.Now()
	rec := s.post(key, `{"item_id": 1, "quantity": 1}`)
	took := time.Since(began)
	if rec.Code != http.StatusServiceUnavailable || took < 200*time.Millisecond || took > time.Second {
		t.Errorf("status %d after %s, want 503 after about 200ms; body %s", rec.Code, took, rec.Body)
	}
}

// Readiness follows the database, through httpserver's real /readyz: it
// fails within a probe of the database stopping, and passes again once the
// database is back. The test stops its database, so it has a server of its
// own.
func TestReadinessFollowsTheDatabase(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	own, err := pgtest.Start(ctx, migrate)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = own.Close() })
	s := newService(t, own.NewDatabase(t), nil)

	var lc net.ListenConfig
	ln, err := lc.Listen(ctx, "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := httpserver.New(httpserver.Config{ShutdownTimeout: time.Second}, slog.New(slog.DiscardHandler),
		prometheus.NewRegistry(), s.routes, database.Check(s.pool))
	serving, stop := context.WithCancel(ctx)
	go func() { _ = server.Serve(serving, ln) }()
	t.Cleanup(stop)
	readyz := "http://" + ln.Addr().String() + "/readyz"

	waitFor := func(want int, within time.Duration) time.Duration {
		t.Helper()
		began := time.Now()
		for {
			if got := status(t, readyz); got == want {
				return time.Since(began)
			}
			if time.Since(began) > within {
				t.Fatalf("/readyz didn't answer %d within %s", want, within)
			}
			time.Sleep(50 * time.Millisecond)
		}
	}
	waitFor(http.StatusOK, 5*time.Second)

	if err := own.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	took := waitFor(http.StatusServiceUnavailable, 2*time.Second)
	t.Logf("not ready %s after the database stopped", took)

	if err := own.Start(ctx); err != nil {
		t.Fatal(err)
	}
	took = waitFor(http.StatusOK, 5*time.Second)
	t.Logf("ready again %s after the database was back", took)
}

func status(t *testing.T, url string) int {
	t.Helper()
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode
}

func TestLoadRequestTimeout(t *testing.T) {
	t.Parallel()
	env := config.FromLookup(func(k string) (string, bool) {
		v, ok := map[string]string{"REQUEST_TIMEOUT": "0s"}[k]
		return v, ok
	})
	loadRequestTimeout(env)
	if err := env.Err(); err == nil || !strings.Contains(err.Error(), "REQUEST_TIMEOUT: must be positive") {
		t.Errorf("Err() = %v, want REQUEST_TIMEOUT reported", err)
	}
}
