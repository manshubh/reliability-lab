package main

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"testing/synctest"
	"time"
	"uuid"
)

// An outage fails many charges a second: the first is a warning at once, the
// next one comes warnEvery later and says how many it stands for, and every
// other is there at debug. synctest's clock moves only while everything
// sleeps, so the times are exact.
func TestFailedChargesWarnAtABoundedRate(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		var out strings.Builder
		f := &chargeFailures{log: slog.New(slog.NewTextHandler(&out, &slog.HandlerOptions{Level: slog.LevelDebug}))}
		// 10 a second for 20 s, from 0 to 19.9 s.
		for range 200 {
			f.record(context.Background(), uuid.New(), 1, errors.New("payments-sim answered 503"))
			time.Sleep(100 * time.Millisecond)
		}
		var warnings []string
		for line := range strings.Lines(out.String()) {
			if strings.Contains(line, "level=WARN") {
				warnings = append(warnings, line)
			}
		}
		if len(warnings) != 2 {
			t.Fatalf("%d warnings in 20 s, want 2:\n%s", len(warnings), strings.Join(warnings, ""))
		}
		for i, want := range []string{"failures_not_logged=0", "failures_not_logged=99"} {
			if !strings.Contains(warnings[i], want) || !strings.Contains(warnings[i], "answered 503") {
				t.Errorf("warning %d = %q, want the error and %s", i+1, warnings[i], want)
			}
		}
		if n := strings.Count(out.String(), "level=DEBUG"); n != 198 {
			t.Errorf("%d failures at debug, want the other 198", n)
		}

		// After a quiet spell, the next failure is a warning at once.
		time.Sleep(time.Minute)
		out.Reset()
		f.record(context.Background(), uuid.New(), 1, errors.New("payments-sim answered 503"))
		if !strings.Contains(out.String(), "level=WARN") {
			t.Errorf("logged %q after a minute without failures, want a warning", out.String())
		}
	})
}

// A charge that the worker's own shutdown cuts short is no failure of
// payments-sim's.
func TestAnInterruptedChargeIsNoWarning(t *testing.T) {
	t.Parallel()
	var out strings.Builder
	f := &chargeFailures{log: slog.New(slog.NewTextHandler(&out, nil))}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	f.record(ctx, uuid.New(), 1, context.Canceled)
	if out.Len() != 0 {
		t.Errorf("logged %q at info and above, want nothing", out.String())
	}
}
