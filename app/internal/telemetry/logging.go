// Package telemetry is what every service uses to be observable: JSON logs that
// carry the trace ID, Prometheus metrics, and trace context that crosses
// service boundaries.
package telemetry

import (
	"context"
	"fmt"
	"io"
	"log/slog"

	"go.opentelemetry.io/otel/trace"

	"reliability-lab/app/internal/config"
)

// LogLevel reads LOG_LEVEL (debug, info, warn or error; info by default). An
// unknown level is reported through the Loader, with every other bad setting.
func LogLevel(l *config.Loader) slog.Level {
	name := l.String("LOG_LEVEL", "info")
	var level slog.Level
	if err := level.UnmarshalText([]byte(name)); err != nil {
		l.Invalid("LOG_LEVEL", fmt.Sprintf("%q is not a log level (use debug, info, warn or error)", name))
		return slog.LevelInfo
	}
	return level
}

// NewLogger returns a JSON logger whose every line names the service and its
// version. Lines logged with a request's context also carry its trace_id and
// span_id, so one request's lines can be found across every service it
// touched.
func NewLogger(w io.Writer, level slog.Level, service, version string) *slog.Logger {
	h := slog.NewJSONHandler(w, &slog.HandlerOptions{Level: level})
	return slog.New(traceHandler{h}).With("service", service, "version", version)
}

// traceHandler adds the trace and span IDs from the context to each record.
// It only sees them when the caller logs with a context (InfoContext and the
// like), which is why handlers always pass r.Context().
type traceHandler struct {
	slog.Handler
}

func (h traceHandler) Handle(ctx context.Context, r slog.Record) error {
	if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
		r.AddAttrs(
			slog.String("trace_id", sc.TraceID().String()),
			slog.String("span_id", sc.SpanID().String()),
		)
	}
	return h.Handler.Handle(ctx, r)
}

// WithAttrs and WithGroup must wrap again, or a logger derived with .With
// would lose the trace IDs.
func (h traceHandler) WithAttrs(attrs []slog.Attr) slog.Handler {
	return traceHandler{h.Handler.WithAttrs(attrs)}
}

func (h traceHandler) WithGroup(name string) slog.Handler {
	return traceHandler{h.Handler.WithGroup(name)}
}
