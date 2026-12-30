package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/rand/v2"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/riverqueue/river/rivertype"

	"reliability-lab/app/internal/config"
)

var errNoAnswer = errors.New("no answer")

// testBreaker is the breaker as the settings' defaults make it, its metrics,
// and what it logs. calls counts the charges that it let through.
type testBreaker struct {
	*breaker
	reg   *prometheus.Registry
	log   strings.Builder
	calls int
}

func newTestBreaker(t *testing.T) *testBreaker {
	t.Helper()
	b := &testBreaker{reg: prometheus.NewRegistry()}
	s := loadSettings(config.FromLookup(func(string) (string, bool) { return "", false }))
	b.breaker = newBreaker(s, b.reg, slog.New(slog.NewTextHandler(&b.log, nil)))
	return b
}

// try charges, with this answer from payments-sim.
func (b *testBreaker) try(answer error) error {
	_, err := b.charge(context.Background(), func() (string, error) {
		b.calls++
		return "ch-1", answer
	})
	return err
}

// openIt makes as many charges fail as it takes.
func (b *testBreaker) openIt(t *testing.T) {
	t.Helper()
	for range failuresToOpen {
		if err := b.try(errNoAnswer); !errors.Is(err, errNoAnswer) {
			t.Fatalf("a failed charge returned %v, want its own error", err)
		}
	}
	if !b.open() {
		t.Fatalf("the breaker is closed after %d failures in a row", failuresToOpen)
	}
}

// state is the one state that the metrics give as 1.
func (b *testBreaker) state(t *testing.T) string {
	t.Helper()
	families, err := b.reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	var in []string
	for _, m := range families[0].GetMetric() {
		if m.GetGauge().GetValue() == 1 {
			in = append(in, m.GetLabel()[1].GetValue())
		}
	}
	if families[0].GetName() != "circuit_breaker_state" || len(families[0].GetMetric()) != 3 || len(in) != 1 {
		t.Fatalf("metrics = %v, want three states, one of them 1", families)
	}
	return in[0]
}

// In a row, not in all: a charge that succeeds sets the count back.
func TestTheBreakerOpensAfterFailuresInARow(t *testing.T) {
	t.Parallel()
	b := newTestBreaker(t)
	for range 2 {
		if err := b.try(nil); err != nil {
			t.Fatalf("charge = %v, want payments-sim's answer", err)
		}
		for range failuresToOpen - 1 {
			_ = b.try(errNoAnswer)
		}
		if b.open() || b.state(t) != "closed" {
			t.Fatalf("open after %d failures in a row, want %d", failuresToOpen-1, failuresToOpen)
		}
	}
	_ = b.try(errNoAnswer)
	if !b.open() || b.state(t) != "open" {
		t.Fatalf("closed after %d failures in a row", failuresToOpen)
	}
	calls := b.calls
	if err := b.try(nil); !errors.Is(err, errRefused) || b.calls != calls {
		t.Errorf("charge = %v, and %d call(s); want it refused without one", err, b.calls-calls)
	}
}

// Which failure costs a job one of its attempts: only one while the breaker is
// closed, and still is afterwards.
func TestAJobIsSparedUnlessTheBreakerIsClosed(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		b := newTestBreaker(t)
		// Begins with the breaker closed, and fails 2 s later.
		slow := make(chan error)
		go func() {
			_, err := b.charge(context.Background(), func() (string, error) {
				time.Sleep(2 * time.Second)
				return "", errNoAnswer
			})
			slow <- err
		}()
		synctest.Wait()
		for i := range failuresToOpen {
			opens := i == failuresToOpen-1
			if err := b.try(errNoAnswer); b.spares(err) != opens {
				t.Errorf("failure %d of %d: spared = %v, want only the one that opens the breaker spared", i+1, failuresToOpen, !opens)
			}
		}
		refused := b.try(nil)
		if !errors.Is(refused, errRefused) || !b.spares(refused) {
			t.Errorf("a refused job (%v) isn't spared", refused)
		}
		if err := <-slow; !errors.Is(err, errNoAnswer) || !b.spares(err) {
			t.Errorf("a job isn't spared whose charge (%v) was under way when the breaker opened", err)
		}
		time.Sleep(11 * time.Second)
		if err := b.try(errNoAnswer); !errors.Is(err, errNoAnswer) || !b.spares(err) {
			t.Errorf("the job isn't spared whose charge (%v) found out that payments-sim isn't back", err)
		}
		time.Sleep(11 * time.Second)
		if err := b.try(nil); err != nil {
			t.Fatal(err)
		}
		if err := b.try(errNoAnswer); b.spares(err) {
			t.Error("a job is spared whose charge failed on its own")
		}
		if !b.spares(refused) {
			t.Error("a refused job isn't spared if the breaker closes before it asks")
		}
	})
}

// With few orders, the same ones find out again and again whether payments-sim
// is back. That mustn't use up their attempts. A day without payments, and two
// pods: each job may fail until both breakers are open, and never again.
func TestADayWithoutPaymentsUsesUpNoAttempts(t *testing.T) {
	t.Parallel()
	for _, orders := range []int{1, 20} {
		t.Run(fmt.Sprintf("%d orders", orders), func(t *testing.T) {
			t.Parallel()
			synctest.Test(t, func(t *testing.T) {
				pods := []*breaker{newTestBreaker(t).breaker, newTestBreaker(t).breaker}
				repaired := time.Now().Add(24 * time.Hour)
				var calls, failed, late atomic.Int64
				var all sync.WaitGroup
				for range orders {
					// What becomes of one order. Which pod gets a job is chance.
					all.Go(func() {
						for {
							b := pods[rand.IntN(len(pods))]
							_, err := b.charge(context.Background(), func() (string, error) {
								calls.Add(1)
								time.Sleep(50 * time.Millisecond)
								if time.Now().Before(repaired) {
									return "", errNoAnswer
								}
								return "ch-1", nil
							})
							if err == nil {
								if time.Since(repaired) > time.Minute {
									late.Add(1)
								}
								return
							}
							wait := time.Second
							var snooze *rivertype.JobSnoozeError
							if !b.spares(err) {
								failed.Add(1)
							} else if errors.As(b.putOff(), &snooze) {
								wait = snooze.Duration
							}
							time.Sleep(wait)
						}
					})
				}
				all.Wait()
				if most := int64(len(pods) * (failuresToOpen - 1)); failed.Load() > most {
					t.Errorf("%d attempts used up in a day without payments, want %d at most", failed.Load(), most)
				}
				if calls.Load() < 24*60*60/20 {
					t.Errorf("%d calls in a day, want one every 20 s at least, or nobody notices that payments-sim is back", calls.Load())
				}
				if late.Load() > 0 {
					t.Errorf("%d orders weren't charged within a minute of the repair", late.Load())
				}
			})
		})
	}
}

// After 10 s, one charge is let through, and nobody else until it is over. If
// it fails, the 10 s start again, and if it succeeds, everybody may call.
// synctest's clock moves only while everything sleeps, so the times are exact.
func TestOneChargeFindsOutWhetherPaymentsIsBack(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		b := newTestBreaker(t)
		b.openIt(t)
		for _, answer := range []error{errNoAnswer, nil} {
			time.Sleep(10 * time.Second)
			if !b.open() {
				t.Fatal("the breaker lets charges through before its 10 s are over")
			}
			time.Sleep(time.Nanosecond)
			if b.open() {
				t.Fatal("the breaker is still open after its 10 s")
			}

			var refused int
			first := make(chan error)
			go func() {
				_, err := b.charge(context.Background(), func() (string, error) {
					time.Sleep(2 * time.Second)
					return "ch-1", answer
				})
				first <- err
			}()
			synctest.Wait()
			before := b.calls
			for range 20 {
				if errors.Is(b.try(nil), errRefused) {
					refused++
				}
			}
			if refused != 20 || b.calls != before {
				t.Errorf("%d of 20 charges refused while one is finding out, want all", refused)
			}
			if err := <-first; !errors.Is(err, answer) {
				t.Errorf("the charge that was let through returned %v, want %v", err, answer)
			}
			if back := answer == nil; b.open() == back {
				t.Errorf("open = %v after the charge returned %v", b.open(), answer)
			}
		}
		if err := b.try(nil); err != nil {
			t.Errorf("charge = %v once payments-sim is back, want it let through", err)
		}
	})
}

// A stop of the worker cuts charges short. That says nothing about
// payments-sim: it doesn't open the breaker, and doesn't keep it open. The
// error is the one that the HTTP client returns: it has the cancellation's
// reason, not context.Canceled. If the answer had begun to arrive, it says
// nothing of a cancellation at all. Nor is such a job put off: River puts it
// back at once, if the error has context.Canceled in it. A charge that ran out
// of its own time does count.
func TestACancelledChargeDoesNotCount(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		b := newTestBreaker(t)
		stop := errors.New("stop initiated")
		ctx, cancel := context.WithCancelCause(context.Background())
		cancel(stop)
		cutShort := func() (string, error) { return "", fmt.Errorf("Post /charge: %w", context.Cause(ctx)) }
		halfAnswered := func() (string, error) { return "", errNoAnswer }
		for range failuresToOpen {
			if _, err := b.charge(ctx, cutShort); !errors.Is(err, stop) || !errors.Is(err, context.Canceled) {
				t.Fatalf("charge = %v, want the reason and context.Canceled", err)
			}
			if _, err := b.charge(ctx, halfAnswered); !errors.Is(err, errNoAnswer) || !errors.Is(err, context.Canceled) {
				t.Fatalf("charge = %v, want its error and context.Canceled", err)
			}
		}
		if b.open() {
			t.Fatal("cancelled charges opened the breaker")
		}

		b.openIt(t)
		time.Sleep(11 * time.Second)
		if _, err := b.charge(ctx, cutShort); !errors.Is(err, stop) || b.spares(err) {
			t.Fatalf("charge = %v, spared = %v; want the cancelled one let through, and left to River", err, b.spares(err))
		}
		if err := b.try(nil); err != nil {
			t.Errorf("charge = %v after a cancelled one found out nothing, want it let through", err)
		}

		for range failuresToOpen {
			_ = b.try(fmt.Errorf("Post /charge: %w", context.DeadlineExceeded))
		}
		if !b.open() {
			t.Errorf("%d charges that timed out didn't open the breaker", failuresToOpen)
		}
	})
}

// With nobody to ask it, the breaker itself stays open. The metric asks.
func TestTheStateIsReadAtEachScrape(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		b := newTestBreaker(t)
		b.openIt(t)
		if got := b.state(t); got != "open" {
			t.Errorf("state = %s, want open", got)
		}
		time.Sleep(11 * time.Second)
		if got := b.state(t); got != "half-open" {
			t.Errorf("state = %s after 11 s without a charge, want half-open", got)
		}
		if err := b.try(nil); err != nil {
			t.Fatal(err)
		}
		if got := b.state(t); got != "closed" {
			t.Errorf("state = %s, want closed", got)
		}
	})
}

// A scrape can come at any moment, also from two Prometheuses at once, and never
// shows two states, or none. With the race detector, this also says whether the
// breaker may be asked from everywhere. A callback that asked it would hang here.
func TestAScrapeShowsOneStateWhileItChanges(t *testing.T) {
	t.Parallel()
	b := &testBreaker{reg: prometheus.NewRegistry()}
	quick := settings{breaker: true, breakerOpenFor: time.Millisecond}
	b.breaker = newBreaker(quick, b.reg, slog.New(slog.NewTextHandler(io.Discard, &slog.HandlerOptions{Level: slog.LevelDebug})))
	var all sync.WaitGroup
	for range 8 {
		all.Go(func() {
			for range 500 {
				_, err := b.charge(context.Background(), func() (string, error) {
					if rand.IntN(4) > 0 {
						return "", errNoAnswer
					}
					return "ch-1", nil
				})
				_, _ = b.open(), b.spares(err)
				time.Sleep(rand.N(100 * time.Microsecond))
			}
		})
	}
	for range 2 {
		all.Go(func() {
			for range 500 {
				families, err := b.reg.Gather()
				if err != nil || len(families) != 1 {
					t.Errorf("Gather() = %v, %v; want one metric", families, err)
					return
				}
				in := 0.0
				for _, m := range families[0].GetMetric() {
					in += m.GetGauge().GetValue()
				}
				if in != 1 {
					t.Errorf("a scrape shows %v states at once, want 1", in)
				}
			}
		})
	}
	all.Wait()
}

// An outage of minutes is two lines, however often the breaker tries.
func TestTheBreakerLogsAnOutageOnce(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		b := newTestBreaker(t)
		b.openIt(t)
		for range 20 {
			time.Sleep(11 * time.Second)
			_ = b.try(errNoAnswer)
		}
		time.Sleep(11 * time.Second)
		if err := b.try(nil); err != nil {
			t.Fatal(err)
		}
		got := strings.Split(strings.TrimSpace(b.log.String()), "\n")
		if len(got) != 2 || !strings.Contains(got[0], "level=WARN") || !strings.Contains(got[1], "level=INFO") {
			t.Errorf("logged %q, want a warning when it opened and a line when it closed", got)
		}
	})
}

// Between 5 and 15 s, and not the same for all, so that jobs refused together
// come back one by one.
func TestAJobIsPutOffForARandomTime(t *testing.T) {
	t.Parallel()
	b := newTestBreaker(t)
	shortest, longest := time.Hour, time.Duration(0)
	for range 10_000 {
		var snooze *rivertype.JobSnoozeError
		if err := b.putOff(); !errors.As(err, &snooze) {
			t.Fatalf("putOff() = %v, want River's snooze", err)
		}
		shortest, longest = min(shortest, snooze.Duration), max(longest, snooze.Duration)
	}
	if shortest < 5*time.Second || shortest > 6*time.Second || longest < 14*time.Second || longest > 15*time.Second {
		t.Errorf("put off for %s to %s, want 5 to 15 s, and all of it used", shortest, longest)
	}
}

// BREAKER=off is no breaker at all: every charge is made, and there is no
// state to report.
func TestWithoutABreakerEveryChargeIsMade(t *testing.T) {
	t.Parallel()
	reg := prometheus.NewRegistry()
	b := &testBreaker{breaker: newBreaker(settings{breaker: false}, reg, slog.New(slog.DiscardHandler))}
	for range 4 * failuresToOpen {
		if err := b.try(errNoAnswer); !errors.Is(err, errNoAnswer) || b.spares(err) {
			t.Fatalf("charge = %v, spared = %v; want payments-sim's error, and the job failed", err, b.spares(err))
		}
	}
	if b.calls != 4*failuresToOpen || b.open() {
		t.Errorf("%d of %d charges made, open = %v; want all, and never open", b.calls, 4*failuresToOpen, b.open())
	}
	if families, err := reg.Gather(); err != nil || len(families) != 0 {
		t.Errorf("metrics = %v, %v; want none", families, err)
	}
}
