package telemetry

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/trace"
)

func traceIDSeen(t *testing.T, header string) trace.SpanContext {
	t.Helper()
	var seen trace.SpanContext
	h := TraceRequests(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		seen = trace.SpanContextFromContext(r.Context())
	}))
	req := httptest.NewRequestWithContext(context.Background(), http.MethodPost, "/charge", nil)
	if header != "" {
		req.Header.Set("traceparent", header)
	}
	h.ServeHTTP(httptest.NewRecorder(), req)
	return seen
}

func TestTracingContinuesAnIncomingTrace(t *testing.T) {
	shutdown := SetupTracing("svc", "v1")
	t.Cleanup(func() { _ = shutdown(context.Background()) })

	sc := traceIDSeen(t, "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	if got := sc.TraceID().String(); got != "4bf92f3577b34da6a3ce929d0e0e4736" {
		t.Errorf("trace ID = %s, want the one from the traceparent header", got)
	}
	if sc.SpanID().String() == "00f067aa0ba902b7" {
		t.Error("span ID is the caller's, want a new span for this server")
	}
}

func TestTracingStartsATraceWhenNoneArrives(t *testing.T) {
	shutdown := SetupTracing("svc", "v1")
	t.Cleanup(func() { _ = shutdown(context.Background()) })

	if sc := traceIDSeen(t, ""); !sc.IsValid() {
		t.Errorf("span context = %v, want a new valid trace", sc)
	}
}

// A call made with a span in its context carries that span's trace in its
// traceparent header, so the service called continues the trace.
func TestTraceCallsSendsTheTrace(t *testing.T) {
	shutdown := SetupTracing("svc", "v1")
	t.Cleanup(func() { _ = shutdown(context.Background()) })

	var got string
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		got = r.Header.Get("traceparent")
	}))
	defer server.Close()
	ctx, span := otel.Tracer("test").Start(context.Background(), "job")
	defer span.End()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, server.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := (&http.Client{Transport: TraceCalls(http.DefaultTransport)}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if want := span.SpanContext().TraceID().String(); !strings.Contains(got, want) {
		t.Errorf("traceparent = %q, want it to carry trace %s", got, want)
	}
}
