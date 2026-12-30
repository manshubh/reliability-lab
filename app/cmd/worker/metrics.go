package main

import (
	"github.com/prometheus/client_golang/prometheus"
	"github.com/riverqueue/river"
	"github.com/riverqueue/river/rivertype"
)

// completionBuckets are the edges of order_completion_seconds, from an order
// placed to its order completed. 30 s is the threshold of the SLO
// process-order-freshness, so it must be an edge: a ratio of orders completed
// within 30 s is then exact, not interpolated. A healthy order takes well under
// a second; the long tail, up to 10 minutes, is for orders whose jobs waited
// out River's backoff after a payments outage.
var completionBuckets = []float64{0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600}

// metrics are the worker's own metrics. How many orders are waiting, and
// for how long, isn't among them: the database's exporter measures that
// from the orders table, so the measurement goes on when no worker runs.
type metrics struct {
	completion prometheus.Histogram
	inProgress prometheus.Gauge
	attempts   *prometheus.CounterVec
}

// The outcomes of an attempt, as River reports them.
var outcomes = []string{"completed", "retried", "discarded", "cancelled", "snoozed", "interrupted"}

// attemptEvents are the River events that end an attempt, one per outcome
// (a failure is retried or discarded).
var attemptEvents = []river.EventKind{
	river.EventKindJobCompleted, river.EventKindJobFailed, river.EventKindJobCancelled,
	river.EventKindJobSnoozed, river.EventKindJobInterrupted,
}

func newMetrics(reg prometheus.Registerer) *metrics {
	m := &metrics{
		completion: prometheus.NewHistogram(prometheus.HistogramOpts{
			Name: "order_completion_seconds",
			Help: "Time from an order being placed to its completion, as the database's clocks measure it; " +
				"each order is observed once, by the attempt that completed it.",
			Buckets: completionBuckets,
		}),
		inProgress: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "jobs_in_progress",
			Help: "Jobs this pod is working on now (MAX_WORKERS at most).",
		}),
		attempts: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "job_attempts_total",
			Help: "Attempts at a job that ended, by outcome: completed, retried (failed, to be tried again), " +
				"discarded (failed for the last time), cancelled, snoozed (put off, as payments-sim doesn't " +
				"answer; no attempt used), or interrupted by a shutdown (no attempt used).",
		}, []string{"outcome"}),
	}
	// Every outcome is there from the start, at 0, so a rate of discarded
	// jobs reads 0 rather than nothing before the first one.
	for _, o := range outcomes {
		m.attempts.WithLabelValues(o)
	}
	reg.MustRegister(m.completion, m.inProgress, m.attempts)
	return m
}

// countAttempts counts each attempt by its outcome, from the client's events,
// until the client closes the channel as it stops. River reports an attempt
// only once it has recorded it in the database, so the counts never run ahead
// of the queue's state.
func (m *metrics) countAttempts(events <-chan *river.Event) {
	for e := range events {
		if o := outcome(e); o != "" {
			m.attempts.WithLabelValues(o).Inc()
		}
	}
}

func outcome(e *river.Event) string {
	switch e.Kind {
	case river.EventKindJobCompleted:
		return "completed"
	case river.EventKindJobFailed:
		// One event for both: the job's new state tells them apart.
		if e.Job != nil && e.Job.State == rivertype.JobStateDiscarded {
			return "discarded"
		}
		return "retried"
	case river.EventKindJobCancelled:
		return "cancelled"
	case river.EventKindJobSnoozed:
		return "snoozed"
	case river.EventKindJobInterrupted:
		return "interrupted"
	}
	return ""
}
