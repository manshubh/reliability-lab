package schema

import (
	"context"
	"testing"

	"github.com/jackc/pgx/v5"
)

// The query orders counts the orders whose fate is settled, and those of
// them that were late. now() can't be set from outside, so these tests place
// their orders in the past.

// placeOrder stores a pending order, placed this long ago ("35 seconds").
func placeOrder(t *testing.T, owner *pgx.Conn, ago string) {
	t.Helper()
	exec(t, owner, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents, created_at)
		VALUES (gen_random_uuid()::text, sha256('x'), 1, 1, 100, now() - $1::text::interval)`, ago)
}

// completeOrders completes every pending order, this long after it was
// placed.
func completeOrders(t *testing.T, owner *pgx.Conn, after string) {
	t.Helper()
	exec(t, owner, `UPDATE orders SET status = 'completed', charge_id = 'ch-1', completed_at = created_at + $1::text::interval
		WHERE status = 'pending'`, after)
}

func exec(t *testing.T, conn *pgx.Conn, sql string, args ...any) {
	t.Helper()
	if _, err := conn.Exec(context.Background(), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func ordersQuery(t *testing.T) *exporterQuery {
	t.Helper()
	q := loadQueries(t)["orders"]
	if q == nil {
		t.Fatalf("%s has no query orders", queriesFile)
	}
	return q
}

// checkCounts runs the query as the exporter does and compares both counts.
// It wants one row whatever the table holds: with no row, there would be no
// metric, and "no late orders" would look like "no data".
func checkCounts(t *testing.T, exporter *pgx.Conn, q *exporterQuery, when string, due, late float64) {
	t.Helper()
	rows, _ := asExporter(t, exporter, q)
	checkColumns(t, "orders", q, rows)
	if len(rows) != 1 {
		t.Fatalf("%s: %d rows, want 1", when, len(rows))
	}
	if d, l := number(t, rows[0]["due_total"]), number(t, rows[0]["late_total"]); d != due || l != late {
		t.Errorf("%s: due %v, late %v; want %v and %v", when, d, l, due, late)
	}
}

// The metric's type tells whoever queries it that it only ever grows.
func TestDueAndLateOrdersAreCounters(t *testing.T) {
	t.Parallel()
	for column, usage := range ordersQuery(t).metricsByColumns {
		if usage != "COUNTER" {
			t.Errorf("%s is declared as %s, want COUNTER", column, usage)
		}
	}
}

func TestAnOrderIsDueAfter40SecondsAndLateAfter30(t *testing.T) {
	t.Parallel()
	owner, exporter := migratedDatabase(t)
	q := ordersQuery(t)
	checkCounts(t, exporter, q, "no order at all", 0, 0)

	for _, tt := range []struct {
		name      string
		placed    string
		completed string // how long after it was placed; empty when pending
		due, late float64
	}{
		{"just placed", "0 seconds", "", 0, 0},
		// 5 s short of the 40, so that a slow machine can't make it due.
		{"pending after 35 s", "35 seconds", "", 0, 0},
		{"pending after 40 s", "40 seconds", "", 1, 1},
		{"completed at once, not due yet", "35 seconds", "0.1 seconds", 0, 0},
		{"completed late, not due yet", "35 seconds", "31 seconds", 0, 0},
		{"completed at once", "40 seconds", "0.1 seconds", 1, 0},
		{"completed after exactly 30 s", "40 seconds", "30 seconds", 1, 0},
		{"completed just after 30 s", "40 seconds", "30.001 seconds", 1, 1},
		{"completed a day late", "2 days", "1 day", 1, 1},
	} {
		exec(t, owner, "DELETE FROM orders")
		placeOrder(t, owner, tt.placed)
		if tt.completed != "" {
			completeOrders(t, owner, tt.completed)
		}
		checkCounts(t, exporter, q, tt.name, tt.due, tt.late)
	}
}

func TestALateOrderStaysLateOnceItIsCompleted(t *testing.T) {
	t.Parallel()
	owner, exporter := migratedDatabase(t)
	q := ordersQuery(t)
	placeOrder(t, owner, "50 seconds")
	checkCounts(t, exporter, q, "still pending", 1, 1)
	completeOrders(t, owner, "50 seconds")
	checkCounts(t, exporter, q, "completed after 50 s", 1, 1)
}

// The worker stamps completed_at when its transaction begins, so an order can
// look pending after 30 s and then turn out to have been completed in time.
// It must not have been counted as late meanwhile: the count would fall when
// the completion shows, and Prometheus would take that for a restart and add
// the whole count again.
func TestTheLateCountDoesNotFallWhenACompletionShowsAfterTheDeadline(t *testing.T) {
	t.Parallel()
	owner, exporter := migratedDatabase(t)
	q := ordersQuery(t)
	placeOrder(t, owner, "2 minutes")
	completeOrders(t, owner, "1 minute")
	checkCounts(t, exporter, q, "an earlier order, late", 1, 1)

	placeOrder(t, owner, "35 seconds")
	checkCounts(t, exporter, q, "after 35 s, its completion not committed yet", 1, 1)
	completeOrders(t, owner, "29.99 seconds")
	checkCounts(t, exporter, q, "the completion shows, at 29.99 s", 1, 1)
	// 5 s pass: every timestamp moves 5 s into the past.
	exec(t, owner, "UPDATE orders SET created_at = created_at - interval '5 seconds', completed_at = completed_at - interval '5 seconds'")
	checkCounts(t, exporter, q, "after 40 s", 2, 1)
}
