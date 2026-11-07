package telemetry

import (
	"context"
	"net/http"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

// SetupTracing installs a tracer provider and the W3C propagators (the
// traceparent and baggage headers) for the whole process, and returns a
// function that flushes and stops it.
//
// No exporter is configured yet, so spans go nowhere. The provider is still
// needed: OpenTelemetry's default provider only forwards a trace ID that
// arrived with a request and never starts one, and the gateway sends none.
// With this one, every request gets a trace ID, every log line carries it,
// and adding a tracing backend later means adding an exporter here.
func SetupTracing(service, version string) func(context.Context) error {
	tp := sdktrace.NewTracerProvider(
		// Keep the caller's sampling decision when there is one, and sample
		// everything else: with no exporter, sampling costs nothing to send.
		sdktrace.WithSampler(sdktrace.ParentBased(sdktrace.AlwaysSample())),
		sdktrace.WithResource(resource.NewSchemaless(
			attribute.String("service.name", service),
			attribute.String("service.version", version),
		)),
	)
	otel.SetTracerProvider(tp)
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(
		propagation.TraceContext{}, propagation.Baggage{},
	))
	return tp.Shutdown
}

// TraceRequests starts a server span for each request that next serves,
// continuing the trace from the request's traceparent header when it has one.
// The span travels in the request's context, which is where the logger finds
// the trace ID.
func TraceRequests(next http.Handler) http.Handler {
	return otelhttp.NewHandler(next, "http.server")
}

// TraceCalls starts a client span for each call that next sends, as a child
// of the span in the request's context, and puts its trace context in the
// call's traceparent header, so the service called continues the same trace
// and its log lines carry the same trace ID.
func TraceCalls(next http.RoundTripper) http.RoundTripper {
	return otelhttp.NewTransport(next)
}
