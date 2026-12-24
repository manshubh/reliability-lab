package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"reliability-lab/app/internal/telemetry"
)

// orders hands the order journeys to the orders service and passes its
// answers on: the status, the body and, rewritten to api's own paths, the
// Location of a new order. api checks only what it needs to (that there is
// an Idempotency-Key, and that the body is small); orders validates the
// rest, so the rules live in one place.
//
// It has a timeout and nothing more: no retry, no cache, no circuit
// breaker. Sending the same request again, with the same key, is safe, so a
// client may retry.
type orders struct {
	base    string
	timeout time.Duration
	client  *http.Client
	log     *slog.Logger
}

func newOrders(s settings, m *telemetry.ClientMetrics, log *slog.Logger) *orders {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConnsPerHost = maxIdleConnsToOrders
	return &orders{
		base:    strings.TrimSuffix(s.ordersURL, "/"),
		timeout: s.ordersTimeout,
		// Traced outside the metrics, so the traceparent header that the
		// tracing adds is part of the call that is measured.
		client: &http.Client{
			Transport: telemetry.TraceCalls(m.RoundTripper("orders", transport)),
			// A redirect from orders is passed on to the client, not
			// followed here.
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		log: log,
	}
}

// maxIdleConnsToOrders is how many idle connections to orders the client
// keeps for reuse. Go keeps 2 per host by default: with more calls than that
// in flight at once, every connection beyond the second is closed when its
// call ends, and a later call opens a new one. Measured with 20 calls in
// flight to a server answering in 100 ms: with Go's default, 200 calls
// opened 115 to 125 connections; with 32, 20, one per caller. At 300
// requests a second in the lab, orders answered in a few milliseconds and
// one connection per api pod was enough either way: the pool matters when
// orders slows down, which is when opening connections costs the most.
const maxIdleConnsToOrders = 32

// An order request is a few dozen bytes; orders refuses anything over 64
// KiB, so api reads no more than that.
const maxBodyBytes = 64 << 10

// place handles POST /orders: 400 without an Idempotency-Key, otherwise
// whatever orders answers (see orders' POST /internal/orders), or 504 or 502
// when it doesn't (see forward).
func (o *orders) place(w http.ResponseWriter, r *http.Request) {
	key := r.Header.Get("Idempotency-Key")
	if key == "" {
		writeJSON(w, http.StatusBadRequest, errorResponse{"an Idempotency-Key header is required: a value of your own, " +
			"new for each order, sent again unchanged when you retry it"})
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errorResponse{"the body must be at most 64 KiB"})
		return
	}
	o.forward(w, r, http.MethodPost, "/internal/orders", body, key)
}

// get handles GET /orders/{id}: whatever orders answers.
func (o *orders) get(w http.ResponseWriter, r *http.Request) {
	o.forward(w, r, http.MethodGet, "/internal/orders/"+url.PathEscape(r.PathValue("id")), nil, "")
}

// forward sends the call to orders, within the timeout, and passes on its
// answer. When none comes, api answers itself:
//
//   - 504 when orders didn't answer within the timeout. It may still finish
//     the request: the same request again, with the same key, finds out.
//   - 502 when orders couldn't be reached at all. With no pod of it left, that
//     is the answer on an idle lab. Under load it is mostly the 504.
func (o *orders) forward(w http.ResponseWriter, r *http.Request, method, path string, body []byte, key string) {
	ctx, cancel := context.WithTimeout(r.Context(), o.timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, method, o.base+path, bytes.NewReader(body))
	if err != nil {
		o.log.ErrorContext(r.Context(), "couldn't build the call to orders", "error", err.Error())
		writeJSON(w, http.StatusInternalServerError, errorResponse{"the request couldn't be sent on"})
		return
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	resp, err := o.client.Do(req)
	if err != nil {
		o.unanswered(w, r, err)
		return
	}
	defer func() { _ = resp.Body.Close() }()

	if ct := resp.Header.Get("Content-Type"); ct != "" {
		w.Header().Set("Content-Type", ct)
	}
	// orders names a new order by its internal path; the client knows it by
	// api's.
	if loc := resp.Header.Get("Location"); loc != "" {
		w.Header().Set("Location", strings.Replace(loc, "/internal/orders/", "/orders/", 1))
	}
	w.WriteHeader(resp.StatusCode)
	if _, err := io.Copy(w, resp.Body); err != nil && r.Context().Err() == nil {
		o.log.WarnContext(r.Context(), "orders' answer was cut short", "error", err.Error())
	}
}

func (o *orders) unanswered(w http.ResponseWriter, r *http.Request, err error) {
	if r.Context().Err() != nil {
		// The client went away: nobody is waiting for an answer.
		return
	}
	o.log.ErrorContext(r.Context(), "orders didn't answer", "error", err.Error())
	if errors.Is(err, context.DeadlineExceeded) {
		writeJSON(w, http.StatusGatewayTimeout, errorResponse{"orders didn't answer in time; " +
			"sending the same request again, with the same Idempotency-Key, is safe"})
		return
	}
	writeJSON(w, http.StatusBadGateway, errorResponse{"orders couldn't be reached; try again"})
}
