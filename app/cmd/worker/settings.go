package main

import (
	"fmt"
	"net/url"
	"time"

	"reliability-lab/app/internal/config"
)

// settings are the worker's own settings; the pool's and the server's are
// read by their packages.
type settings struct {
	paymentsURL   string
	chargeTimeout time.Duration
	maxWorkers    int
	jobTimeout    time.Duration
	rescueAfter   time.Duration
	softStop      time.Duration
	retryJitter   bool
	breaker       bool
	// The breaker's times aren't variables, as nobody has a reason to change
	// them in a running lab. They are here so that a test can.
	breakerOpenFor       time.Duration
	putOffMin, putOffMax time.Duration
}

// loadSettings reads the worker's settings. A bad value is reported through
// the Loader, with every other bad setting.
//
//   - PAYMENTS_URL (http://payments-sim:8080): where payments-sim is.
//   - CHARGE_TIMEOUT (2s): how long one charge may take. payments-sim answers
//     in about 50 ms (its LATENCY) when healthy, so 2 s is forty times that;
//     after it, the attempt fails and River tries again later.
//   - MAX_WORKERS (10): how many jobs one worker pod runs at once. A job
//     holds a database connection only for its two short queries, not while
//     it waits for the charge, so the cap bounds the calls to payments-sim
//     rather than the pool.
//   - JOB_TIMEOUT (10s): how long one attempt may take in all, reading the
//     order, charging and completing it. River's default is a minute.
//     The database counts late orders 10 s after their deadline, so that no
//     completion is still under way: raise this, and raise the 40 s in
//     platform/data/orders-db-queries.yaml with it.
//   - RESCUE_STUCK_JOBS_AFTER (1m): when River gives up on an attempt that is
//     still marked running, because its worker died, and runs the job again.
//     River's default is an hour, which would leave an order pending that
//     long after a crash. It must be longer than JOB_TIMEOUT: an attempt that
//     is really still running would otherwise be run a second time at once.
//   - SOFT_STOP_TIMEOUT (10s): at shutdown, how long the jobs already running
//     may take to finish. River's default waits for them forever, which could
//     outlast the pod's 30 s grace period. After it, River cancels them and
//     puts them back in the queue, without counting the attempt.
//   - RETRY_JITTER (on): whether a failed job waits for a random time before
//     its next attempt, or, when off, always for the longest that it could have
//     been (see retryPolicy). off is for whoever wants to see what the jitter
//     is good for.
//   - BREAKER (on): whether the worker stops calling payments-sim while it
//     doesn't answer (see breaker). It opens for 10 s, five times the
//     CHARGE_TIMEOUT that finding out takes: long enough to make the calls
//     few, short enough that an outage's end is noticed soon. A job is put off
//     for 5 to 15 s. Less would mostly be in vain, as the breaker is still open
//     then; more would only make the last orders wait longer once payments-sim
//     is back. off is for experiments, to show what the breaker is good for.
func loadSettings(env *config.Loader) settings {
	s := settings{
		paymentsURL:   env.String("PAYMENTS_URL", "http://payments-sim:8080"),
		chargeTimeout: env.Duration("CHARGE_TIMEOUT", 2*time.Second),
		maxWorkers:    env.Int("MAX_WORKERS", 10),
		jobTimeout:    env.Duration("JOB_TIMEOUT", 10*time.Second),
		rescueAfter:   env.Duration("RESCUE_STUCK_JOBS_AFTER", time.Minute),
		softStop:      env.Duration("SOFT_STOP_TIMEOUT", 10*time.Second),
		retryJitter:   env.Bool("RETRY_JITTER", true),
		breaker:       env.Bool("BREAKER", true),

		breakerOpenFor: 10 * time.Second,
		putOffMin:      5 * time.Second,
		putOffMax:      15 * time.Second,
	}
	if u, err := url.Parse(s.paymentsURL); err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		env.Invalid("PAYMENTS_URL", fmt.Sprintf("%q isn't an http:// or https:// URL with a host", s.paymentsURL))
	}
	if s.maxWorkers < 1 {
		env.Invalid("MAX_WORKERS", "must be at least 1")
	}
	if s.jobTimeout <= 0 {
		env.Invalid("JOB_TIMEOUT", "must be positive")
	}
	if s.chargeTimeout <= 0 || s.chargeTimeout >= s.jobTimeout {
		env.Invalid("CHARGE_TIMEOUT", fmt.Sprintf("must be positive and shorter than JOB_TIMEOUT (%s), which the charge is part of", s.jobTimeout))
	}
	if s.rescueAfter <= s.jobTimeout {
		env.Invalid("RESCUE_STUCK_JOBS_AFTER", fmt.Sprintf("must be longer than JOB_TIMEOUT (%s), or a job still running could be run again at the same time", s.jobTimeout))
	}
	if s.softStop <= 0 {
		env.Invalid("SOFT_STOP_TIMEOUT", "must be positive")
	}
	return s
}

// stopTimeout bounds the whole stop of the job queue's client: the soft
// stop, then the time for the jobs it cancels to return and be put back in
// the queue, a few queries each.
func (s settings) stopTimeout() time.Duration {
	return s.softStop + 5*time.Second
}
