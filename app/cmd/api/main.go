// Command api is the lab's public surface: the gateway sends every journey
// here. It serves the catalog itself, from the database or from memory
// (browse), and hands orders to the orders service (place order, view order),
// passing on its answers.
//
//   - GET /catalog?after=<id>&limit=<n>: a page of the catalog, by id.
//   - GET /catalog/{id}: one item.
//   - POST /orders, with an Idempotency-Key header: orders places the order.
//   - GET /orders/{id}: orders reads it back.
//
// Settings: DATABASE_URL (required), the pool's DB_MAX_CONNS (8),
// DB_CONNECT_TIMEOUT (2s) and DB_PING_TIMEOUT (500ms) (see
// internal/database), REQUEST_TIMEOUT (2s), STALE_CACHE (on), CACHE_FRESH_FOR
// (2m), CACHE_PATIENCE (100ms), CACHE_MAX_AGE (1h), CACHE_MAX_ITEMS (20000),
// ORDERS_URL (http://orders:8080), ORDERS_TIMEOUT (3s), LOG_LEVEL (info), ADDR
// (:8080), SHUTDOWN_DELAY (5s) and SHUTDOWN_TIMEOUT (20s).
package main

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/database"
	"reliability-lab/app/internal/httpserver"
	"reliability-lab/app/internal/telemetry"
)

const service = "api"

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
	s := loadSettings(env)

	version, _ := telemetry.BuildInfo()
	log := telemetry.NewLogger(os.Stdout, level, service, version)
	if err := env.Err(); err != nil {
		log.Error("invalid configuration", "problems", strings.Split(err.Error(), "\n"))
		return 1
	}

	shutdownTracing := telemetry.SetupTracing(service, version)
	defer func() { _ = shutdownTracing(context.Background()) }()

	// The pool opens no connection yet: if the database is down, api starts
	// anyway, and readiness keeps it out of the Service until it answers.
	pool, err := database.NewPool(dbConfig)
	if err != nil {
		log.Error("couldn't create the database pool", "error", err.Error())
		return 1
	}
	defer pool.Close()

	reg := telemetry.NewRegistry()
	reg.MustRegister(database.NewCollector(pool))
	c := newCatalog(pool, s, reg, log)
	o := newOrders(s, telemetry.NewClientMetrics(reg), log)

	log.Info("starting", "request_timeout", s.requestTimeout.String(), "stale_cache", s.staleCache,
		"orders_url", s.ordersURL, "orders_timeout", s.ordersTimeout.String())
	// Readiness pings the database only, never orders: browsing needs only
	// the database, and must go on when orders is down. Were orders checked,
	// an orders outage would take every api pod out of the Service, and the
	// catalog with them.
	server := httpserver.New(serverConfig, log, reg, routes(c, o), database.Check(pool))
	if err := server.ListenAndServe(); err != nil {
		log.Error("server failed", "error", err.Error())
		return 1
	}
	return 0
}

func routes(c *catalog, o *orders) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /catalog", c.list)
	mux.HandleFunc("GET /catalog/{id}", c.item)
	mux.HandleFunc("POST /orders", o.place)
	mux.HandleFunc("GET /orders/{id}", o.get)
	return mux
}

type settings struct {
	requestTimeout time.Duration
	staleCache     bool
	cache          cacheSettings
	ordersURL      string
	ordersTimeout  time.Duration
}

// loadSettings reads api's own settings. A bad value is reported through the
// Loader, with every other bad setting.
//
//   - REQUEST_TIMEOUT (2s): how long a question to the database about the
//     catalog may take, as in orders. A request with no old answer to fall back
//     on gets 503 then.
//   - STALE_CACHE (on): whether the catalog's answers are kept in memory, and
//     given out for a while when the database is slow. Off, every request asks
//     the database and waits for it. loadCacheSettings has the rest.
//   - ORDERS_URL (http://orders:8080): where orders is.
//   - ORDERS_TIMEOUT (3s): how long a call to orders may take; then api
//     answers 504. Just longer than orders' own REQUEST_TIMEOUT (2 s), so
//     that when the database is slow, orders gives up first and its 503
//     reaches the client, saying what failed. Were it shorter, api would give
//     up on a request orders might still complete: the client would get a
//     504 for an order that was placed. Timeouts shrink inwards: the gateway
//     waits 15 s, api 3 s, orders' database work 2 s.
func loadSettings(env *config.Loader) settings {
	s := settings{
		requestTimeout: env.Duration("REQUEST_TIMEOUT", 2*time.Second),
		staleCache:     env.Bool("STALE_CACHE", true),
		ordersURL:      env.String("ORDERS_URL", "http://orders:8080"),
		ordersTimeout:  env.Duration("ORDERS_TIMEOUT", 3*time.Second),
	}
	if s.requestTimeout <= 0 {
		env.Invalid("REQUEST_TIMEOUT", "must be positive")
	}
	s.cache = loadCacheSettings(env)
	if s.staleCache && s.cache.patience >= s.requestTimeout {
		env.Invalid("CACHE_PATIENCE", fmt.Sprintf("%s isn't shorter than REQUEST_TIMEOUT (%s), so the database would be given up on "+
			"before anybody gets an old answer; change one of the two, or set STALE_CACHE=off", s.cache.patience, s.requestTimeout))
	}
	if u, err := url.Parse(s.ordersURL); err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		env.Invalid("ORDERS_URL", fmt.Sprintf("%q isn't an http:// or https:// URL with a host", s.ordersURL))
	}
	if s.ordersTimeout <= 0 {
		env.Invalid("ORDERS_TIMEOUT", "must be positive")
	}
	return s
}
