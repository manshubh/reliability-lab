package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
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
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/riverqueue/river"
	"github.com/riverqueue/river/rivertest"
	"github.com/riverqueue/river/rivertype"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/orderjobs"
	"reliability-lab/app/internal/pgtest"
	"reliability-lab/app/internal/schema"
	"reliability-lab/app/internal/telemetry"
)

var pg *pgtest.Server

// Every test gets a database with the whole schema.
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

// testWorker is the worker on a database of its own, charging the payments
// server at paymentsURL: its job queue's client (not started unless a test
// starts it), its metrics, and a direct connection for the tests' own
// queries.
type testWorker struct {
	worker  *processOrder
	jobs    *jobs
	metrics *metrics
	reg     *prometheus.Registry
	pool    *pgxpool.Pool
	db      *pgx.Conn
}

func newWorker(t *testing.T, paymentsURL string, vars map[string]string) *testWorker {
	t.Helper()
	url := pg.NewDatabase(t)
	all := map[string]string{"DATABASE_URL": url, "PAYMENTS_URL": paymentsURL}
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
	reg := prometheus.NewRegistry()
	m := newMetrics(reg)
	log := slog.New(slog.DiscardHandler)
	w := &processOrder{pool: pool, payments: newPayments(s, telemetry.NewClientMetrics(reg)), metrics: m, failures: &chargeFailures{log: log}, log: log}
	cfg := jobConfig(s, log, w)
	// Starts River's maintenance at once, rather than staggered over a few
	// seconds as in production.
	cfg.TestOnly = true
	j, err := newJobs(pool, cfg, m, log, s.stopTimeout())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(j.stop)
	db, err := pgx.Connect(context.Background(), url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close(context.Background()) })
	return &testWorker{worker: w, jobs: j, metrics: m, reg: reg, pool: pool, db: db}
}

// placeOrder stores a pending order and its job, as orders does, and returns
// the order's ID and the job's.
func (w *testWorker) placeOrder(t *testing.T, amountCents int64) (uuid.UUID, int64) {
	t.Helper()
	ctx := context.Background()
	var id uuid.UUID
	if err := w.db.QueryRow(ctx, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents)
		VALUES (gen_random_uuid()::text, sha256('test'), 1, 1, $1) RETURNING id`, amountCents).Scan(&id); err != nil {
		t.Fatal(err)
	}
	job, err := w.jobs.client.Insert(ctx, orderjobs.ProcessOrder{OrderID: id}, nil)
	if err != nil {
		t.Fatal(err)
	}
	return id, job.Job.ID
}

// running marks the job as running, as River does when it hands a job to a
// worker, and returns it, ready to be worked by calling the worker directly.
func (w *testWorker) running(t *testing.T, jobID int64) *river.Job[orderjobs.ProcessOrder] {
	t.Helper()
	ctx := context.Background()
	if _, err := w.db.Exec(ctx, `UPDATE river_job SET state = 'running', attempt = attempt + 1, attempted_at = now()
		WHERE id = $1`, jobID); err != nil {
		t.Fatal(err)
	}
	row, err := w.jobs.client.JobGet(ctx, jobID)
	if err != nil {
		t.Fatal(err)
	}
	var args orderjobs.ProcessOrder
	if err := json.Unmarshal(row.EncodedArgs, &args); err != nil {
		t.Fatal(err)
	}
	return &river.Job[orderjobs.ProcessOrder]{JobRow: row, Args: args}
}

// work runs one attempt at the job by calling the worker directly, with the
// context River gives a job, but with no River client running: nothing else
// touches the database meanwhile.
func (w *testWorker) work(job *river.Job[orderjobs.ProcessOrder]) error {
	return w.worker.Work(rivertest.WorkContext(context.Background(), w.jobs.client), job)
}

type storedOrder struct {
	status   string
	chargeID *string
}

func (w *testWorker) order(t *testing.T, id uuid.UUID) storedOrder {
	t.Helper()
	var o storedOrder
	if err := w.db.QueryRow(context.Background(), "SELECT status, charge_id FROM orders WHERE id = $1", id).
		Scan(&o.status, &o.chargeID); err != nil {
		t.Fatal(err)
	}
	return o
}

func (w *testWorker) jobState(t *testing.T, jobID int64) (state string, attempt int) {
	t.Helper()
	if err := w.db.QueryRow(context.Background(), "SELECT state, attempt FROM river_job WHERE id = $1", jobID).
		Scan(&state, &attempt); err != nil {
		t.Fatal(err)
	}
	return state, attempt
}

// completions is how many orders order_completion_seconds has observed.
func (w *testWorker) completions(t *testing.T) uint64 {
	t.Helper()
	families, err := w.reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range families {
		if f.GetName() == "order_completion_seconds" {
			return f.GetMetric()[0].GetHistogram().GetSampleCount()
		}
	}
	t.Fatal("no order_completion_seconds in the registry")
	return 0
}

// charge is one request payments receives.
type charge struct {
	key, traceparent string
	body             chargeRequest
}

// fakePayments is a stand-in for payments-sim: it records each request and
// answers with answer, which may block or fail. Like payments-sim, it gives
// every request with the same key the same charge ID.
type fakePayments struct {
	t      *testing.T
	url    string
	answer func(w http.ResponseWriter, r *http.Request) bool

	mu      sync.Mutex
	charges []charge
}

func newFakePayments(t *testing.T, answer func(w http.ResponseWriter, r *http.Request) bool) *fakePayments {
	t.Helper()
	p := &fakePayments{t: t, answer: answer}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body chargeRequest
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("payments got a body that isn't a charge: %v", err)
		}
		key := r.Header.Get("Idempotency-Key")
		p.mu.Lock()
		p.charges = append(p.charges, charge{key: key, traceparent: r.Header.Get("traceparent"), body: body})
		p.mu.Unlock()
		if p.answer != nil && !p.answer(w, r) {
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"charge_id": "ch-%s", "order_id": %q, "amount_cents": %d}`+"\n", key, body.OrderID, body.AmountCents)
	}))
	t.Cleanup(server.Close)
	p.url = server.URL
	return p
}

func (p *fakePayments) received() []charge {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]charge(nil), p.charges...)
}

// The whole path, with River running: the job is fetched and worked, the
// order is charged with its ID as the key and completed with the charge's
// ID, and the job is completed.
func TestAJobChargesItsOrderAndCompletesIt(t *testing.T) {
	t.Parallel()
	shutdown := telemetry.SetupTracing("worker", "test")
	t.Cleanup(func() { _ = shutdown(context.Background()) })
	payments := newFakePayments(t, nil)
	w := newWorker(t, payments.url, nil)
	events, cancel := w.jobs.client.Subscribe(river.EventKindJobCompleted, river.EventKindJobFailed)
	defer cancel()
	id, jobID := w.placeOrder(t, 1250)

	w.jobs.start()
	select {
	case e := <-events:
		if e.Kind != river.EventKindJobCompleted || e.Job.ID != jobID {
			t.Fatalf("event %s for job %d, want job %d completed; errors: %v", e.Kind, e.Job.ID, jobID, e.Job.Errors)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the job wasn't completed within 10 s")
	}

	charges := payments.received()
	if len(charges) != 1 {
		t.Fatalf("payments got %d charges, want 1", len(charges))
	}
	c := charges[0]
	if c.key != id.String() || c.body.OrderID != id.String() || c.body.AmountCents != 1250 {
		t.Errorf("charge = %+v, want key and order_id %s, amount 1250", c, id)
	}
	if !strings.HasPrefix(c.traceparent, "00-") {
		t.Errorf("traceparent = %q, want the attempt's trace sent on", c.traceparent)
	}
	if got := w.order(t, id); got.status != "completed" || got.chargeID == nil || *got.chargeID != "ch-"+id.String() {
		t.Errorf("order = %+v, want completed with charge ch-%s", got, id)
	}
	if state, _ := w.jobState(t, jobID); state != "completed" {
		t.Errorf("job state = %s, want completed", state)
	}
	if n := w.completions(t); n != 1 {
		t.Errorf("order_completion_seconds observed %d orders, want 1", n)
	}
	waitFor(t, func() bool { return testutil.ToFloat64(w.metrics.attempts.WithLabelValues("completed")) == 1 })
}

// The heart of the worker: while payments-sim answers, the worker holds no
// connection of its pool, and no session of its database is in a
// transaction. The stand-in for payments-sim looks while each request is
// in flight. The job is worked by calling the worker directly, with no River
// client running, so no session of River's can be caught between two
// statements: whatever is found is the worker's.
func TestNothingIsHeldWhileTheChargeWaits(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	var w *testWorker
	var inTransaction, inUse int
	var looked bool
	payments := newFakePayments(t, func(http.ResponseWriter, *http.Request) bool {
		// A connection of its own: the test's direct one is shared with the
		// test's goroutine.
		conn, err := pgx.ConnectConfig(ctx, w.db.Config())
		if err != nil {
			t.Error(err)
			return true
		}
		defer func() { _ = conn.Close(ctx) }()
		if err := conn.QueryRow(ctx, `SELECT count(*) FROM pg_stat_activity
			WHERE datname = current_database() AND state LIKE 'idle in transaction%'`).Scan(&inTransaction); err != nil {
			t.Error(err)
		}
		inUse = int(w.pool.Stat().AcquiredConns())
		looked = true
		return true
	})
	w = newWorker(t, payments.url, nil)
	id, jobID := w.placeOrder(t, 500)
	if err := w.work(w.running(t, jobID)); err != nil {
		t.Fatal(err)
	}
	if !looked {
		t.Fatal("payments was never called")
	}
	if inTransaction != 0 {
		t.Errorf("%d session(s) of the database were in a transaction during the charge, want none", inTransaction)
	}
	if inUse != 0 {
		t.Errorf("the worker's pool had %d connection(s) in use during the charge, want none", inUse)
	}
	if got := w.order(t, id); got.status != "completed" {
		t.Errorf("order status = %s, want completed", got.status)
	}
}

// A job can run twice at once: River rescues a job whose worker looks dead,
// and it may only be slow. Both runs read the order as pending and charge
// it, with the same key, so both get the same charge; one completes the
// order, the other finds it completed and changes nothing. The stand-in for
// payments-sim answers neither charge until both have arrived, so both runs
// have read the order before either completes it.
func TestAJobRunTwiceAtOnceChargesOnceAndCompletesOnce(t *testing.T) {
	t.Parallel()
	var arrived sync.WaitGroup
	arrived.Add(2)
	payments := newFakePayments(t, func(http.ResponseWriter, *http.Request) bool {
		arrived.Done()
		arrived.Wait()
		return true
	})
	w := newWorker(t, payments.url, nil)
	id, jobID := w.placeOrder(t, 700)
	job := w.running(t, jobID)
	errs := make([]error, 2)
	var runs sync.WaitGroup
	for i := range 2 {
		runs.Go(func() { errs[i] = w.work(job) })
	}
	runs.Wait()
	for i, err := range errs {
		if err != nil {
			t.Errorf("run %d: %v", i, err)
		}
	}
	charges := payments.received()
	if len(charges) != 2 || charges[0].key != id.String() || charges[1].key != id.String() {
		t.Errorf("charges = %+v, want two, both with key %s", charges, id)
	}
	if got := w.order(t, id); got.status != "completed" || got.chargeID == nil || *got.chargeID != "ch-"+id.String() {
		t.Errorf("order = %+v, want completed with the one charge", got)
	}
	if state, _ := w.jobState(t, jobID); state != "completed" {
		t.Errorf("job state = %s, want completed", state)
	}
	if n := w.completions(t); n != 1 {
		t.Errorf("order_completion_seconds observed %d orders, want 1: the second run changed nothing", n)
	}
}

// A run after the order was completed, as after a worker died between its
// commit and River hearing of it, charges nothing.
func TestACompletedOrderOnlyHasItsJobCompleted(t *testing.T) {
	t.Parallel()
	payments := newFakePayments(t, nil)
	w := newWorker(t, payments.url, nil)
	id, jobID := w.placeOrder(t, 900)
	if _, err := w.db.Exec(context.Background(), `UPDATE orders SET status = 'completed', completed_at = now(),
		charge_id = 'ch-earlier' WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
	if err := w.work(w.running(t, jobID)); err != nil {
		t.Fatal(err)
	}
	if n := len(payments.received()); n != 0 {
		t.Errorf("payments got %d charges for a completed order, want none", n)
	}
	if got := w.order(t, id); *got.chargeID != "ch-earlier" {
		t.Errorf("charge_id = %s, want the earlier charge left alone", *got.chargeID)
	}
}

// When the charge fails, by a 503, a timeout or no answer at all, the
// attempt fails, so River tries again later, and the order stays pending.
func TestAFailedChargeLeavesTheOrderPending(t *testing.T) {
	t.Parallel()
	unavailable := newFakePayments(t, func(w http.ResponseWriter, _ *http.Request) bool {
		http.Error(w, `{"error": "payment provider unavailable"}`, http.StatusServiceUnavailable)
		return false
	})
	slow := newFakePayments(t, func(_ http.ResponseWriter, r *http.Request) bool {
		<-r.Context().Done()
		return false
	})
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	refused := "http://" + ln.Addr().String()
	_ = ln.Close()

	for _, tt := range []struct {
		name, url, want string
	}{
		{"503", unavailable.url, "payments-sim answered 503"},
		{"timeout", slow.url, context.DeadlineExceeded.Error()},
		{"refused", refused, "connection refused"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			w := newWorker(t, tt.url, map[string]string{"CHARGE_TIMEOUT": "100ms"})
			var logged strings.Builder
			w.worker.failures = &chargeFailures{log: slog.New(slog.NewTextHandler(&logged, nil))}
			id, jobID := w.placeOrder(t, 100)
			began := time.Now()
			err := w.work(w.running(t, jobID))
			if err == nil || !strings.Contains(err.Error(), tt.want) {
				t.Errorf("Work() = %v, want an error with %q", err, tt.want)
			}
			if took := time.Since(began); took > time.Second {
				t.Errorf("the attempt took %s, want it to give up at the 100ms charge timeout", took)
			}
			if got := w.order(t, id); got.status != "pending" || got.chargeID != nil {
				t.Errorf("order = %+v, want pending with no charge", got)
			}
			if n := w.completions(t); n != 0 {
				t.Errorf("order_completion_seconds observed %d orders, want none", n)
			}
			if got := logged.String(); !strings.Contains(got, "level=WARN") || !strings.Contains(got, tt.want) || !strings.Contains(got, id.String()) {
				t.Errorf("logged %q, want a warning with the order and %q", got, tt.want)
			}
		})
	}
}

// At shutdown, a job still running once the soft stop's time is up is
// cancelled and put back in the queue, available at once, with the attempt
// not counted, so another worker picks it up where it would have retried.
func TestAStopInterruptsAJobStillRunning(t *testing.T) {
	t.Parallel()
	arrived := make(chan struct{})
	payments := newFakePayments(t, func(_ http.ResponseWriter, r *http.Request) bool {
		close(arrived)
		<-r.Context().Done()
		return false
	})
	w := newWorker(t, payments.url, map[string]string{"SOFT_STOP_TIMEOUT": "200ms", "CHARGE_TIMEOUT": "5s"})
	id, jobID := w.placeOrder(t, 300)
	w.jobs.start()
	select {
	case <-arrived:
	case <-time.After(10 * time.Second):
		t.Fatal("the job didn't reach payments within 10 s")
	}

	began := time.Now()
	w.jobs.stop()
	if took := time.Since(began); took > 2*time.Second {
		t.Errorf("the stop took %s, want it to give up on the job after the 200ms soft stop", took)
	}
	if state, attempt := w.jobState(t, jobID); state != "available" || attempt != 0 {
		t.Errorf("job state %s, attempt %d; want available, with the interrupted attempt not counted", state, attempt)
	}
	if got := w.order(t, id); got.status != "pending" {
		t.Errorf("order status = %s, want pending", got.status)
	}
	waitFor(t, func() bool { return testutil.ToFloat64(w.metrics.attempts.WithLabelValues("interrupted")) == 1 })
}

func TestOutcome(t *testing.T) {
	t.Parallel()
	for _, tt := range []struct {
		kind  river.EventKind
		state rivertype.JobState
		want  string
	}{
		{river.EventKindJobCompleted, rivertype.JobStateCompleted, "completed"},
		{river.EventKindJobFailed, rivertype.JobStateRetryable, "retried"},
		{river.EventKindJobFailed, rivertype.JobStateAvailable, "retried"},
		{river.EventKindJobFailed, rivertype.JobStateDiscarded, "discarded"},
		{river.EventKindJobCancelled, rivertype.JobStateCancelled, "cancelled"},
		{river.EventKindJobSnoozed, rivertype.JobStateScheduled, "snoozed"},
		{river.EventKindJobInterrupted, rivertype.JobStateAvailable, "interrupted"},
		{river.EventKindQueuePaused, "", ""},
	} {
		if got := outcome(&river.Event{Kind: tt.kind, Job: &rivertype.JobRow{State: tt.state}}); got != tt.want {
			t.Errorf("outcome(%s, %s) = %q, want %q", tt.kind, tt.state, got, tt.want)
		}
	}
}

// River logs every failed attempt at info, so it gets warnings and errors
// only, unless the worker logs at debug.
func TestRiverLogsOnlyWarningsUnlessDebugging(t *testing.T) {
	t.Parallel()
	var out strings.Builder
	log := slog.New(slog.NewTextHandler(&out, &slog.HandlerOptions{Level: slog.LevelDebug}))
	r := riverLogger(log, slog.LevelInfo).With("component", "river")
	r.Info("Job errored; retrying")
	r.Warn("notifier unhealthy")
	if got := out.String(); strings.Contains(got, "Job errored") || !strings.Contains(got, "notifier unhealthy") {
		t.Errorf("logged %q, want the warning only", got)
	}
	out.Reset()
	riverLogger(log, slog.LevelDebug).Info("Job errored; retrying")
	if !strings.Contains(out.String(), "Job errored") {
		t.Error("at LOG_LEVEL=debug, River's info lines were dropped")
	}
}

func TestCompletionBucketsHaveTheFreshnessThreshold(t *testing.T) {
	t.Parallel()
	for _, b := range completionBuckets {
		if b == 30 {
			return
		}
	}
	t.Error("completionBuckets has no 30 s edge, the freshness SLO's threshold")
}

func TestLoadSettings(t *testing.T) {
	t.Parallel()
	env := config.FromLookup(func(string) (string, bool) { return "", false })
	got := loadSettings(env)
	want := settings{paymentsURL: "http://payments-sim:8080", chargeTimeout: 2 * time.Second, maxWorkers: 10,
		jobTimeout: 10 * time.Second, rescueAfter: time.Minute, softStop: 10 * time.Second}
	if err := env.Err(); err != nil || got != want {
		t.Errorf("defaults = %+v, %v; want %+v", got, err, want)
	}

	vars := map[string]string{"PAYMENTS_URL": "payments-sim", "CHARGE_TIMEOUT": "10s", "MAX_WORKERS": "0",
		"RESCUE_STUCK_JOBS_AFTER": "5s", "SOFT_STOP_TIMEOUT": "0s"}
	env = config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	loadSettings(env)
	err := env.Err()
	for _, want := range []string{"PAYMENTS_URL:", "CHARGE_TIMEOUT: must be positive and shorter than JOB_TIMEOUT",
		"MAX_WORKERS: must be at least 1", "RESCUE_STUCK_JOBS_AFTER: must be longer than JOB_TIMEOUT",
		"SOFT_STOP_TIMEOUT: must be positive"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("condition not met within 5s")
		}
		time.Sleep(10 * time.Millisecond)
	}
}
