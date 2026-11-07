// Command payments-sim stands in for a third-party payment provider: the
// worker charges it once for every order. Its latency and error rate come
// from the environment, so an experiment can make the provider slow or
// failing without touching any code.
//
// A charge sent with an Idempotency-Key is made once: the same request again
// gets the first answer back, as from a real provider, so a client may retry.
//
// Settings: LATENCY (50ms), ERROR_RATE (0, a fraction from 0 to 1),
// IDEMPOTENCY_KEYS (25000) and IDEMPOTENCY_TTL (1h) (see loadCharger),
// LOG_LEVEL (info), ADDR (:8080), SHUTDOWN_DELAY (5s) and SHUTDOWN_TIMEOUT
// (20s).
package main

import (
	"context"
	"net/http"
	"os"
	"strings"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/httpserver"
	"reliability-lab/app/internal/telemetry"
)

const service = "payments-sim"

func main() {
	os.Exit(run())
}

func run() int {
	// Every setting is read before any is checked, so a bad pod spec is
	// reported in full by the first crash.
	env := config.New()
	serverConfig := httpserver.LoadConfig(env)
	level := telemetry.LogLevel(env)
	charger := loadCharger(env)

	version, _ := telemetry.BuildInfo()
	log := telemetry.NewLogger(os.Stdout, level, service, version)
	if err := env.Err(); err != nil {
		log.Error("invalid configuration", "problems", strings.Split(err.Error(), "\n"))
		return 1
	}
	charger.log = log

	shutdownTracing := telemetry.SetupTracing(service, version)
	defer func() { _ = shutdownTracing(context.Background()) }()

	routes := http.NewServeMux()
	routes.HandleFunc("POST /charge", charger.charge)

	reg := telemetry.NewRegistry()
	reg.MustRegister(charger.metrics()...)

	log.Info("starting", "latency", charger.latency.String(), "error_rate", charger.errorRate,
		"idempotency_keys", charger.replays.limit, "idempotency_ttl", charger.replays.ttl.String())
	server := httpserver.New(serverConfig, log, reg, routes)
	if err := server.ListenAndServe(); err != nil {
		log.Error("server failed", "error", err.Error())
		return 1
	}
	return 0
}
