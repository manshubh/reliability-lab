package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"go.opentelemetry.io/otel/trace"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/telemetry"
)

// outcomes is how many requests the catalog has counted, by where their answer
// came from.
func outcomes(c *catalog) string {
	count := func(outcome string) float64 { return testutil.ToFloat64(c.answers.WithLabelValues(outcome)) }
	return fmt.Sprintf("%v hits, %v misses, %v stale", count(hit), count(miss), count(stale))
}

func price(t *testing.T, rec *httptest.ResponseRecorder) int32 {
	t.Helper()
	var it item
	if err := json.Unmarshal(rec.Body.Bytes(), &it); err != nil || rec.Code != http.StatusOK {
		t.Fatalf("got %d %s, want 200 with an item", rec.Code, rec.Body)
	}
	return it.PriceCents
}

// lockCatalog makes every read of the catalog wait until the function that it
// returns is called. Until then, item 7 has a new price that nobody can see.
func lockCatalog(t *testing.T, a *testAPI) (unlock func()) {
	t.Helper()
	ctx := context.Background()
	blocker, err := a.db.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = blocker.Rollback(ctx) })
	for _, sql := range []string{
		"LOCK TABLE catalog_items IN ACCESS EXCLUSIVE MODE",
		"UPDATE catalog_items SET price_cents = 1 WHERE id = 7",
	} {
		if _, err := blocker.Exec(ctx, sql); err != nil {
			t.Fatal(err)
		}
	}
	return func() {
		t.Helper()
		if err := blocker.Commit(ctx); err != nil {
			t.Fatal(err)
		}
	}
}

// While the database is slow, users get the old answer after CACHE_PATIENCE.
// The query goes on without them: what it finds is there for whoever comes
// next, and its connection isn't lost.
func TestASlowDatabaseGivesTheOldAnswer(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", map[string]string{"CACHE_FRESH_FOR": "1ms"})
	paths := map[string]string{"/catalog/7": "item/7", "/catalog?after=6&limit=1": "page/6/1"}
	before := map[string]string{}
	for path := range paths {
		before[path] = a.get(path).Body.String()
	}
	time.Sleep(2 * time.Millisecond)

	unlock := lockCatalog(t, a)
	for path := range paths {
		// As in net/http, the request's context ends with the answer.
		ctx, cancel := context.WithCancel(context.Background())
		began := time.Now()
		rec := a.do(httptest.NewRequestWithContext(ctx, http.MethodGet, path, nil))
		took := time.Since(began)
		cancel()
		if rec.Code != http.StatusOK || rec.Body.String() != before[path] {
			t.Errorf("GET %s = %d %s, want the old answer, %s", path, rec.Code, rec.Body, before[path])
		}
		if took < 100*time.Millisecond || took > time.Second {
			t.Errorf("GET %s took %s, want about 100ms", path, took)
		}
	}
	unlock()

	for path, key := range paths {
		waitFor(t, func() bool {
			kept, _ := a.catalog.cache.look(key)
			body, err := json.Marshal(kept.body)
			return err == nil && strings.Contains(string(body), `"price_cents":1}`)
		}, path+": the new price in memory, although nobody asked again")
	}
	if got, want := outcomes(a.catalog), "0 hits, 2 misses, 2 stale"; got != want {
		t.Errorf("counted %s, want %s", got, want)
	}
	if s := a.catalog.pool.Stat(); int64(s.TotalConns()) != s.NewConnsCount() {
		t.Errorf("%d of the %d connections are left, want all of them", s.TotalConns(), s.NewConnsCount())
	}
}

// Nobody waits for the renewal of an old answer, so nothing holds it back when
// the database hangs. It gets half of the pool, and the readiness check always
// finds a connection.
func TestRenewingOldAnswersLeavesHalfOfThePool(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid",
		map[string]string{"CACHE_FRESH_FOR": "1ms", "DB_MAX_CONNS": "8", "REQUEST_TIMEOUT": "1m"})
	inUse := func() int32 {
		s := a.catalog.pool.Stat()
		return s.AcquiredConns() + s.ConstructingConns()
	}
	const items = 50
	for id := range items {
		price(t, a.get(fmt.Sprintf("/catalog/%d", id+1)))
	}
	time.Sleep(2 * time.Millisecond)
	unlock := lockCatalog(t, a)

	var everybody sync.WaitGroup
	for id := range items {
		everybody.Go(func() {
			if rec := a.get(fmt.Sprintf("/catalog/%d", id+1)); rec.Code != http.StatusOK {
				t.Errorf("GET /catalog/%d = %d %s, want the old answer", id+1, rec.Code, rec.Body)
			}
		})
	}
	everybody.Wait()
	if got := inUse(); got != 4 {
		t.Errorf("%d of 8 connections are busy with old answers, want 4", got)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := database.Check(a.catalog.pool).Check(ctx); err != nil {
		t.Errorf("the readiness check fails while the table is locked: %v", err)
	}

	// A question that somebody has to wait for isn't held back.
	var one sync.WaitGroup
	one.Go(func() { price(t, a.get("/catalog/900")) })
	waitFor(t, func() bool { return inUse() == 5 }, "a fifth question, for an item that isn't in memory")
	unlock()
	one.Wait()
	if got, want := outcomes(a.catalog), "0 hits, 51 misses, 50 stale"; got != want {
		t.Errorf("counted %s, want %s", got, want)
	}
}

// With STALE_CACHE=off, every request waits for the database, and sees at once
// what has changed there.
func TestWithoutTheCacheEveryRequestAsksTheDatabase(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid",
		map[string]string{"STALE_CACHE": "off", "REQUEST_TIMEOUT": "200ms"})
	// Opening a connection can take longer than the timeout on a busy machine.
	// So there is one before each request, which then only has to ask.
	connect := func() {
		t.Helper()
		if err := a.catalog.pool.Ping(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	connect()
	if price(t, a.get("/catalog/7")) == 1 {
		t.Fatal("item 7 has the price of the test already")
	}
	unlock := lockCatalog(t, a)
	connect()
	began := time.Now()
	rec := a.get("/catalog/7")
	if took := time.Since(began); rec.Code != http.StatusServiceUnavailable || took < 200*time.Millisecond || took > time.Second {
		t.Errorf("GET /catalog/7 = %d after %s, want 503 after about 200ms", rec.Code, took)
	}
	unlock()
	connect()
	if got := price(t, a.get("/catalog/7")); got != 1 {
		t.Errorf("the price is %d right after it became 1", got)
	}
	if got, want := outcomes(a.catalog), "0 hits, 3 misses, 0 stale"; got != want {
		t.Errorf("counted %s, want %s", got, want)
	}
}

// Two ways to write one question are one answer in memory. What has nothing in
// it isn't there at all.
func TestWhatIsKeptInMemory(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", nil)
	for path, want := range map[string]int{
		"/catalog/7": 200, "/catalog/007": 200,
		"/catalog": 200, "/catalog?limit=20": 200, "/catalog?after=0": 200, "/catalog?after=00&limit=020": 200,
		"/catalog?limit=30": 200, "/catalog?after=990": 200,
		"/catalog/1001": 404, "/catalog?after=1000": 200, "/catalog?after=5000&limit=30": 200,
		"/catalog/x": 400, "/catalog?limit=101": 400,
	} {
		if rec := a.get(path); rec.Code != want {
			t.Errorf("GET %s = %d %s, want %d", path, rec.Code, rec.Body, want)
		}
	}
	got := slices.Sorted(maps.Keys(a.catalog.cache.kept))
	if want := []string{"item/7", "page/0/20", "page/0/30", "page/990/20"}; !slices.Equal(got, want) {
		t.Errorf("memory has %q, want %q", got, want)
	}
}

// As api stops, its pool closes, and an old answer may still be on its way to
// a new one. That is no error.
func TestAClosedPoolIsNoError(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", map[string]string{"CACHE_FRESH_FOR": "1ms"})
	var log strings.Builder
	a.catalog.log = telemetry.NewLogger(&log, slog.LevelInfo, "api", "test")
	before := price(t, a.get("/catalog/7"))
	time.Sleep(2 * time.Millisecond)
	a.catalog.pool.Close()
	if got := price(t, a.get("/catalog/7")); got != before {
		t.Errorf("the price is %d, want the old one, %d", got, before)
	}
	if log.Len() != 0 {
		t.Errorf("logged %q, want nothing", log.String())
	}
}

// An item that is gone from the database is gone from memory, too: a slow
// database must not bring it back.
func TestAnItemThatIsGoneIsForgotten(t *testing.T) {
	t.Parallel()
	a := newAPI(t, pg.NewDatabase(t), "http://orders.invalid", map[string]string{"CACHE_FRESH_FOR": "1ms"})
	price(t, a.get("/catalog/7"))
	if _, err := a.db.Exec(context.Background(), "DELETE FROM catalog_items WHERE id = 7"); err != nil {
		t.Fatal(err)
	}
	time.Sleep(2 * time.Millisecond)
	if rec := a.get("/catalog/7"); rec.Code != http.StatusNotFound {
		t.Errorf("GET /catalog/7 = %d, want 404", rec.Code)
	}
	if a, found := a.catalog.cache.look("item/7"); found {
		t.Errorf("memory still has %+v", a)
	}
}

// The tests from here on need no database, but time that they can control. So
// each brings its own way to read the catalog, and runs on synctest's clock,
// which moves only while everything sleeps: the times are exact.

// newFakeCatalog has a pool like the real one, but it leads nowhere.
func newFakeCatalog(t *testing.T, vars map[string]string) (c *catalog, log *strings.Builder) {
	t.Helper()
	all := map[string]string{"DATABASE_URL": "postgres://nobody@127.0.0.1:1/none"}
	maps.Copy(all, vars)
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
	log = &strings.Builder{}
	return newCatalog(pool, s, prometheus.NewRegistry(), telemetry.NewLogger(log, slog.LevelInfo, "api", "test")), log
}

// errorsIn is how many errors the log has.
func errorsIn(log *strings.Builder) int {
	return strings.Count(log.String(), `"level":"ERROR"`)
}

type reader func(context.Context) (answer, error)

// lamp is an item at this price.
func lamp(cents int32) answer {
	return answer{code: http.StatusOK, body: item{ID: 1, PriceCents: cents}, items: 1}
}

// after reads a, or fails with err, once wait is over. Like pgx, it stops when
// its context ends.
func after(wait time.Duration, a answer, err error) reader {
	return func(ctx context.Context) (answer, error) {
		select {
		case <-time.After(wait):
			return a, err
		case <-ctx.Done():
			return answer{}, ctx.Err()
		}
	}
}

// ask sends the catalog a request for item 1, which it reads with read, and
// returns the answer and how long it took.
func ask(ctx context.Context, c *catalog, read reader) (*httptest.ResponseRecorder, time.Duration) {
	return askFor(ctx, c, "item/1", read)
}

func askFor(ctx context.Context, c *catalog, key string, read reader) (*httptest.ResponseRecorder, time.Duration) {
	began := time.Now()
	rec := httptest.NewRecorder()
	c.send(rec, httptest.NewRequestWithContext(ctx, http.MethodGet, "/catalog/1", nil), key, read)
	return rec, time.Since(began)
}

func TestManyRequestsAskOneQuestion(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c, _ := newFakeCatalog(t, nil)
		var questions atomic.Int32
		read := func(ctx context.Context) (answer, error) {
			questions.Add(1)
			return after(time.Second, lamp(5), nil)(ctx)
		}
		everybody := func(want time.Duration) {
			var wg sync.WaitGroup
			for range 50 {
				wg.Go(func() {
					rec, took := ask(t.Context(), c, read)
					if got := price(t, rec); got != 5 || took != want {
						t.Errorf("got the price %d after %s, want 5 after %s", got, took, want)
					}
				})
			}
			wg.Wait()
		}
		// Nothing in memory: all wait for the one answer.
		everybody(time.Second)
		// Fresh until 2 minutes after the question: nobody waits.
		time.Sleep(2*time.Minute - time.Second - time.Nanosecond)
		everybody(0)
		if got := questions.Load(); got != 1 {
			t.Errorf("the database got %d questions, want 1", got)
		}
		// Old: all wait until their patience is over, for one more answer.
		time.Sleep(time.Nanosecond)
		everybody(100 * time.Millisecond)
		if got := questions.Load(); got != 2 {
			t.Errorf("the database got %d questions, want 2", got)
		}
		if got, want := outcomes(c), "50 hits, 50 misses, 50 stale"; got != want {
			t.Errorf("counted %s, want %s", got, want)
		}
		time.Sleep(time.Second)
	})
}

// The first one to ask goes away. Its question goes on, for the one who joined
// it and for memory.
func TestAQuestionOutlivesItsRequest(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c, log := newFakeCatalog(t, nil)
		read := after(time.Second, lamp(5), nil)
		var wg sync.WaitGroup
		wg.Go(func() {
			ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
			defer cancel()
			if rec, took := ask(ctx, c, read); took != 50*time.Millisecond || rec.Body.Len() != 0 {
				t.Errorf("answered %q after %s, want nothing after 50ms", rec.Body, took)
			}
		})
		wg.Go(func() {
			time.Sleep(10 * time.Millisecond)
			rec, took := ask(t.Context(), c, read)
			if got := price(t, rec); got != 5 || took != 990*time.Millisecond {
				t.Errorf("the second one got the price %d after %s, want 5 after 990ms", got, took)
			}
		})
		wg.Wait()
		if _, found := c.cache.look("item/1"); !found {
			t.Error("the answer isn't in memory")
		}
		if got, want := outcomes(c), "0 hits, 1 misses, 0 stale"; got != want {
			t.Errorf("counted %s, want %s", got, want)
		}
		if log.Len() != 0 {
			t.Errorf("logged %q, want nothing", log)
		}
	})
}

// When the database fails, users get the old answer too, if there is one. Then
// the log has the failure once, although no request failed.
func TestAFailingDatabaseGivesTheOldAnswer(t *testing.T) {
	t.Parallel()
	refused := after(0, answer{}, errors.New("connection refused"))
	hangs := after(time.Hour, answer{}, nil)
	broken := func(context.Context) (answer, error) { panic("a mistake in the code") }
	for _, tt := range []struct {
		name string
		read reader
		// Without an old answer, and with one.
		code      int
		takes     time.Duration
		takesLess time.Duration
		logs      string
	}{
		{"refused", refused, http.StatusInternalServerError, 0, 0, "connection refused"},
		{"hangs", hangs, http.StatusServiceUnavailable, 2 * time.Second, 100 * time.Millisecond, "deadline exceeded"},
		{"panics", broken, http.StatusInternalServerError, 0, 0, "a mistake in the code"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			synctest.Test(t, func(t *testing.T) {
				c, log := newFakeCatalog(t, nil)
				if rec, took := ask(t.Context(), c, tt.read); rec.Code != tt.code || took != tt.takes {
					t.Errorf("nothing in memory: %d after %s, want %d after %s", rec.Code, took, tt.code, tt.takes)
				}
				if n := errorsIn(log); n != 1 || !strings.Contains(log.String(), tt.logs) {
					t.Errorf("logged %d errors, want 1 that says %q:\n%s", n, tt.logs, log)
				}
				ask(t.Context(), c, after(0, lamp(5), nil))
				time.Sleep(2 * time.Minute)
				rec, took := ask(t.Context(), c, tt.read)
				if got := price(t, rec); got != 5 || took != tt.takesLess {
					t.Errorf("with an old answer: the price %d after %s, want 5 after %s", got, took, tt.takesLess)
				}
				// A question that hangs ends without its request.
				time.Sleep(2 * time.Second)
				synctest.Wait()
				if n := errorsIn(log); n != 2 {
					t.Errorf("logged %d errors, want 2:\n%s", n, log)
				}
				if got, want := outcomes(c), "0 hits, 2 misses, 1 stale"; got != want {
					t.Errorf("counted %s, want %s", got, want)
				}
			})
		})
	}
}

// Each request that gets an error has a line of its own in the log, with its
// trace, even if they all waited for the same question.
func TestEveryFailedRequestIsInTheLog(t *testing.T) {
	t.Parallel()
	for _, cache := range []string{"on", "off"} {
		t.Run("cache "+cache, func(t *testing.T) {
			t.Parallel()
			synctest.Test(t, func(t *testing.T) {
				c, log := newFakeCatalog(t, map[string]string{"STALE_CACHE": cache})
				var wg sync.WaitGroup
				for n := range 10 {
					ctx := trace.ContextWithSpanContext(t.Context(), trace.NewSpanContext(trace.SpanContextConfig{
						TraceID: trace.TraceID{1, byte(n)}, SpanID: trace.SpanID{1}}))
					wg.Go(func() {
						if rec, _ := ask(ctx, c, after(time.Second, answer{}, errors.New("connection refused"))); rec.Code != http.StatusInternalServerError {
							t.Errorf("got %d, want 500", rec.Code)
						}
					})
				}
				wg.Wait()
				for n := range 10 {
					if id := (trace.TraceID{1, byte(n)}).String(); strings.Count(log.String(), id) != 1 {
						t.Errorf("the log has %d lines with the trace %s, want 1", strings.Count(log.String(), id), id)
					}
				}
			})
		})
	}
}

// Four old answers are being renewed, as many as may be with 8 connections.
// Whoever has the fifth gets it at once, and the database isn't asked.
func TestOnlySoManyOldAnswersAreRenewedAtOnce(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c, log := newFakeCatalog(t, map[string]string{"DB_MAX_CONNS": "8"})
		for n := range 5 {
			askFor(t.Context(), c, fmt.Sprint("item/", n), after(0, lamp(5), nil))
		}
		time.Sleep(2 * time.Minute)

		var questions atomic.Int32
		slow := func(ctx context.Context) (answer, error) {
			questions.Add(1)
			return after(time.Second, lamp(6), nil)(ctx)
		}
		var wg sync.WaitGroup
		expect := func(key string, cents int32, want time.Duration) {
			wg.Go(func() {
				rec, took := askFor(t.Context(), c, key, slow)
				if got := price(t, rec); got != cents || took != want {
					t.Errorf("%s: the price %d after %s, want %d after %s", key, got, took, cents, want)
				}
			})
		}
		for n := range 4 {
			expect(fmt.Sprint("item/", n), 5, 100*time.Millisecond)
		}
		synctest.Wait()
		expect("item/4", 5, 0)
		// Joining a question that is under way costs nothing.
		expect("item/0", 5, 100*time.Millisecond)
		// Nothing in memory: this one is asked.
		expect("item/9", 6, time.Second)
		wg.Wait()
		if got := questions.Load(); got != 5 {
			t.Errorf("the database got %d questions, want 5", got)
		}

		// Once those are done, there is room again.
		time.Sleep(time.Second)
		expect("item/4", 5, 100*time.Millisecond)
		wg.Wait()
		time.Sleep(time.Second)
		if log.Len() != 0 {
			t.Errorf("logged %q, want nothing", log)
		}
	})
}

// With STALE_CACHE=off, no question is shared, and a client that leaves takes
// its own along.
func TestWithoutTheCacheEveryQuestionBelongsToItsRequest(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c, log := newFakeCatalog(t, map[string]string{"STALE_CACHE": "off"})
		var questions, stopped atomic.Int32
		read := func(ctx context.Context) (answer, error) {
			questions.Add(1)
			a, err := after(time.Second, lamp(5), nil)(ctx)
			if err != nil {
				stopped.Add(1)
			}
			return a, err
		}
		var wg sync.WaitGroup
		for range 10 {
			wg.Go(func() {
				if rec, took := ask(t.Context(), c, read); price(t, rec) != 5 || took != time.Second {
					t.Errorf("answered after %s, want 1s", took)
				}
			})
		}
		wg.Wait()
		ctx, leave := context.WithCancel(t.Context())
		time.AfterFunc(50*time.Millisecond, leave)
		if rec, took := ask(ctx, c, read); took != 50*time.Millisecond || rec.Body.Len() != 0 {
			t.Errorf("answered %q after %s, want nothing after 50ms", rec.Body, took)
		}
		if questions.Load() != 11 || stopped.Load() != 1 || log.Len() != 0 {
			t.Errorf("%d questions, %d stopped, log %q; want 11, 1 and nothing", questions.Load(), stopped.Load(), log)
		}
	})
}

// After an hour, an answer is no longer better than none.
func TestAnAnswerCanGetTooOld(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c, _ := newFakeCatalog(t, nil)
		slow := after(500*time.Millisecond, lamp(6), nil)
		ask(t.Context(), c, after(0, lamp(5), nil))
		time.Sleep(time.Hour)
		if rec, took := ask(t.Context(), c, slow); price(t, rec) != 5 || took != 100*time.Millisecond {
			t.Errorf("after an hour: %s after %s, want the old price, 5, after 100ms", rec.Body, took)
		}
		time.Sleep(time.Second)
		// The new answer is an hour and a moment old now.
		time.Sleep(time.Hour)
		if rec, took := ask(t.Context(), c, after(500*time.Millisecond, lamp(7), nil)); price(t, rec) != 7 || took != 500*time.Millisecond {
			t.Errorf("after more than an hour: %s after %s, want the new price, 7, after 500ms", rec.Body, took)
		}
	})
}

func TestTheCacheHoldsSoManyItemsAndNoMore(t *testing.T) {
	t.Parallel()
	c := newCache(cacheSettings{freshFor: time.Minute, maxAge: time.Hour, maxItems: 100}, 1)
	add := func(key string, items int) {
		t.Helper()
		c.keep(key, answer{code: http.StatusOK, items: items, askedAt: time.Now()})
		held := 0
		for _, a := range c.kept {
			held += a.items
		}
		if held != c.items || held > 100 {
			t.Fatalf("after %s: %d items in memory, counted as %d, want 100 at most", key, held, c.items)
		}
		if _, found := c.look(key); !found {
			t.Fatalf("%s isn't in memory", key)
		}
	}
	for n := range 10 {
		add(fmt.Sprint("page/", n), 30)
	}
	if len(c.kept) != 3 {
		t.Errorf("%d pages of 30 in memory, want 3", len(c.kept))
	}
	// The same page again takes the place of the old one, and nobody else's.
	for key := range c.kept {
		add(key, 30)
	}
	if len(c.kept) != 3 {
		t.Errorf("%d pages in memory after each was read again, want the same 3", len(c.kept))
	}
	// What has nothing in it isn't kept, or made-up numbers would push out the
	// catalog. But it ends the answer that was there.
	for n := range 200 {
		c.keep(fmt.Sprint("item/", 1001+n), answer{code: http.StatusNotFound, askedAt: time.Now()})
		c.keep(fmt.Sprint("page/", 1000+n), answer{code: http.StatusOK, askedAt: time.Now()})
	}
	if len(c.kept) != 3 {
		t.Errorf("%d answers in memory after 400 with nothing in them, want the same 3", len(c.kept))
	}
	for key := range c.kept {
		c.keep(key, answer{code: http.StatusOK, askedAt: time.Now()})
	}
	if len(c.kept) != 0 || c.items != 0 {
		t.Errorf("%d answers with %d items in memory after all pages became empty, want none", len(c.kept), c.items)
	}
	add("item/1", 1)
	add("full", 100)
	if len(c.kept) != 1 {
		t.Errorf("%d answers in memory beside a page of 100, want none", len(c.kept)-1)
	}
}

func waitFor(t *testing.T, cond func() bool, what string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("not within 5s: %s", what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}
