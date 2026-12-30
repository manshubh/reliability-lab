package main

import (
	"math/rand/v2"
	"time"

	"github.com/riverqueue/river/rivertype"
)

// retryPolicy is how long a job that failed waits for its next attempt: at
// most 1 s after its first failure, 2 s after the second, then 4, 8 and 16,
// and never more than maxRetryWait. The wait is random, anything from nothing
// to that, so that jobs that failed together don't all come back together.
// Without the jitter (RETRY_JITTER=off) it is always the longest.
//
// River's own policy waits attempt⁴ seconds: 1, 16, 81, 256, 625 and on. That
// is far too slow to clear a backlog. Once payments-sim is back, a job that
// had failed four times waits over four minutes for its next attempt.
// Measured with it, after a payments outage of 2 minutes and with orders
// arriving at 5 a second: 392 of the 600 orders completed within 90 s of
// payments-sim's return, and the other 208 only 4 minutes 45 s after it.
//
// But those long waits were also what made 25 attempts, River's default, last
// for three weeks. These are gone within minutes, so a job has more of them:
// see orderjobs.ProcessOrder's InsertOpts.
type retryPolicy struct {
	jitter bool
}

// maxRetryWait is the longest that a job waits after a failure, however many
// there were. So this is also the longest that an order waits once the reason
// is gone, and an order should be done in 30 s.
const maxRetryWait = 30 * time.Second

// NextRetry says when a job that has just failed is to be tried again. River
// counts the attempt that failed in job.Attempt already.
//
// It counts from now, not from job.AttemptedAt, when the attempt began: a
// charge that timed out took 2 s, so a short wait would be over before it
// began. River doesn't accept a time in the past, and waits by its own policy
// instead.
func (p retryPolicy) NextRetry(job *rivertype.JobRow) time.Time {
	wait := time.Second
	for range job.Attempt - 1 {
		// Capped at each step, as 2 to the 63rd overflows.
		wait = min(2*wait, maxRetryWait)
	}
	if p.jitter {
		wait = rand.N(wait)
	}
	return time.Now().Add(wait)
}
