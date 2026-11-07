package telemetry

import (
	"context"
	"errors"
	"net"
	"net/http"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// ClientMetrics are RED metrics for the calls a service makes to the services
// it depends on, one peer at a time: the rate and errors come from the
// counter, the duration from the histogram, with the server side's buckets,
// so a call and the request it became line up bucket for bucket. A dependency
// in trouble shows here first, from the caller's side, even when it can't
// answer at all.
type ClientMetrics struct {
	requests *prometheus.CounterVec
	duration *prometheus.HistogramVec
}

// NewClientMetrics registers the client metrics on reg.
func NewClientMetrics(reg prometheus.Registerer) *ClientMetrics {
	labels := []string{"peer", "method", "code"}
	m := &ClientMetrics{
		requests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "http_client_requests_total",
			Help: "Calls made to other services, by peer, method and status code; code is timeout or error when no answer came.",
		}, labels),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "http_client_request_duration_seconds",
			Help:    "Time from sending a call to receiving its answer's headers, or to giving up, by peer, method and status code.",
			Buckets: DurationBuckets,
		}, labels),
	}
	reg.MustRegister(m.requests, m.duration)
	return m
}

// RoundTripper measures every call that next sends, under peer: a fixed name
// for the service called, such as "orders", never a URL, which would make a
// series per path. The duration ends when the answer's headers arrive, as
// http.RoundTripper returns then; reading the body is the caller's time.
func (m *ClientMetrics) RoundTripper(peer string, next http.RoundTripper) http.RoundTripper {
	return roundTripperFunc(func(r *http.Request) (*http.Response, error) {
		start := time.Now()
		resp, err := next.RoundTrip(r)
		code := clientCode(resp, err)
		labels := prometheus.Labels{"peer": peer, "method": methodLabel(r.Method), "code": code}
		m.requests.With(labels).Inc()
		m.duration.With(labels).Observe(time.Since(start).Seconds())
		return resp, err
	})
}

// clientCode is the answer's status code, or, when none came, one of two
// fixed values: timeout when the call ran out of time, and error for
// anything else (a refused connection, a reset, no such host, the caller
// giving up). They are kept apart because they mean different things: a
// timeout is a slow peer, an error usually one that isn't there.
func clientCode(resp *http.Response, err error) string {
	if err == nil {
		return strconv.Itoa(resp.StatusCode)
	}
	var netErr net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &netErr) && netErr.Timeout()) {
		return "timeout"
	}
	return "error"
}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (f roundTripperFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
