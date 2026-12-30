// Command worker processes the orders that orders places. orders queues a
// process_order job with each order, in River, the queue that lives in the
// orders database; the worker works those jobs. For each, it charges
// payments-sim for the order's amount, then marks the order completed with
// the charge's ID.
//
// River delivers each job at least once, so a job can run again: after the
// worker that ran it died, or after an error. The charge carries the order's
// ID as its Idempotency-Key, so payments-sim answers a repeat with the charge
// it already made, and the order is charged once.
//
// It serves no routes of its own: only /livez, /readyz and /metrics.
//
// Settings: DATABASE_URL (required), the pool's DB_MAX_CONNS (8),
// DB_CONNECT_TIMEOUT (2s) and DB_PING_TIMEOUT (500ms) (see
// internal/database), PAYMENTS_URL (http://payments-sim:8080),
// CHARGE_TIMEOUT (2s), MAX_WORKERS (10), JOB_TIMEOUT (10s),
// RESCUE_STUCK_JOBS_AFTER (1m), SOFT_STOP_TIMEOUT (10s), RETRY_JITTER (on) and
// BREAKER (on) (see loadSettings), LOG_LEVEL (info), ADDR (:8080), SHUTDOWN_DELAY (5s) and
// SHUTDOWN_TIMEOUT (20s).
package main

import (
	"context"
	"net/http"
	"os"
	"strings"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/httpserver"
	"reliability-lab/app/internal/telemetry"
)

const service = "worker"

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
	settings := loadSettings(env)

	version, _ := telemetry.BuildInfo()
	log := telemetry.NewLogger(os.Stdout, level, service, version)
	if err := env.Err(); err != nil {
		log.Error("invalid configuration", "problems", strings.Split(err.Error(), "\n"))
		return 1
	}

	shutdownTracing := telemetry.SetupTracing(service, version)
	defer func() { _ = shutdownTracing(context.Background()) }()

	// The pool opens no connection yet: if the database is down, the worker
	// starts anyway, and waits for it, not ready.
	pool, err := database.NewPool(dbConfig)
	if err != nil {
		log.Error("couldn't create the database pool", "error", err.Error())
		return 1
	}
	defer pool.Close()

	reg := telemetry.NewRegistry()
	reg.MustRegister(database.NewCollector(pool))
	m := newMetrics(reg)
	worker := &processOrder{
		pool:     pool,
		payments: newPayments(settings, telemetry.NewClientMetrics(reg)),
		breaker:  newBreaker(settings, reg, log),
		metrics:  m,
		failures: &chargeFailures{log: log},
		log:      log,
	}
	jobs, err := newJobs(pool, jobConfig(settings, riverLogger(log, level), worker), m, log, settings.stopTimeout())
	if err != nil {
		log.Error("couldn't create the job queue's client", "error", err.Error())
		return 1
	}

	log.Info("starting", "payments_url", settings.paymentsURL, "charge_timeout", settings.chargeTimeout.String(),
		"max_workers", settings.maxWorkers, "job_timeout", settings.jobTimeout.String(),
		"rescue_stuck_jobs_after", settings.rescueAfter.String(), "soft_stop_timeout", settings.softStop.String(),
		"retry_jitter", settings.retryJitter, "breaker", settings.breaker)
	// No routes: the probes and /metrics are all the worker serves.
	server := httpserver.New(serverConfig, log, reg, http.NewServeMux(), database.Check(pool), jobs.check())
	server.OnShutdown(jobs.stop)
	go jobs.start()
	if err := server.ListenAndServe(); err != nil {
		log.Error("server failed", "error", err.Error())
		return 1
	}
	return 0
}
