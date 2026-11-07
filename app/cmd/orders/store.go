package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"time"
	"uuid"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/riverqueue/river"

	"reliability-lab/app/internal/orderjobs"
)

var (
	errUnknownItem = errors.New("no such item")
	errKeyReused   = errors.New("idempotency key already used for a different request")
	errNoOrder     = errors.New("no such order")
)

// store keeps orders in Postgres.
type store struct {
	pool *pgxpool.Pool
	jobs *river.Client[pgx.Tx]
}

type order struct {
	ID          uuid.UUID
	ItemID      int32
	Quantity    int32
	AmountCents int64
	Status      string
	CreatedAt   time.Time
	CompletedAt *time.Time
	// ChargeID is the payment provider's charge, set by the worker when it
	// completes the order.
	ChargeID *string
}

const orderColumns = "id, item_id, quantity, amount_cents, status, created_at, completed_at, charge_id"

func scanOrder(row pgx.Row, extra ...any) (order, error) {
	var o order
	err := row.Scan(append([]any{&o.ID, &o.ItemID, &o.Quantity, &o.AmountCents, &o.Status, &o.CreatedAt, &o.CompletedAt, &o.ChargeID}, extra...)...)
	return o, err
}

// requestHash is what an order's key stands for: the request's values, not
// its bytes, so the same order sent with other spacing or field order is the
// same request. A field added to the request must be added here too.
func requestHash(itemID, quantity int32) []byte {
	sum := sha256.Sum256(fmt.Appendf(nil, "item_id=%d\nquantity=%d", itemID, quantity))
	return sum[:]
}

// place stores the order named by key, with its process_order job, in one
// transaction: either both are committed or neither is. It returns the
// order, and whether this call created it.
//
// When the key is already taken, the insert does nothing and the order
// stored under it is returned instead, if it was for the same request. Two
// requests with the same key at once can't both insert: the second one's
// insert waits for the first transaction to end, then finds its committed
// row (or, if it rolled back, inserts after all).
func (s *store) place(ctx context.Context, key string, itemID, quantity int32) (_ order, created bool, err error) {
	hash := requestHash(itemID, quantity)
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return order{}, false, err
	}
	// After a commit, this does nothing. After any error, River's included,
	// it undoes everything: River's transactional calls expect the caller
	// to roll back when one of them fails.
	defer func() { _ = tx.Rollback(ctx) }()

	var price int64
	err = tx.QueryRow(ctx, "SELECT price_cents FROM catalog_items WHERE id = $1", itemID).Scan(&price)
	if errors.Is(err, pgx.ErrNoRows) {
		return order{}, false, errUnknownItem
	}
	if err != nil {
		return order{}, false, fmt.Errorf("read the item's price: %w", err)
	}

	o, err := scanOrder(tx.QueryRow(ctx, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents)
		VALUES ($1, $2, $3, $4, $5)
		ON CONFLICT (idempotency_key) DO NOTHING
		RETURNING `+orderColumns, key, hash, itemID, quantity, price*int64(quantity)))
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return s.existing(ctx, tx, key, hash)
	case err != nil:
		return order{}, false, fmt.Errorf("insert the order: %w", err)
	}
	if _, err := s.jobs.InsertTx(ctx, tx, orderjobs.ProcessOrder{OrderID: o.ID}, nil); err != nil {
		return order{}, false, fmt.Errorf("queue the order's job: %w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return order{}, false, fmt.Errorf("commit the order: %w", err)
	}
	return o, true, nil
}

// existing returns the order already stored under key, or errKeyReused if
// it was placed for a different request.
func (s *store) existing(ctx context.Context, tx pgx.Tx, key string, hash []byte) (order, bool, error) {
	var stored []byte
	o, err := scanOrder(tx.QueryRow(ctx, "SELECT "+orderColumns+", request_hash FROM orders WHERE idempotency_key = $1", key), &stored)
	if err != nil {
		return order{}, false, fmt.Errorf("read the order already placed with this key: %w", err)
	}
	if !bytes.Equal(stored, hash) {
		return o, false, errKeyReused
	}
	return o, false, nil
}

// find returns the order with this ID, or errNoOrder.
func (s *store) find(ctx context.Context, id uuid.UUID) (order, error) {
	o, err := scanOrder(s.pool.QueryRow(ctx, "SELECT "+orderColumns+" FROM orders WHERE id = $1", id))
	if errors.Is(err, pgx.ErrNoRows) {
		return order{}, errNoOrder
	}
	return o, err
}
