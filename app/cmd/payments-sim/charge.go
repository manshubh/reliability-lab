package main

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"time"
	"uuid"

	"reliability-lab/app/internal/config"
)

// charger answers POST /charge.
type charger struct {
	latency   time.Duration
	errorRate float64
	// random returns a number in [0, 1); tests replace it to choose which
	// charges fail.
	random func() float64
	log    *slog.Logger
}

func loadCharger(env *config.Loader) *charger {
	c := &charger{
		latency:   env.Duration("LATENCY", 50*time.Millisecond),
		errorRate: env.Float("ERROR_RATE", 0),
		random:    rand.Float64,
		log:       slog.New(slog.DiscardHandler),
	}
	if c.latency < 0 {
		env.Invalid("LATENCY", "must not be negative")
	}
	if c.errorRate < 0 || c.errorRate > 1 {
		env.Invalid("ERROR_RATE", fmt.Sprintf("%v is outside 0 to 1 (0.05 fails 5%% of charges)", c.errorRate))
	}
	return c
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

func (c *charger) charge(w http.ResponseWriter, r *http.Request) {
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
	resp := chargeResponse{ChargeID: uuid.New().String(), OrderID: req.OrderID, AmountCents: req.AmountCents}
	// At debug, every charge is logged with its trace ID, to follow one order
	// across services (LOG_LEVEL=debug).
	c.log.DebugContext(r.Context(), "charged", "order_id", req.OrderID, "charge_id", resp.ChargeID)
	writeJSON(w, http.StatusOK, resp)
}

func writeJSON(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body)
}
