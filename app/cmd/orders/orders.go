package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"time"
	"unicode/utf8"
	"uuid"

	"github.com/jackc/pgx/v5/pgconn"
)

// orders answers the HTTP requests; store does the database work.
type orders struct {
	store *store
	// timeout bounds each request's database work: every query and the
	// commit share it, so a slow or unreachable database fails the request
	// within this time instead of holding it, and a connection, for as long
	// as the database takes.
	timeout time.Duration
	log     *slog.Logger
}

// The longest Idempotency-Key accepted, as the orders table allows.
const maxKeyLength = 255

// An order request is a few dozen bytes; anything much bigger is a mistake.
const maxBodyBytes = 64 << 10

type placeRequest struct {
	// int32, as in the database: a larger number fails to decode, and is
	// refused as a bad request rather than sent on to Postgres.
	ItemID   *int32 `json:"item_id"`
	Quantity *int32 `json:"quantity"`
}

type orderResponse struct {
	ID          uuid.UUID  `json:"id"`
	ItemID      int32      `json:"item_id"`
	Quantity    int32      `json:"quantity"`
	AmountCents int64      `json:"amount_cents"`
	Status      string     `json:"status"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at,omitempty"`
	ChargeID    *string    `json:"charge_id,omitempty"`
}

type errorResponse struct {
	Error string `json:"error"`
}

const bodyHelp = `the body must be JSON like {"item_id": 42, "quantity": 2}, with nothing else`

// place handles POST /internal/orders. The client names each order with an
// Idempotency-Key header (the IETF httpapi draft's), so that it can send the
// request again after a timeout or a lost answer without placing a second
// order:
//
//   - 201 with the order: placed now, and its job queued.
//   - 200 with the same order: placed earlier with this key and this
//     request; nothing new is stored or queued.
//   - 422: placed earlier with this key but a different request, which the
//     draft says to refuse this way; or the item doesn't exist.
//   - 400: no key, a key over 255 characters, or a bad body.
//   - 503: the database didn't answer in time; sending the same request
//     again, with the same key, is safe.
func (o *orders) place(w http.ResponseWriter, r *http.Request) {
	key := r.Header.Get("Idempotency-Key")
	// Counted in characters, as the table's check counts them; a key that
	// isn't UTF-8 couldn't be stored as text at all.
	if key == "" || !utf8.ValidString(key) || utf8.RuneCountInString(key) > maxKeyLength {
		writeJSON(w, http.StatusBadRequest, errorResponse{"an Idempotency-Key header of 1 to 255 characters is required"})
		return
	}
	req, ok := decodePlace(w, r)
	if !ok {
		writeJSON(w, http.StatusBadRequest, errorResponse{bodyHelp})
		return
	}
	if *req.Quantity < 1 || *req.Quantity > 100 {
		writeJSON(w, http.StatusBadRequest, errorResponse{"quantity must be from 1 to 100"})
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), o.timeout)
	defer cancel()
	order, created, err := o.store.place(ctx, key, *req.ItemID, *req.Quantity)
	switch {
	case errors.Is(err, errUnknownItem):
		writeJSON(w, http.StatusUnprocessableEntity, errorResponse{"there is no item with that item_id"})
	case errors.Is(err, errKeyReused):
		o.log.DebugContext(ctx, "idempotency key reused for a different request", "order_id", order.ID.String())
		writeJSON(w, http.StatusUnprocessableEntity, errorResponse{"this Idempotency-Key was already used for a different order"})
	case err != nil:
		o.fail(w, r, "couldn't place the order", err)
	case created:
		// At debug, every order is logged with its trace ID, to follow one
		// order across services (LOG_LEVEL=debug). At info, a line per order
		// would flood the logs under load; the request metrics count them.
		o.log.DebugContext(ctx, "order placed", "order_id", order.ID.String())
		w.Header().Set("Location", "/internal/orders/"+order.ID.String())
		writeJSON(w, http.StatusCreated, response(order))
	default:
		o.log.DebugContext(ctx, "order placed earlier with this key", "order_id", order.ID.String())
		writeJSON(w, http.StatusOK, response(order))
	}
}

// decodePlace reads the body: one JSON object with both fields, nothing
// unknown and nothing after it. A misspelt field is an error, not a zero.
func decodePlace(w http.ResponseWriter, r *http.Request) (placeRequest, bool) {
	var req placeRequest
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.ItemID == nil || req.Quantity == nil {
		return req, false
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		return req, false
	}
	return req, true
}

// get handles GET /internal/orders/{id}: 200 with the order, 404 if there is
// none, 400 if the ID isn't a UUID.
func (o *orders) get(w http.ResponseWriter, r *http.Request) {
	id, err := uuid.Parse(r.PathValue("id"))
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errorResponse{"the order ID must be a UUID"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), o.timeout)
	defer cancel()
	order, err := o.store.find(ctx, id)
	switch {
	case errors.Is(err, errNoOrder):
		writeJSON(w, http.StatusNotFound, errorResponse{"there is no order with that ID"})
	case err != nil:
		o.fail(w, r, "couldn't read the order", err)
	default:
		writeJSON(w, http.StatusOK, response(order))
	}
}

// fail answers a request the database couldn't serve: 503 when it ran out of
// time, which is worth retrying, and 500 otherwise.
func (o *orders) fail(w http.ResponseWriter, r *http.Request, msg string, err error) {
	if r.Context().Err() != nil {
		// The client went away: nobody is waiting for an answer.
		return
	}
	o.log.ErrorContext(r.Context(), msg, "error", err.Error())
	if errors.Is(err, context.DeadlineExceeded) || pgconn.Timeout(err) {
		writeJSON(w, http.StatusServiceUnavailable, errorResponse{"the database didn't answer in time; try again"})
		return
	}
	writeJSON(w, http.StatusInternalServerError, errorResponse{"the order couldn't be stored or read"})
}

func response(o order) orderResponse {
	return orderResponse{
		ID: o.ID, ItemID: o.ItemID, Quantity: o.Quantity, AmountCents: o.AmountCents,
		Status: o.Status, CreatedAt: o.CreatedAt.UTC(), CompletedAt: o.CompletedAt, ChargeID: o.ChargeID,
	}
}

func writeJSON(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body)
}
