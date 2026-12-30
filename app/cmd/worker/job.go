package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"uuid"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/riverqueue/river"
	"github.com/riverqueue/river/riverdriver/riverpgxv5"
	"go.opentelemetry.io/otel"

	"reliability-lab/app/internal/orderjobs"
)

var tracer = otel.Tracer("reliability-lab/app/cmd/worker")

// processOrder works process_order jobs: it charges the order, then marks it
// completed. Nothing is held in the database while payments-sim answers: no
// transaction, and no connection. A transaction held across the charge would
// keep a connection busy for as long as payments-sim takes to answer, so a
// slow payments-sim would drain the pool, and jobs would wait for
// connections instead of for the charge. It would also hold its row locks,
// and the oldest snapshot that vacuum must keep, for as long, in the
// database that every journey shares: a payments outage would become the
// database's problem.
//
// So an attempt has three steps, and doesn't begin while the breaker is open:
// the job is put off, at the cost of no query and no attempt.
//
//  1. Read the order, with no transaction. Already completed? Then a run
//     before this one completed it, and only the job is left to complete.
//  2. Charge it, with nothing held, the order's ID as the Idempotency-Key. The
//     breaker may still refuse: it can have opened since, or be waiting for
//     another charge to tell whether payments-sim is back.
//  3. In one short transaction, mark the order completed with the charge's
//     ID, if it is still pending, and complete the job. Both commit or
//     neither does, so an order is never completed while its job is left to
//     run again, nor the reverse.
//
// Every failure returns an error, and River tries the job again later. While the
// breaker isn't closed, a failed charge puts the job off, too.
type processOrder struct {
	river.WorkerDefaults[orderjobs.ProcessOrder]
	pool     *pgxpool.Pool
	payments *payments
	breaker  *breaker
	metrics  *metrics
	failures *chargeFailures
	log      *slog.Logger
}

var errNoOrder = errors.New("no such order")

func (w *processOrder) Work(ctx context.Context, job *river.Job[orderjobs.ProcessOrder]) error {
	// A span per attempt, so the charge's traceparent and the log lines of
	// one attempt share a trace ID with payments-sim's.
	ctx, span := tracer.Start(ctx, "process_order")
	defer span.End()
	w.metrics.inProgress.Inc()
	defer w.metrics.inProgress.Dec()
	id := job.Args.OrderID

	if w.breaker.open() {
		return w.breaker.putOff()
	}
	status, amountCents, err := w.read(ctx, id)
	if err != nil {
		return fmt.Errorf("read order %s: %w", id, err)
	}
	if status == "completed" {
		// Returning nil completes the job.
		w.log.DebugContext(ctx, "order already completed; completing its job", "order_id", id.String(), "attempt", job.Attempt)
		return nil
	}

	chargeID, err := w.breaker.charge(ctx, func() (string, error) {
		return w.payments.charge(ctx, id, amountCents)
	})
	if err != nil {
		if !errors.Is(err, errRefused) {
			w.failures.record(ctx, id, job.Attempt, err)
		}
		if w.breaker.spares(err) {
			return w.breaker.putOff()
		}
		return fmt.Errorf("charge order %s: %w", id, err)
	}

	seconds, completed, err := w.complete(ctx, job, chargeID)
	if err != nil {
		return fmt.Errorf("complete order %s, charged as %s: %w", id, chargeID, err)
	}
	// Observed only when this attempt completed the order: a second run of
	// the job finds it completed and changes nothing, so every order counts
	// once. The time is the database's, completed_at - created_at, both from
	// the same clock, so no skew between machines can distort it.
	if completed {
		w.metrics.completion.Observe(seconds)
	}
	w.log.DebugContext(ctx, "order completed", "order_id", id.String(), "charge_id", chargeID,
		"attempt", job.Attempt, "changed", completed)
	return nil
}

// read returns the order's status and amount.
func (w *processOrder) read(ctx context.Context, id uuid.UUID) (status string, amountCents int64, err error) {
	err = w.pool.QueryRow(ctx, "SELECT status, amount_cents FROM orders WHERE id = $1", id).Scan(&status, &amountCents)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", 0, errNoOrder
	}
	return status, amountCents, err
}

// complete marks the order completed, with its charge, and the job
// completed, in one transaction. It returns how long the order took, from
// placed to completed, and whether this call completed it. An order already
// completed, by another run of the same job, is left as it was, and only the
// job is completed: both runs charged with the same key, so both got the
// same charge.
func (w *processOrder) complete(ctx context.Context, job *river.Job[orderjobs.ProcessOrder], chargeID string) (seconds float64, completed bool, err error) {
	tx, err := w.pool.Begin(ctx)
	if err != nil {
		return 0, false, err
	}
	// After a commit, this does nothing. After an error, it undoes the
	// update, and River's completion with it.
	defer func() { _ = tx.Rollback(ctx) }()

	err = tx.QueryRow(ctx, `UPDATE orders
		SET status = 'completed', completed_at = now(), charge_id = $2, updated_at = now()
		WHERE id = $1 AND status = 'pending'
		RETURNING extract(epoch FROM completed_at - created_at)`, job.Args.OrderID, chargeID).Scan(&seconds)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
	case err != nil:
		return 0, false, fmt.Errorf("mark the order completed: %w", err)
	default:
		completed = true
	}
	if _, err := river.JobCompleteTx[*riverpgxv5.Driver](ctx, tx, job); err != nil {
		return 0, false, fmt.Errorf("complete the job: %w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return 0, false, fmt.Errorf("commit: %w", err)
	}
	return seconds, completed, nil
}
