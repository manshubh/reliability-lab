// Command orders stores orders: POST /internal/orders places one, once,
// however many times the client sends it, and queues the job that will
// process it; GET /internal/orders/{id} reads one back. It is internal: the
// api service calls it, and the gateway never routes to it.
//
// Settings: DATABASE_URL (required), the pool's DB_MAX_CONNS (8),
// DB_CONNECT_TIMEOUT (2s) and DB_PING_TIMEOUT (500ms) (see
// internal/database), REQUEST_TIMEOUT (2s), LOG_LEVEL (info), ADDR (:8080),
// SHUTDOWN_DELAY (5s) and SHUTDOWN_TIMEOUT (20s).
package main

import (
	"context"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/riverqueue/river"
	"github.com/riverqueue/river/riverdriver/riverpgxv5"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/httpserver"
	"reliability-lab/app/internal/telemetry"
)

const service = "orders"

func main() {
	os.Exit(run())
}

func run() int {
	// Every setting is read before any is checked, so a bad pod spec is
	// reported in full by the first crash.
	env := config.New()
	serverConfig := httpserver.LoadConfig(env)
	level := telemetry.LogLevel(env)
	dbConfig := database.LoadConfig(env)
	timeout := loadRequestTimeout(env)

	version, _ := telemetry.BuildInfo()
	log := telemetry.NewLogger(os.Stdout, level, service, version)
	if err := env.Err(); err != nil {
		log.Error("invalid configuration", "problems", strings.Split(err.Error(), "\n"))
		return 1
	}

	shutdownTracing := telemetry.SetupTracing(service, version)
	defer func() { _ = shutdownTracing(context.Background()) }()

	// The pool opens no connection yet: if the database is down, orders
	// starts anyway, and readiness keeps it out of the Service until the
	// database answers.
	pool, err := database.NewPool(dbConfig)
	if err != nil {
		log.Error("couldn't create the database pool", "error", err.Error())
		return 1
	}
	defer pool.Close()
	// Only inserts: no queues and no workers, so this client never polls
	// or runs a job. The worker runs them.
	jobs, err := river.NewClient(riverpgxv5.New(pool), &river.Config{Logger: log})
	if err != nil {
		log.Error("couldn't create the job queue's client", "error", err.Error())
		return 1
	}

	o := &orders{store: &store{pool: pool, jobs: jobs}, timeout: timeout, log: log}
	routes := http.NewServeMux()
	routes.HandleFunc("POST /internal/orders", o.place)
	routes.HandleFunc("GET /internal/orders/{id}", o.get)

	reg := telemetry.NewRegistry()
	reg.MustRegister(database.NewCollector(pool))

	log.Info("starting", "request_timeout", timeout.String())
	server := httpserver.New(serverConfig, log, reg, routes, database.Check(pool))
	if err := server.ListenAndServe(); err != nil {
		log.Error("server failed", "error", err.Error())
		return 1
	}
	return 0
}

// loadRequestTimeout reads REQUEST_TIMEOUT (2s): how long a request's
// database work may take in all. Placing an order takes five round trips
// (begin, the price, the insert, the job, commit), 0.6 ms in all on average
// against a database on the same machine, measured; 2 s leaves room for
// each to be hundreds of milliseconds slower, and still fails a request
// long before the gateway gives up on it, at 15 s.
func loadRequestTimeout(env *config.Loader) time.Duration {
	d := env.Duration("REQUEST_TIMEOUT", 2*time.Second)
	if d <= 0 {
		env.Invalid("REQUEST_TIMEOUT", "must be positive")
	}
	return d
}
