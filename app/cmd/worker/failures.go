package main

import (
	"context"
	"log/slog"
	"sync"
	"time"
	"uuid"
)

// warnEvery is how often one worker warns about failed charges, at most.
const warnEvery = 10 * time.Second

// chargeFailures logs failed charges: the first at once, as a warning, then
// one warning every warnEvery for as long as they go on, each with how many
// weren't warned about since the one before. The others are logged at debug.
//
// The breaker leaves few charges to fail while payments-sim doesn't answer at
// all: one every ten seconds or so. But if only some of them fail, it may stay
// closed, and it can be switched off. Then a warning for each would be some 40
// lines a second in the first two minutes of an outage, with orders arriving at
// 5 a second, all saying the same. None at all would leave whoever is on call
// with a growing backlog and a silent worker. The exact count is a metric,
// http_client_requests_total by code; the warning says what the error is.
type chargeFailures struct {
	log *slog.Logger

	mu       sync.Mutex
	last     time.Time
	unwarned int
}

func (f *chargeFailures) record(ctx context.Context, orderID uuid.UUID, attempt int, err error) {
	args := []any{"order_id", orderID.String(), "attempt", attempt, "error", err.Error()}
	if ctx.Err() == context.Canceled {
		// The worker is stopping and cut the charge short. River puts the job
		// back, and nothing is wrong with payments-sim.
		f.log.DebugContext(ctx, "charge interrupted", args...)
		return
	}
	unwarned, warn := f.due()
	if !warn {
		f.log.DebugContext(ctx, "charge failed", args...)
		return
	}
	f.log.WarnContext(ctx, "charge failed; the job will be tried again", append(args, "failures_not_logged", unwarned)...)
}

// due reports whether this failure is to be a warning, and if so, how many
// before it weren't.
func (f *chargeFailures) due() (unwarned int, warn bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.last.IsZero() && time.Since(f.last) < warnEvery {
		f.unwarned++
		return 0, false
	}
	unwarned, f.unwarned, f.last = f.unwarned, 0, time.Now()
	return unwarned, true
}
