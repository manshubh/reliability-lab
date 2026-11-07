package httpserver

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"reliability-lab/app/internal/config"
)

// start serves routes on a free local port until the returned cancel is
// called; done receives Serve's result.
func start(t *testing.T, cfg Config, routes http.Handler, checks ...Check) (base string, cancel context.CancelFunc, done <-chan error) {
	t.Helper()
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	s := New(cfg, log, prometheus.NewRegistry(), routes, checks...)
	ctx, cancel := context.WithCancel(context.Background())
	errc := make(chan error, 1)
	go func() { errc <- s.Serve(ctx, ln) }()
	t.Cleanup(cancel)
	return "http://" + ln.Addr().String(), cancel, errc
}

// get sends a request on a new connection each time, so a reused keep-alive
// connection can't hide whether the server still accepts new ones.
func get(base, path string) (int, string, error) {
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}, Timeout: 5 * time.Second}
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, base+path, nil)
	if err != nil {
		return 0, "", err
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, "", err
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body), nil
}

func mustGet(t *testing.T, base, path string) (int, string) {
	t.Helper()
	code, body, err := get(base, path)
	if err != nil {
		t.Fatalf("GET %s: %v", path, err)
	}
	return code, body
}

func TestLivenessIgnoresTheChecksAndReadinessDoesNot(t *testing.T) {
	var dbDown atomic.Bool
	db := Check{Name: "database", Check: func(context.Context) error {
		if dbDown.Load() {
			return errors.New("connection refused")
		}
		return nil
	}}
	base, _, _ := start(t, Config{ShutdownTimeout: time.Second}, http.NewServeMux(), db)

	if code, _ := mustGet(t, base, "/readyz"); code != http.StatusOK {
		t.Errorf("/readyz = %d with the database up, want 200", code)
	}
	dbDown.Store(true)
	code, body := mustGet(t, base, "/readyz")
	if code != http.StatusServiceUnavailable || !strings.Contains(body, "database: connection refused") {
		t.Errorf("/readyz = %d %q with the database down, want 503 naming the check", code, body)
	}
	if code, _ := mustGet(t, base, "/livez"); code != http.StatusOK {
		t.Errorf("/livez = %d with the database down, want 200: liveness must not check dependencies", code)
	}
}

func TestShutdownFailsReadinessThenDrains(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	routes := http.NewServeMux()
	routes.HandleFunc("GET /slow", func(w http.ResponseWriter, _ *http.Request) {
		close(entered)
		<-release
		_, _ = w.Write([]byte("done"))
	})
	routes.HandleFunc("GET /fast", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("fast"))
	})
	const delay = 300 * time.Millisecond
	base, cancel, done := start(t, Config{ShutdownDelay: delay, ShutdownTimeout: 5 * time.Second}, routes)

	slow := make(chan int, 1)
	go func() {
		code, _, _ := get(base, "/slow")
		slow <- code
	}()
	<-entered
	cancel()

	// During the delay: not ready, but new requests are still served.
	waitFor(t, func() bool { c, _, _ := get(base, "/readyz"); return c == http.StatusServiceUnavailable })
	if code, body := mustGet(t, base, "/fast"); code != http.StatusOK || body != "fast" {
		t.Errorf("GET /fast during the delay = %d %q, want 200: the server must keep serving until the endpoint is gone", code, body)
	}

	// After the delay, Serve waits for the in-flight request.
	time.Sleep(delay + 100*time.Millisecond)
	select {
	case err := <-done:
		t.Fatalf("Serve returned %v while a request was still in flight", err)
	default:
	}
	close(release)
	if code := <-slow; code != http.StatusOK {
		t.Errorf("in-flight request = %d, want 200: draining must let it finish", code)
	}
	if err := <-done; err != nil {
		t.Errorf("Serve() = %v, want nil after a clean drain", err)
	}
	if _, _, err := get(base, "/fast"); err == nil {
		t.Error("a request after shutdown succeeded, want the connection refused")
	}
}

func TestShutdownGivesUpAtTheTimeout(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	t.Cleanup(func() { close(release) })
	routes := http.NewServeMux()
	routes.HandleFunc("GET /stuck", func(http.ResponseWriter, *http.Request) {
		close(entered)
		<-release
	})
	base, cancel, done := start(t, Config{ShutdownTimeout: 200 * time.Millisecond}, routes)
	go func() { _, _, _ = get(base, "/stuck") }()
	<-entered
	cancel()

	select {
	case err := <-done:
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("Serve() = %v, want the drain deadline exceeded", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("Serve didn't return after its shutdown timeout")
	}
}

// A service's own stop runs once readiness fails, while the probes and
// /metrics are still served, and the server only stops after it returns.
func TestShutdownRunsTheServicesStopFirst(t *testing.T) {
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	base := "http://" + ln.Addr().String()
	s := New(Config{ShutdownTimeout: time.Second}, slog.New(slog.DiscardHandler), prometheus.NewRegistry(), http.NewServeMux())
	stopping, release := make(chan struct{}), make(chan struct{})
	s.OnShutdown(func() {
		close(stopping)
		<-release
	})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- s.Serve(ctx, ln) }()
	waitFor(t, func() bool { c, _, _ := get(base, "/livez"); return c == http.StatusOK })

	cancel()
	<-stopping
	if code, _ := mustGet(t, base, "/readyz"); code != http.StatusServiceUnavailable {
		t.Errorf("/readyz = %d while the service stops, want 503", code)
	}
	if code, _ := mustGet(t, base, "/metrics"); code != http.StatusOK {
		t.Errorf("/metrics = %d while the service stops, want 200: its last metrics must still be scraped", code)
	}
	select {
	case err := <-done:
		t.Fatalf("Serve returned %v before the service's stop did", err)
	case <-time.After(100 * time.Millisecond):
	}
	close(release)
	if err := <-done; err != nil {
		t.Errorf("Serve() = %v, want nil", err)
	}
}

func TestProbesAndScrapesAreNotCounted(t *testing.T) {
	routes := http.NewServeMux()
	routes.HandleFunc("GET /items/{id}", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("item"))
	})
	base, _, _ := start(t, Config{ShutdownTimeout: time.Second}, routes)
	for _, path := range []string{"/livez", "/readyz", "/metrics", "/items/7"} {
		mustGet(t, base, path)
	}
	_, metrics := mustGet(t, base, "/metrics")
	if !strings.Contains(metrics, `http_server_requests_total{code="200",method="GET",route="/items/{id}"} 1`) {
		t.Errorf("/metrics has no count for the /items/{id} route:\n%s", metrics)
	}
	for _, route := range []string{"/livez", "/readyz", "/metrics"} {
		if strings.Contains(metrics, `route="`+route+`"`) {
			t.Errorf("/metrics counts %s, want probes and scrapes left out", route)
		}
	}
}

func TestLoadConfig(t *testing.T) {
	l := config.FromLookup(func(string) (string, bool) { return "", false })
	if got, want := LoadConfig(l), (Config{Addr: ":8080", ShutdownDelay: 5 * time.Second, ShutdownTimeout: 20 * time.Second}); got != want {
		t.Errorf("LoadConfig() defaults = %+v, want %+v", got, want)
	}

	vars := map[string]string{"SHUTDOWN_DELAY": "-1s", "SHUTDOWN_TIMEOUT": "0s"}
	l = config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	LoadConfig(l)
	err := l.Err()
	for _, want := range []string{"SHUTDOWN_DELAY: must not be negative", "SHUTDOWN_TIMEOUT: must be positive"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("condition not met within 2s")
		}
		time.Sleep(10 * time.Millisecond)
	}
}
