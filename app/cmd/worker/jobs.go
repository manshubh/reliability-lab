package main

import (
	"context"
	"errors"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/riverqueue/river"
	"github.com/riverqueue/river/riverdriver/riverpgxv5"

	"reliability-lab/app/internal/httpserver"
)

// riverLogger is the logger River logs with: ours, but at warn and above
// unless LOG_LEVEL is debug. River logs every failed attempt at info, with
// its error. Measured during a payments outage, without the breaker and with
// orders arriving at 5 a second: 1,964 such lines in 2 minutes, over three for
// every order, as each job failed and was retried. The failures are counted
// (job_attempts_total and the calls' status codes), River keeps the error of
// each attempt that it counted in the job's row, and the worker warns about
// failed charges itself, at a bounded rate and with their trace IDs (see
// chargeFailures).
func riverLogger(log *slog.Logger, level slog.Level) *slog.Logger {
	if level <= slog.LevelDebug {
		return log
	}
	return slog.New(atLeast{Handler: log.Handler(), min: slog.LevelWarn})
}

// atLeast drops records below min.
type atLeast struct {
	slog.Handler
	min slog.Level
}

func (h atLeast) Enabled(ctx context.Context, level slog.Level) bool {
	return level >= h.min && h.Handler.Enabled(ctx, level)
}

func (h atLeast) WithAttrs(attrs []slog.Attr) slog.Handler {
	return atLeast{Handler: h.Handler.WithAttrs(attrs), min: h.min}
}

func (h atLeast) WithGroup(name string) slog.Handler {
	return atLeast{Handler: h.Handler.WithGroup(name), min: h.min}
}

// jobConfig is how the worker's River client works jobs: worker's on the
// default queue, the queue orders puts them on.
//
// Attempts and retries stay River's: a job that fails is tried again up to
// 25 times in all, each after a longer wait, attempt⁴ seconds (1 s, 16 s, 81
// s, 256 s, 625 s, ...), then discarded, which leaves its order pending for
// good. That backoff is far too slow to drain a backlog quickly after an
// outage: once payments-sim is back, a job that had already failed four
// times waits over four minutes for its next try. Measured after a 2-minute
// payments outage, with orders arriving at 5 a second: 392 of the 600 orders
// completed within 90 s of payments-sim's return, and the other 208 only
// 4 minutes 45 s after it.
func jobConfig(s settings, log *slog.Logger, worker *processOrder) *river.Config {
	workers := river.NewWorkers()
	river.AddWorker(workers, worker)
	return &river.Config{
		Logger:               log,
		Queues:               map[string]river.QueueConfig{river.QueueDefault: {MaxWorkers: s.maxWorkers}},
		Workers:              workers,
		JobTimeout:           s.jobTimeout,
		RescueStuckJobsAfter: s.rescueAfter,
		SoftStopTimeout:      s.softStop,
	}
}

// jobs runs the River client that works the jobs: it starts it once the
// database answers, and stops it at shutdown.
type jobs struct {
	client      *river.Client[pgx.Tx]
	log         *slog.Logger
	stopTimeout time.Duration
	// retry is how long start waits between attempts.
	retry time.Duration

	// mu keeps a start and the stop apart, so the stop can't miss a client
	// that is starting at that moment.
	mu       sync.Mutex
	stopping bool
	started  atomic.Bool
}

func newJobs(pool *pgxpool.Pool, cfg *river.Config, m *metrics, log *slog.Logger, stopTimeout time.Duration) (*jobs, error) {
	client, err := river.NewClient(riverpgxv5.New(pool), cfg)
	if err != nil {
		return nil, err
	}
	// The client closes the subscription when it stops.
	events, _ := client.Subscribe(attemptEvents...)
	go m.countAttempts(events)
	return &jobs{client: client, log: log, stopTimeout: stopTimeout, retry: 2 * time.Second}, nil
}

// start starts the client, trying again every few seconds until it works.
// River checks the database when it starts and gives up at once if it can't
// reach it, but the worker must wait for its database, not ready, rather
// than crash-loop, as orders does.
func (j *jobs) start() {
	for warned := false; ; {
		j.mu.Lock()
		if j.stopping {
			j.mu.Unlock()
			return
		}
		// Not tied to the shutdown: the stop below ends the client, softly,
		// whereas a cancelled context would be a stop without a deadline.
		err := j.client.Start(context.Background())
		if err == nil {
			j.started.Store(true)
		}
		j.mu.Unlock()
		if err == nil {
			j.log.Info("working jobs")
			return
		}
		if !warned {
			j.log.Warn("the job queue's client couldn't start; trying again until it can", "error", err.Error(),
				"every", j.retry.String())
			warned = true
		}
		time.Sleep(j.retry)
	}
}

// check is a readiness check: the client works jobs.
func (j *jobs) check() httpserver.Check {
	return httpserver.Check{Name: "jobs", Check: func(context.Context) error {
		if !j.started.Load() {
			return errors.New("not working jobs yet: the job queue's client hasn't started")
		}
		return nil
	}}
}

// stop stops the client, for httpserver to run at shutdown, after readiness
// has failed. River stops fetching jobs, and those running get the soft stop
// timeout to finish; then River cancels them and puts them back in the
// queue, available at once to another worker, with no attempt used up.
func (j *jobs) stop() {
	j.mu.Lock()
	defer j.mu.Unlock()
	j.stopping = true
	if !j.started.Load() {
		return
	}
	j.log.Info("stopping the job queue's client: no new jobs; waiting for those running",
		"timeout", j.stopTimeout.String())
	ctx, cancel := context.WithTimeout(context.Background(), j.stopTimeout)
	defer cancel()
	start := time.Now()
	if err := j.client.Stop(ctx); err != nil {
		j.log.Error("the job queue's client didn't stop in time", "error", err.Error())
		return
	}
	j.log.Info("the job queue's client stopped", "seconds", time.Since(start).Seconds())
}
