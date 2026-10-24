package telemetry

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"testing"

	"go.opentelemetry.io/otel/trace"

	"reliability-lab/app/internal/config"
)

func decodeLine(t *testing.T, buf *bytes.Buffer) map[string]any {
	t.Helper()
	var line map[string]any
	if err := json.Unmarshal(buf.Bytes(), &line); err != nil {
		t.Fatalf("log line %q is not JSON: %v", buf.String(), err)
	}
	return line
}

func TestLoggerAddsTraceIDsFromTheContext(t *testing.T) {
	sc := trace.NewSpanContext(trace.SpanContextConfig{
		TraceID:    trace.TraceID{0x4b, 0xf9, 0x2f, 0x35, 0x77, 0xb3, 0x4d, 0xa6, 0xa3, 0xce, 0x92, 0x9d, 0x0e, 0x0e, 0x47, 0x36},
		SpanID:     trace.SpanID{0x00, 0xf0, 0x67, 0xaa, 0x0b, 0xa9, 0x02, 0xb7},
		TraceFlags: trace.FlagsSampled,
	})
	ctx := trace.ContextWithSpanContext(context.Background(), sc)

	var buf bytes.Buffer
	// Derived with .With, to check the trace IDs survive WithAttrs.
	log := NewLogger(&buf, slog.LevelInfo, "payments-sim", "v1.2.3").With("route", "/charge")
	log.InfoContext(ctx, "charged")

	line := decodeLine(t, &buf)
	want := map[string]string{
		"msg":      "charged",
		"service":  "payments-sim",
		"version":  "v1.2.3",
		"route":    "/charge",
		"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
		"span_id":  "00f067aa0ba902b7",
	}
	for k, v := range want {
		if line[k] != v {
			t.Errorf("%s = %v, want %q", k, line[k], v)
		}
	}
}

func TestLoggerWithoutATraceHasNoTraceID(t *testing.T) {
	var buf bytes.Buffer
	NewLogger(&buf, slog.LevelInfo, "svc", "v1").InfoContext(context.Background(), "hello")
	line := decodeLine(t, &buf)
	if _, ok := line["trace_id"]; ok {
		t.Errorf("trace_id = %v, want no trace_id without a span in the context", line["trace_id"])
	}
}

func TestLogLevel(t *testing.T) {
	tests := []struct {
		name    string
		value   string
		want    slog.Level
		wantErr bool
	}{
		{"default", "", slog.LevelInfo, false},
		{"debug", "debug", slog.LevelDebug, false},
		{"upper case", "WARN", slog.LevelWarn, false},
		{"unknown", "loud", slog.LevelInfo, true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			l := config.FromLookup(func(string) (string, bool) { return tt.value, tt.value != "" })
			if got := LogLevel(l); got != tt.want {
				t.Errorf("LogLevel() = %v, want %v", got, tt.want)
			}
			if err := l.Err(); (err != nil) != tt.wantErr {
				t.Errorf("Err() = %v, want an error: %v", err, tt.wantErr)
			}
		})
	}
}
