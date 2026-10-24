package telemetry

import (
	"context"
	"errors"
	"net/http"
	"runtime/debug"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
)

// DurationBuckets are the gateway's histogram buckets (Traefik's, in
// platform/gateway/traefik-values.yaml), so a service's latency and the
// journey's latency line up bucket for bucket. 0.25 s and 0.5 s are the
// latency SLO thresholds and must be bucket edges.
var DurationBuckets = []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10}

// BuildInfo returns the version and VCS revision of this build, from what the
// Go toolchain stamped into the binary. Go stamps no module version for this
// module, only "(devel)", so a build from a git checkout is named after its
// commit instead: the first 12 characters of the revision, with "-dirty" when
// files were modified. `go test` binaries carry no VCS information and report
// "(devel)" and "unknown".
func BuildInfo() (version, revision string) {
	version, revision = "(devel)", "unknown"
	info, ok := debug.ReadBuildInfo()
	if !ok {
		return version, revision
	}
	modified := false
	for _, s := range info.Settings {
		switch s.Key {
		case "vcs.revision":
			revision = s.Value
		case "vcs.modified":
			modified = s.Value == "true"
		}
	}
	switch {
	case info.Main.Version != "" && info.Main.Version != "(devel)":
		version = info.Main.Version
	case revision != "unknown":
		version = revision[:min(12, len(revision))]
		if modified {
			version += "-dirty"
		}
	}
	return version, revision
}

// NewRegistry returns a registry with the Go runtime and process metrics and a
// build_info series, which tells which version each pod runs. It is the
// service's own registry rather than client_golang's global one, so nothing a
// library registers behind our back ends up in the scrape.
func NewRegistry() *prometheus.Registry {
	reg := prometheus.NewRegistry()
	version, revision := BuildInfo()
	buildInfo := prometheus.NewGauge(prometheus.GaugeOpts{
		Name:        "build_info",
		Help:        "Always 1; the labels say which build this process runs.",
		ConstLabels: prometheus.Labels{"version": version, "revision": revision},
	})
	buildInfo.Set(1)
	reg.MustRegister(
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
		buildInfo,
	)
	return reg
}

// HTTPMetrics are RED metrics for a service's own routes: the rate and errors
// come from the request counter, the duration from the histogram.
type HTTPMetrics struct {
	requests *prometheus.CounterVec
	duration *prometheus.HistogramVec
}

// NewHTTPMetrics registers the HTTP metrics on reg.
func NewHTTPMetrics(reg prometheus.Registerer) *HTTPMetrics {
	labels := []string{"method", "route", "code"}
	m := &HTTPMetrics{
		requests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "http_server_requests_total",
			Help: "Requests served, by method, route pattern and status code.",
		}, labels),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "http_server_request_duration_seconds",
			Help:    "Time from receiving a request to the handler returning, by method, route pattern and status code.",
			Buckets: DurationBuckets,
		}, labels),
	}
	reg.MustRegister(m.requests, m.duration)
	return m
}

// Middleware measures every request that next serves. next must be (or end
// in) the http.ServeMux that routes them: the mux writes the matched pattern
// into r.Pattern, and that pattern, never the raw path, becomes the route
// label. A raw path such as /orders/7f3a... would make a series per order, and
// the number of series would grow without bound.
//
// Nothing between this middleware and the mux may replace the request (with
// r.WithContext, for example), or the mux would write the pattern into the
// copy and this middleware would never see it.
func (m *HTTPMetrics) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		sw := &statusWriter{ResponseWriter: w}
		next.ServeHTTP(sw, r)
		labels := prometheus.Labels{
			"method": methodLabel(r.Method),
			"route":  routeLabel(r.Pattern),
			"code":   codeLabel(sw.status, r.Context()),
		}
		m.requests.With(labels).Inc()
		m.duration.With(labels).Observe(time.Since(start).Seconds())
	})
}

// routeLabel turns a ServeMux pattern such as "POST /charge" into "/charge":
// the method has its own label. A request that matched no pattern (a 404 or
// 405 from the mux) has an empty pattern, and all such requests share one
// value, whatever their path.
func routeLabel(pattern string) string {
	if pattern == "" {
		return "unmatched"
	}
	if i := strings.IndexByte(pattern, ' '); i >= 0 {
		return pattern[i+1:]
	}
	return pattern
}

// methodLabel keeps the standard methods and folds anything else into
// "other": the method is chosen by the client, so it can't be trusted to
// keep the label's values few.
func methodLabel(method string) string {
	switch method {
	case http.MethodGet, http.MethodHead, http.MethodPost, http.MethodPut, http.MethodPatch,
		http.MethodDelete, http.MethodOptions, http.MethodConnect, http.MethodTrace:
		return method
	}
	return "other"
}

// codeLabel is the status the handler wrote. A handler that wrote nothing
// either answered 200 implicitly or gave up because the client went away;
// the second is counted as 499, as Traefik and nginx count it, so a request
// nobody received an answer to doesn't count as a success.
func codeLabel(status int, ctx context.Context) string {
	if status == 0 {
		if errors.Is(ctx.Err(), context.Canceled) {
			return "499"
		}
		status = http.StatusOK
	}
	return strconv.Itoa(status)
}

// statusWriter remembers the status code the handler sent.
type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(b []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(b)
}

// Unwrap lets http.ResponseController reach the underlying writer, for
// flushing or per-request deadlines.
func (w *statusWriter) Unwrap() http.ResponseWriter {
	return w.ResponseWriter
}
