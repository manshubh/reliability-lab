package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/riverqueue/river"
	"github.com/sony/gobreaker/v2"
)

// breaker stops the worker from calling a payments-sim that doesn't answer.
//
// Without it, an outage makes the worker call more often, not less: every
// failed job is tried again, on top of the new ones. That helps nobody, and
// each call that hangs keeps one of the pod's MAX_WORKERS busy for
// CHARGE_TIMEOUT.
//
// Closed, it lets every charge through. After failuresToOpen failures in a
// row it opens, and refuses every charge for a while. Then it is half-open:
// it lets one charge through, to find out whether payments-sim is back. If
// that one succeeds, the breaker closes, and if not, it opens again. Every
// pod has a breaker of its own, so each has to find out for itself. If only one
// pod can't reach payments-sim, it still takes its share of the jobs, and puts
// them off until another pod gets them.
//
// Until the breaker is closed again, a job is put off rather than failed:
// River runs it again after a random time, and counts no attempt. So an outage
// can't use up a job's attempts, however long it lasts. That holds only
// because a job is spared, too, whose charge was made and failed (see spares):
// when few orders wait, it is always the same one that finds out.
//
// A nil breaker, which is what BREAKER=off makes, lets every charge through.
type breaker struct {
	calls                *gobreaker.CircuitBreaker[string]
	putOffMin, putOffMax time.Duration
}

// failuresToOpen is how many charges in a row have to fail. It must be hard to
// reach by chance, or the breaker does harm when only some charges fail: it
// opens again and again, and holds up orders that would have been charged. With
// 9 charges in 20 failing at random, 10 in a row come once in 5,000, but 5 in a
// row once in a hundred. With 12 in 20, even 10 come once in 400.
//
// A higher number costs little when payments-sim is gone. A pod makes up to
// MAX_WORKERS charges at once, so they also fail nearly at once.
const failuresToOpen = 10

// errRefused is what a charge gets instead of an answer while the breaker is
// open.
var errRefused = errors.New("payments-sim isn't called now: it didn't answer")

// newBreaker returns the breaker, with its state among reg's metrics, or nil
// if it is switched off.
func newBreaker(s settings, reg prometheus.Registerer, log *slog.Logger) *breaker {
	if !s.breaker {
		return nil
	}
	b := &breaker{
		putOffMin: s.putOffMin,
		putOffMax: s.putOffMax,
		calls: gobreaker.NewCircuitBreaker[string](gobreaker.Settings{
			Name:    "payments-sim",
			Timeout: s.breakerOpenFor,
			// Half-open, a single charge finds out.
			MaxRequests: 1,
			// Every error counts, a 4xx too: nothing payments-sim refuses for
			// good is told apart yet (see payments.charge).
			ReadyToTrip: func(c gobreaker.Counts) bool { return c.ConsecutiveFailures >= failuresToOpen },
			IsExcluded:  func(err error) bool { return errors.Is(err, context.Canceled) },
			// Called with the breaker's lock held, so nothing in here may ask
			// the breaker anything: it would wait for itself, for good.
			OnStateChange: func(_ string, from, to gobreaker.State) {
				switch {
				case from == gobreaker.StateClosed:
					log.Warn("payments-sim fails every charge: not calling it for a while, and putting jobs off",
						"failures_in_a_row", failuresToOpen, "next_try_after", s.breakerOpenFor.String())
				case to == gobreaker.StateClosed:
					log.Info("payments-sim is back: calling it as usual")
				default:
					// Open to half-open and back, every few seconds for as
					// long as the outage lasts.
					log.Debug("the circuit breaker changed", "from", from.String(), "to", to.String())
				}
			},
		}),
	}
	reg.MustRegister(b)
	return b
}

// open reports whether a charge would be refused now, so that a job can find
// out before it reads its order. charge still has the last word: half-open,
// only it can tell who is the one to try.
func (b *breaker) open() bool {
	return b != nil && b.calls.State() == gobreaker.StateOpen
}

// charge runs call, which charges an order, and returns its answer, or
// errRefused without having run it.
func (b *breaker) charge(ctx context.Context, call func() (string, error)) (string, error) {
	if b == nil {
		return call()
	}
	chargeID, err := b.calls.Execute(func() (string, error) {
		chargeID, err := call()
		if err != nil && ctx.Err() == context.Canceled {
			// The worker is stopping and cut the charge short, which says
			// nothing about payments-sim, so it must not count. The HTTP
			// client returns the reason that River gave for the
			// cancellation, not context.Canceled, so add it for IsExcluded.
			err = fmt.Errorf("%w: %w", context.Canceled, err)
		}
		return chargeID, err
	})
	// The first is the answer while open, the second while half-open, when
	// another charge is already finding out.
	if errors.Is(err, gobreaker.ErrOpenState) || errors.Is(err, gobreaker.ErrTooManyRequests) {
		return "", errRefused
	}
	return chargeID, err
}

// spares reports whether a job whose charge returned err is put off rather than
// failed. It is if the breaker isn't closed: then the charge was refused, or it
// failed for a reason that isn't the job's. It may have opened the breaker,
// have been the one to find out, or have begun before the others failed.
//
// Between the charge's end and this look, the breaker can change. If it opens,
// a failure is forgiven that needn't be, which does no harm. It can't close
// that fast: first it is open for seconds.
//
// A charge that the worker's stop cut short is no such case. River puts that
// job back itself, for another worker to run at once.
func (b *breaker) spares(err error) bool {
	if b == nil || errors.Is(err, context.Canceled) {
		return false
	}
	return errors.Is(err, errRefused) || b.calls.State() != gobreaker.StateClosed
}

// putOff is what a job returns that is spared. The time is random, so that jobs
// put off together don't come back together.
func (b *breaker) putOff() error {
	return river.JobSnooze(b.putOffMin + rand.N(b.putOffMax-b.putOffMin))
}

var breakerStateDesc = prometheus.NewDesc("circuit_breaker_state",
	"1 for the state that the circuit breaker for calls to this peer is in, 0 for the others: "+
		"closed (every call goes through), open (none does), half-open (one does, to see whether the peer is back).",
	[]string{"peer", "state"}, nil)

func (b *breaker) Describe(ch chan<- *prometheus.Desc) { ch <- breakerStateDesc }

// Collect asks for the state at each scrape. A gauge set in OnStateChange
// would be wrong: the breaker goes from open to half-open only when somebody
// asks it, so with no job to do, the gauge would say open for good.
func (b *breaker) Collect(ch chan<- prometheus.Metric) {
	now := b.calls.State()
	for _, state := range []gobreaker.State{gobreaker.StateClosed, gobreaker.StateHalfOpen, gobreaker.StateOpen} {
		is := 0.0
		if state == now {
			is = 1
		}
		ch <- prometheus.MustNewConstMetric(breakerStateDesc, prometheus.GaugeValue, is, b.calls.Name(), state.String())
	}
}
