package database

import (
	"context"
	"net"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/pgtest"
)

var pg *pgtest.Server

func TestMain(m *testing.M) {
	os.Exit(pgtest.Run(m, &pg, nil))
}

func env(vars map[string]string) *config.Loader {
	return config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
}

// newPool returns a pool for url, with the default settings unless vars
// says otherwise, closed when the test ends.
func newPool(t *testing.T, url string, vars map[string]string) *pgxpool.Pool {
	t.Helper()
	all := map[string]string{"DATABASE_URL": url}
	for k, v := range vars {
		all[k] = v
	}
	l := env(all)
	cfg := LoadConfig(l)
	if err := l.Err(); err != nil {
		t.Fatal(err)
	}
	pool, err := NewPool(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return pool
}

func TestLoadConfigDefaults(t *testing.T) {
	t.Parallel()
	l := env(map[string]string{"DATABASE_URL": "postgres://orders:pw@orders-db-rw.app:5432/orders"})
	cfg := LoadConfig(l)
	if err := l.Err(); err != nil {
		t.Fatal(err)
	}
	if cfg.pool.MaxConns != 8 || cfg.pool.ConnConfig.ConnectTimeout != 2*time.Second ||
		cfg.pool.PingTimeout != 500*time.Millisecond {
		t.Errorf("max %d, connect timeout %s, ping timeout %s; want 8, 2s and 500ms",
			cfg.pool.MaxConns, cfg.pool.ConnConfig.ConnectTimeout, cfg.pool.PingTimeout)
	}
}

func TestLoadConfigReportsEveryProblemWithoutThePassword(t *testing.T) {
	t.Parallel()
	l := env(map[string]string{
		"DATABASE_URL":       "postgres://orders:s3cret@orders-db-rw.app:notaport/orders",
		"DB_MAX_CONNS":       "0",
		"DB_CONNECT_TIMEOUT": "soon",
		"DB_PING_TIMEOUT":    "-1s",
	})
	LoadConfig(l)
	err := l.Err()
	if err == nil {
		t.Fatal("Err() = nil, want every bad setting")
	}
	for _, want := range []string{"DATABASE_URL: invalid port", "DB_MAX_CONNS: 0 is outside", "DB_CONNECT_TIMEOUT:", "DB_PING_TIMEOUT: must be positive"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
	if strings.Contains(err.Error(), "s3cret") {
		t.Errorf("Err() = %v, which shows the password", err)
	}
}

// Creating the pool connects to nothing, so a service starts even while
// its database is down; the check then fails, promptly.
func TestThePoolIsLazyAndTheCheckFailsWhileNothingAnswers(t *testing.T) {
	t.Parallel()
	// Nothing listens on port 1, so a connection is refused at once.
	pool := newPool(t, "postgres://nobody:pw@127.0.0.1:1/none?sslmode=disable", nil)
	if got := pool.Stat().TotalConns(); got != 0 {
		t.Errorf("a new pool holds %d connections, want none", got)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 800*time.Millisecond)
	defer cancel()
	if err := Check(pool).Check(ctx); err == nil {
		t.Error("the check passed with no database")
	}
}

func TestCheckPassesWhenTheDatabaseAnswers(t *testing.T) {
	t.Parallel()
	pool := newPool(t, pg.NewDatabase(t), nil)
	if err := Check(pool).Check(context.Background()); err != nil {
		t.Errorf("the check failed: %v", err)
	}
}

// A server that accepts the connection and never answers: the connection
// gives up after DB_CONNECT_TIMEOUT, even after the caller that asked for it
// has gone, so it doesn't keep a slot of the pool busy.
func TestConnectTimeoutFreesThePoolAfterTheCallerGivesUp(t *testing.T) {
	t.Parallel()
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			t.Cleanup(func() { _ = conn.Close() })
		}
	}()
	pool := newPool(t, "postgres://nobody:pw@"+ln.Addr().String()+"/none?sslmode=disable",
		map[string]string{"DB_CONNECT_TIMEOUT": "300ms"})

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if err := pool.Ping(ctx); err == nil {
		t.Fatal("ping succeeded against a server that never answers")
	}
	if got := pool.Stat().ConstructingConns(); got != 1 {
		t.Fatalf("after the caller gave up, %d connections are opening, want the one still trying", got)
	}
	deadline := time.Now().Add(2 * time.Second)
	for pool.Stat().ConstructingConns() != 0 {
		if time.Now().After(deadline) {
			t.Fatal("the connection was still opening 2 s later: DB_CONNECT_TIMEOUT didn't end it")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestCollectorReportsThePool(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	pool := newPool(t, pg.NewDatabase(t), map[string]string{"DB_MAX_CONNS": "1"})
	c := NewCollector(pool)

	held, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatal(err)
	}
	// With the only connection held, a second caller waits for it...
	acquired := make(chan error, 1)
	go func() {
		conn, err := pool.Acquire(ctx)
		if err == nil {
			conn.Release()
		}
		acquired <- err
	}()
	// ...and one with a short deadline gives up.
	short, cancel := context.WithTimeout(ctx, 20*time.Millisecond)
	defer cancel()
	if conn, err := pool.Acquire(short); err == nil {
		conn.Release()
		t.Fatal("acquired a second connection from a pool of one")
	}
	if err := testutil.CollectAndCompare(c, strings.NewReader(`
# HELP db_pool_connections Connections in the pool, by state: in_use by a caller, idle, or opening.
# TYPE db_pool_connections gauge
db_pool_connections{state="idle"} 0
db_pool_connections{state="in_use"} 1
db_pool_connections{state="opening"} 0
# HELP db_pool_connections_max The most connections the pool may hold (DB_MAX_CONNS).
# TYPE db_pool_connections_max gauge
db_pool_connections_max 1
# HELP db_pool_acquires_canceled_total Requests for a connection given up because the caller's deadline passed or it went away.
# TYPE db_pool_acquires_canceled_total counter
db_pool_acquires_canceled_total 1
`), "db_pool_connections", "db_pool_connections_max", "db_pool_acquires_canceled_total"); err != nil {
		t.Error(err)
	}

	time.Sleep(50 * time.Millisecond)
	held.Release()
	if err := <-acquired; err != nil {
		t.Fatal(err)
	}
	if err := testutil.CollectAndCompare(c, strings.NewReader(`
# HELP db_pool_acquires_total Connections handed out by the pool.
# TYPE db_pool_acquires_total counter
db_pool_acquires_total 2
# HELP db_pool_acquire_waits_total Connections handed out only after a wait, because none was idle.
# TYPE db_pool_acquire_waits_total counter
db_pool_acquire_waits_total 2
# HELP db_pool_connections_opened_total Connections the pool opened.
# TYPE db_pool_connections_opened_total counter
db_pool_connections_opened_total 1
`), "db_pool_acquires_total", "db_pool_acquire_waits_total", "db_pool_connections_opened_total"); err != nil {
		t.Error(err)
	}
	// The waiter waited at least the 50 ms the connection was held.
	if waited := counterValue(t, c, "db_pool_acquire_wait_seconds_total"); waited < 0.05 {
		t.Errorf("db_pool_acquire_wait_seconds_total = %v, want at least 0.05", waited)
	}
}

func counterValue(t *testing.T, c prometheus.Collector, name string) float64 {
	t.Helper()
	reg := prometheus.NewPedanticRegistry()
	reg.MustRegister(c)
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range families {
		if f.GetName() == name {
			return f.GetMetric()[0].GetCounter().GetValue()
		}
	}
	t.Fatalf("no metric %s", name)
	return 0
}
