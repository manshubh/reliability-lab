package main

import (
	"testing"
	"testing/synctest"
	"time"

	"github.com/riverqueue/river/rivertype"

	"reliability-lab/app/internal/orderjobs"
)

// waitAfter is how long the policy has a job wait that has failed this often,
// and whose last attempt began 2 s ago, as one that timed out did. Only inside
// synctest, where the clock stands still meanwhile, is it exact.
func (p retryPolicy) waitAfter(failures int) time.Duration {
	began := time.Now().Add(-2 * time.Second)
	return time.Until(p.NextRetry(&rivertype.JobRow{Attempt: failures, AttemptedAt: &began}))
}

func TestWithoutJitterAFailedJobWaitsTwiceAsLongEachTime(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		for failures, want := range map[int]time.Duration{
			1: time.Second, 2: 2 * time.Second, 3: 4 * time.Second, 4: 8 * time.Second, 5: 16 * time.Second,
			6: 30 * time.Second, 7: 30 * time.Second, 64: 30 * time.Second, 100: 30 * time.Second, 32_767: 30 * time.Second,
		} {
			if got := (retryPolicy{jitter: false}).waitAfter(failures); got != want {
				t.Errorf("after %d failures, the wait is %s, want %s", failures, got, want)
			}
		}
	})
}

// Anything from nothing up to the wait without jitter, evenly spread. Never a
// time in the past, for which River would use its own policy.
func TestWithJitterAFailedJobWaitsForARandomPartOfThat(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		const draws = 10_000
		for _, failures := range []int{1, 2, 5, 6, 100} {
			most := (retryPolicy{jitter: false}).waitAfter(failures)
			shortest, longest, sum := time.Hour, time.Duration(0), time.Duration(0)
			for range draws {
				wait := (retryPolicy{jitter: true}).waitAfter(failures)
				shortest, longest, sum = min(shortest, wait), max(longest, wait), sum+wait
			}
			if shortest < 0 || shortest > most/100 || longest > most || longest < most*99/100 {
				t.Errorf("after %d failures, waits of %s to %s, want 0 to %s, and all of it used", failures, shortest, longest, most)
			}
			if mean := sum / draws; mean < most*48/100 || mean > most*52/100 {
				t.Errorf("after %d failures, a wait of %s on average, want half of %s", failures, mean, most)
			}
		}
	})
}

// The worst case for a job's attempts: payments-sim answers every charge at
// once, with an error, and no breaker stops the calls. Then only the waits
// make the attempts last, and they must last for an outage of 10 minutes. Here
// it is 15, for 10,000 orders.
func TestTheAttemptsLastLongerThanAnOutage(t *testing.T) {
	t.Parallel()
	attempts := orderjobs.ProcessOrder{}.InsertOpts().MaxAttempts
	synctest.Test(t, func(t *testing.T) {
		for range 10_000 {
			var lasted time.Duration
			for failures := 1; failures < attempts; failures++ {
				lasted += retryPolicy{jitter: true}.waitAfter(failures)
			}
			if lasted < 15*time.Minute {
				t.Fatalf("an order's %d attempts were gone after %s", attempts, lasted)
			}
		}
	})
}
