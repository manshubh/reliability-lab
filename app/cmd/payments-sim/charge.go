package main

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"time"
	"unicode/utf8"
	"uuid"

	"github.com/prometheus/client_golang/prometheus"

	"reliability-lab/app/internal/config"
)

// charger answers POST /charge.
type charger struct {
	latency   time.Duration
	errorRate float64
	replays   *replays
	// replayed counts the charges answered from replays.
	replayed prometheus.Counter
	// random returns a number in [0, 1); tests replace it to choose which
	// charges fail.
	random func() float64
	log    *slog.Logger
}

// loadCharger reads LATENCY, ERROR_RATE, and how many Idempotency-Keys are
// remembered, and for how long:
//
//   - IDEMPOTENCY_KEYS (25000): the most remembered at once; the oldest is
//     forgotten first. A key with its answer takes about 290 bytes of heap.
//     Measured under 300 charges a second, each with a new key: with 25,000
//     keys remembered, the pod's memory peaked at 32 MiB of its 64 MiB
//     limit; with 50,000, at 51 MiB, too close for a pod that forgets every
//     key when it is killed for using too much. 25,000 keys last 8 minutes
//     at 50 orders a second, and the whole IDEMPOTENCY_TTL at 7 a second or
//     fewer.
//   - IDEMPOTENCY_TTL (1h): how long a key is remembered at most. The worker
//     charges again only when a job runs again: rescued from a dead worker
//     after a minute, or retried after its own errors, 30 s after each at
//     most. An hour covers all 100 attempts that an order gets: the waits
//     between them add up to 48 minutes at most. It doesn't cover an outage
//     of over an hour that begins between a charge and its answer, as the
//     worker puts the job off for as long as that lasts.
func loadCharger(env *config.Loader) *charger {
	c := &charger{
		latency:   env.Duration("LATENCY", 50*time.Millisecond),
		errorRate: env.Float("ERROR_RATE", 0),
		replayed: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "charge_replays_total",
			Help: "Charges answered with the answer already given for their Idempotency-Key, rather than charged again.",
		}),
		random: rand.Float64,
		log:    slog.New(slog.DiscardHandler),
	}
	keys := env.Int("IDEMPOTENCY_KEYS", 25_000)
	ttl := env.Duration("IDEMPOTENCY_TTL", time.Hour)
	if c.latency < 0 {
		env.Invalid("LATENCY", "must not be negative")
	}
	if c.errorRate < 0 || c.errorRate > 1 {
		env.Invalid("ERROR_RATE", fmt.Sprintf("%v is outside 0 to 1 (0.05 fails 5%% of charges)", c.errorRate))
	}
	if keys < 1 {
		env.Invalid("IDEMPOTENCY_KEYS", "must be at least 1")
	}
	if ttl <= 0 {
		env.Invalid("IDEMPOTENCY_TTL", "must be positive")
	}
	c.replays = newReplays(keys, ttl)
	return c
}

// metrics are the charger's own metrics, for the service's registry.
func (c *charger) metrics() []prometheus.Collector {
	return []prometheus.Collector{
		c.replayed,
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: "idempotency_keys",
			Help: "Idempotency-Keys remembered now, each with the answer to replay (IDEMPOTENCY_KEYS at most).",
		}, func() float64 { return float64(c.replays.stored()) }),
	}
}

type chargeRequest struct {
	OrderID     string `json:"order_id"`
	AmountCents int64  `json:"amount_cents"`
}

type chargeResponse struct {
	ChargeID    string `json:"charge_id"`
	OrderID     string `json:"order_id"`
	AmountCents int64  `json:"amount_cents"`
}

type errorResponse struct {
	Error string `json:"error"`
}

// A charge request is a few dozen bytes; anything much bigger is a mistake.
const maxBodyBytes = 64 << 10

// The longest Idempotency-Key accepted, as orders accepts.
const maxKeyLength = 255

// charge handles POST /charge. An Idempotency-Key header is optional. With
// one, the first successful charge under the key is remembered, and the same
// request again gets the same answer, 200 with the same charge_id, rather
// than a second charge:
//
//   - 200: charged, or the charge already made under this key.
//   - 422: the key was used for a different charge (another order or
//     amount), which the IETF Idempotency-Key draft says to refuse this way.
//   - 503: the injected failure (ERROR_RATE). Nothing is remembered, so the
//     same request later is charged anew.
//   - 400: a bad body, or a key that is empty of characters, too long or not
//     UTF-8.
//
// LATENCY and ERROR_RATE apply to every request, a replay too: an outage
// isn't selective. The charge itself happens at the end of the delay, all at
// once, so two requests with the same key at once can't conflict: the first
// to finish its delay is charged, and the second gets its answer. Stripe
// answers such a second request with 409 instead, because its charge is
// still in progress; here nothing ever is.
func (c *charger) charge(w http.ResponseWriter, r *http.Request) {
	key := r.Header.Get("Idempotency-Key")
	if key != "" && (!utf8.ValidString(key) || utf8.RuneCountInString(key) > maxKeyLength) {
		writeJSON(w, http.StatusBadRequest, errorResponse{"an Idempotency-Key header must be 1 to 255 characters of UTF-8"})
		return
	}
	var req chargeRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes)).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, errorResponse{`the body must be JSON like {"order_id": "o-1", "amount_cents": 1250}`})
		return
	}
	if req.OrderID == "" || req.AmountCents <= 0 {
		writeJSON(w, http.StatusBadRequest, errorResponse{"order_id is required, and amount_cents must be positive"})
		return
	}

	// The delay applies to failures too: a provider in trouble is usually
	// slow as well.
	timer := time.NewTimer(c.latency)
	defer timer.Stop()
	select {
	case <-timer.C:
	case <-r.Context().Done():
		// The caller's timeout fired, or it went away: nobody is waiting
		// for an answer, so don't spend the rest of the delay.
		c.log.DebugContext(r.Context(), "caller left before the charge finished", "order_id", req.OrderID)
		return
	}

	if c.random() < c.errorRate {
		// 503: an outage is temporary, so the caller may retry. Logged at
		// debug only: under load, every injected failure at info would
		// flood the logs.
		c.log.DebugContext(r.Context(), "failing the charge, as ERROR_RATE asks", "order_id", req.OrderID)
		writeJSON(w, http.StatusServiceUnavailable, errorResponse{"payment provider unavailable"})
		return
	}
	newCharge := func() chargeResponse {
		return chargeResponse{ChargeID: uuid.New().String(), OrderID: req.OrderID, AmountCents: req.AmountCents}
	}
	if key == "" {
		resp := newCharge()
		c.log.DebugContext(r.Context(), "charged", "order_id", req.OrderID, "charge_id", resp.ChargeID)
		writeJSON(w, http.StatusOK, resp)
		return
	}
	resp, outcome := c.replays.charge(key, req, newCharge)
	// At debug, every charge is logged with its trace ID, to follow one order
	// across services (LOG_LEVEL=debug).
	switch outcome {
	case reused:
		c.log.DebugContext(r.Context(), "idempotency key reused for a different charge", "order_id", req.OrderID)
		writeJSON(w, http.StatusUnprocessableEntity, errorResponse{"this Idempotency-Key was already used for a different charge"})
	case replayed:
		c.replayed.Inc()
		c.log.DebugContext(r.Context(), "charged earlier with this key", "order_id", req.OrderID, "charge_id", resp.ChargeID)
		writeJSON(w, http.StatusOK, resp)
	default:
		c.log.DebugContext(r.Context(), "charged", "order_id", req.OrderID, "charge_id", resp.ChargeID)
		writeJSON(w, http.StatusOK, resp)
	}
}

func writeJSON(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body)
}
