// Package httpserver runs a service's HTTP server the same way in every
// service: probes and metrics next to the service's own routes, and a
// shutdown that loses no request.
//
// Shutdown, on SIGTERM:
//
//  1. Readiness fails at once, while the server keeps serving. A service with
//     work of its own besides requests (the worker's jobs) stops it now, with
//     the functions given to OnShutdown, before anything else.
//  2. It waits ShutdownDelay. Kubernetes removes a terminating pod from its
//     Service's endpoints, but the gateway and kube-proxy only stop sending it
//     requests once that change reaches them. Until then requests keep
//     arriving, and a server that had stopped listening would refuse them.
//  3. It stops accepting connections and lets in-flight requests finish, for
//     up to ShutdownTimeout.
//  4. It exits. Delay plus timeout must stay inside the pod's
//     terminationGracePeriodSeconds, after which the kubelet kills it.
package httpserver

import (
	"context"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/telemetry"
)

// Config says where a service listens and how it shuts down.
type Config struct {
	Addr            string
	ShutdownDelay   time.Duration
	ShutdownTimeout time.Duration
}

// LoadConfig reads ADDR, SHUTDOWN_DELAY and SHUTDOWN_TIMEOUT. A bad value is
// reported through the Loader, with every other bad setting.
func LoadConfig(l *config.Loader) Config {
	c := Config{
		Addr:            l.String("ADDR", ":8080"),
		ShutdownDelay:   l.Duration("SHUTDOWN_DELAY", 5*time.Second),
		ShutdownTimeout: l.Duration("SHUTDOWN_TIMEOUT", 20*time.Second),
	}
	if c.ShutdownDelay < 0 {
		l.Invalid("SHUTDOWN_DELAY", "must not be negative")
	}
	if c.ShutdownTimeout <= 0 {
		l.Invalid("SHUTDOWN_TIMEOUT", "must be positive")
	}
	return c
}

// A Check is one thing the service needs before it can serve, such as its
// database. Readiness runs every check; liveness runs none.
type Check struct {
	Name  string
	Check func(context.Context) error
}

// checkTimeout bounds each readiness check, below the kubelet's one-second
// probe timeout, so a hung dependency fails the probe instead of hanging it.
const checkTimeout = 800 * time.Millisecond

// Server serves a service's routes plus three of its own:
//
//   - GET /livez answers 200 while the process can serve HTTP at all. It
//     checks no dependency: if it did, a slow database would make Kubernetes
//     restart every pod at once, turning a slow dependency into an outage.
//   - GET /readyz answers 503 while shutting down or while a check fails, so
//     the pod gets no traffic it can't serve. Nothing restarts it.
//   - GET /metrics is the Prometheus scrape.
//
// The three share the service's port, so the probes test the server that
// serves traffic. They aren't counted in the request metrics or traced, as
// they would drown the requests that matter.
type Server struct {
	cfg      Config
	log      *slog.Logger
	srv      *http.Server
	checks   []Check
	stops    []func()
	draining atomic.Bool
	// ready is the last readiness answer, so only a change is logged rather
	// than every probe.
	ready atomic.Bool
}

// New returns a server for routes. routes should be the service's
// http.ServeMux: the request metrics take its matched patterns as labels.
// Their metrics are registered on reg, which /metrics serves.
func New(cfg Config, log *slog.Logger, reg *prometheus.Registry, routes http.Handler, checks ...Check) *Server {
	s := &Server{cfg: cfg, log: log, checks: checks}
	s.ready.Store(true)

	mux := http.NewServeMux()
	mux.HandleFunc("GET /livez", s.livez)
	mux.HandleFunc("GET /readyz", s.readyz)
	mux.Handle("GET /metrics", promhttp.HandlerFor(reg, promhttp.HandlerOpts{
		ErrorLog: slog.NewLogLogger(log.Handler(), slog.LevelWarn),
	}))
	// Tracing outside metrics: otelhttp hands on a copy of the request, and
	// the metrics middleware must see the very request the routes' mux
	// writes its pattern into.
	mux.Handle("/", telemetry.TraceRequests(telemetry.NewHTTPMetrics(reg).Middleware(routes)))

	s.srv = &http.Server{
		Handler: mux,
		// A client that opens a connection must send its headers promptly;
		// otherwise idle sockets could pile up without a request ever
		// arriving.
		ReadHeaderTimeout: 5 * time.Second,
		// Longer than the 90 s for which Traefik and Go's default HTTP client
		// keep an idle connection open, so the client side always closes it
		// first. If the server closed first, a client could send a request on
		// a connection that is closing, and get an error for a request no
		// handler ever saw.
		IdleTimeout: 120 * time.Second,
		// No read or write timeout: handlers and their callers own their
		// deadlines, and payments-sim's latency is set per experiment.
		ErrorLog: slog.NewLogLogger(log.Handler(), slog.LevelWarn),
	}
	return s
}

// OnShutdown adds stop to the shutdown: it runs once readiness fails and
// before the delay, while the server goes on serving, the probes and
// /metrics included, so what the stop does is still scraped. stop bounds its
// own time; whatever it takes comes out of the pod's grace period too.
func (s *Server) OnShutdown(stop func()) {
	s.stops = append(s.stops, stop)
}

// ListenAndServe serves on cfg.Addr until the process gets SIGTERM (what the
// kubelet sends) or SIGINT (Ctrl-C), then shuts down as described above. A
// second signal during the shutdown kills the process at once.
func (s *Server) ListenAndServe() error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	go func() {
		<-ctx.Done()
		stop()
	}()
	var lc net.ListenConfig
	ln, err := lc.Listen(ctx, "tcp", s.cfg.Addr)
	if err != nil {
		stop()
		return err
	}
	return s.Serve(ctx, ln)
}

// Serve serves on ln until ctx is done, then shuts down.
func (s *Server) Serve(ctx context.Context, ln net.Listener) error {
	served := make(chan error, 1)
	go func() { served <- s.srv.Serve(ln) }()
	s.log.Info("serving", "addr", ln.Addr().String())

	select {
	case err := <-served:
		return fmt.Errorf("serve: %w", err)
	case <-ctx.Done():
	}

	s.draining.Store(true)
	if len(s.stops) > 0 {
		s.log.Info("shutdown: readiness now fails; stopping the service's own work first")
		for _, stop := range s.stops {
			stop()
		}
		s.log.Info("shutdown: still serving while the endpoint is removed", "delay", s.cfg.ShutdownDelay.String())
	} else {
		s.log.Info("shutdown: readiness now fails; still serving while the endpoint is removed",
			"delay", s.cfg.ShutdownDelay.String())
	}
	time.Sleep(s.cfg.ShutdownDelay)

	s.log.Info("shutdown: no new connections; waiting for in-flight requests",
		"timeout", s.cfg.ShutdownTimeout.String())
	drain, cancel := context.WithTimeout(context.Background(), s.cfg.ShutdownTimeout)
	defer cancel()
	if err := s.srv.Shutdown(drain); err != nil {
		s.log.Error("shutdown: requests still running at the deadline; closing their connections", "error", err)
		_ = s.srv.Close()
		return fmt.Errorf("drain: %w", err)
	}
	s.log.Info("shutdown: stopped")
	return nil
}

func (s *Server) livez(w http.ResponseWriter, _ *http.Request) {
	_, _ = w.Write([]byte("ok\n"))
}

func (s *Server) readyz(w http.ResponseWriter, r *http.Request) {
	if s.draining.Load() {
		http.Error(w, "shutting down", http.StatusServiceUnavailable)
		return
	}
	var failed []string
	for _, c := range s.checks {
		ctx, cancel := context.WithTimeout(r.Context(), checkTimeout)
		err := c.Check(ctx)
		cancel()
		if err != nil {
			failed = append(failed, fmt.Sprintf("%s: %v", c.Name, err))
		}
	}
	ready := len(failed) == 0
	if s.ready.Swap(ready) != ready {
		if ready {
			s.log.InfoContext(r.Context(), "ready again")
		} else {
			s.log.WarnContext(r.Context(), "not ready", "failed", failed)
		}
	}
	if !ready {
		http.Error(w, "not ready: "+strings.Join(failed, "; "), http.StatusServiceUnavailable)
		return
	}
	_, _ = w.Write([]byte("ok\n"))
}
