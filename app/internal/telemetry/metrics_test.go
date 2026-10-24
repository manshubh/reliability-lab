package telemetry

import (
	"context"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
)

// serve sends one request through the middleware and a small mux.
func serve(t *testing.T, m *HTTPMetrics, req *http.Request) {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("POST /charge", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
	})
	mux.HandleFunc("GET /items/{id}", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("GET /slow", func(http.ResponseWriter, *http.Request) {
		// Gives up without writing, as a handler does once its client has left.
	})
	m.Middleware(mux).ServeHTTP(httptest.NewRecorder(), req)
}

func TestMiddlewareLabelsByRoutePattern(t *testing.T) {
	ctx := context.Background()
	gone, cancel := context.WithCancel(ctx)
	cancel()

	tests := []struct {
		name                string
		req                 *http.Request
		method, route, code string
	}{
		{"pattern, not path", httptest.NewRequestWithContext(ctx, http.MethodGet, "/items/42", nil), "GET", "/items/{id}", "200"},
		{"status from handler", httptest.NewRequestWithContext(ctx, http.MethodPost, "/charge", nil), "POST", "/charge", "503"},
		{"no route", httptest.NewRequestWithContext(ctx, http.MethodGet, "/no/such/path", nil), "GET", "unmatched", "404"},
		{"unknown method", httptest.NewRequestWithContext(ctx, "BREW", "/charge", nil), "other", "unmatched", "405"},
		{"client went away", httptest.NewRequestWithContext(gone, http.MethodGet, "/slow", nil), "GET", "/slow", "499"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			reg := prometheus.NewRegistry()
			m := NewHTTPMetrics(reg)
			serve(t, m, tt.req)

			got := testutil.ToFloat64(m.requests.WithLabelValues(tt.method, tt.route, tt.code))
			if got != 1 {
				t.Errorf("http_server_requests_total{method=%q,route=%q,code=%q} = %v, want 1",
					tt.method, tt.route, tt.code, got)
			}
			// One series in the counter, and one histogram for the duration:
			// nothing else, such as the raw path, created a series.
			if n := testutil.CollectAndCount(m.requests); n != 1 {
				t.Errorf("counter has %d series, want 1", n)
			}
			if n := testutil.CollectAndCount(m.duration); n != 1 {
				t.Errorf("histogram has %d series, want 1", n)
			}
		})
	}
}

func TestDurationBucketsHaveTheSLOThresholds(t *testing.T) {
	edges := map[float64]bool{}
	for _, b := range DurationBuckets {
		edges[b] = true
	}
	for _, want := range []float64{0.25, 0.5} {
		if !edges[want] {
			t.Errorf("DurationBuckets has no %v s edge", want)
		}
	}
}

func TestRegistryHasBuildInfo(t *testing.T) {
	reg := NewRegistry()
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	names := map[string]bool{}
	for _, f := range families {
		names[f.GetName()] = true
	}
	want := []string{"build_info", "go_goroutines"}
	// The process collector reads /proc, so it has these only on Linux.
	if runtime.GOOS == "linux" {
		want = append(want, "process_cpu_seconds_total", "process_resident_memory_bytes")
	}
	for _, name := range want {
		if !names[name] {
			t.Errorf("registry has no %s", name)
		}
	}
	err = testutil.GatherAndCompare(reg, strings.NewReader(`
# HELP build_info Always 1; the labels say which build this process runs.
# TYPE build_info gauge
build_info{revision="unknown",version="(devel)"} 1
`), "build_info")
	if err != nil {
		t.Error(err)
	}
}
