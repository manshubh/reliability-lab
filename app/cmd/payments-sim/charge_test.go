package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
	"uuid"

	"reliability-lab/app/internal/config"
)

func newCharger(latency time.Duration, errorRate float64) *charger {
	return &charger{latency: latency, errorRate: errorRate, random: func() float64 { return 0.5 },
		log: slog.New(slog.DiscardHandler)}
}

func post(ctx context.Context, c *charger, body string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/charge", strings.NewReader(body))
	c.charge(rec, req)
	return rec
}

const goodBody = `{"order_id": "o-1", "amount_cents": 1250}`

func TestChargeSucceeds(t *testing.T) {
	rec := post(context.Background(), newCharger(0, 0), goodBody)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body %s", rec.Code, rec.Body)
	}
	var resp chargeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if _, err := uuid.Parse(resp.ChargeID); err != nil {
		t.Errorf("charge_id %q is not a UUID: %v", resp.ChargeID, err)
	}
	if resp.OrderID != "o-1" || resp.AmountCents != 1250 {
		t.Errorf("response = %+v, want the order and amount echoed", resp)
	}
}

func TestErrorRate(t *testing.T) {
	tests := []struct {
		rate float64
		draw float64
		want int
	}{
		{0, 0, http.StatusOK},                     // never fails, even on the lowest draw
		{1, 0.999, http.StatusServiceUnavailable}, // always fails, even on the highest
		{0.5, 0.49, http.StatusServiceUnavailable},
		{0.5, 0.5, http.StatusOK},
	}
	for _, tt := range tests {
		c := newCharger(0, tt.rate)
		c.random = func() float64 { return tt.draw }
		if got := post(context.Background(), c, goodBody).Code; got != tt.want {
			t.Errorf("rate %v, draw %v: status = %d, want %d", tt.rate, tt.draw, got, tt.want)
		}
	}
}

func TestBadRequests(t *testing.T) {
	for _, body := range []string{``, `not json`, `{"amount_cents": 5}`, `{"order_id": "o-1", "amount_cents": 0}`} {
		if got := post(context.Background(), newCharger(0, 0), body).Code; got != http.StatusBadRequest {
			t.Errorf("body %q: status = %d, want 400", body, got)
		}
	}
}

func TestLatencyIsAppliedAndCutShortByTheCaller(t *testing.T) {
	start := time.Now()
	post(context.Background(), newCharger(50*time.Millisecond, 0), goodBody)
	if took := time.Since(start); took < 50*time.Millisecond {
		t.Errorf("charge took %v, want at least LATENCY (50ms)", took)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	start = time.Now()
	rec := post(ctx, newCharger(5*time.Second, 0), goodBody)
	if took := time.Since(start); took > time.Second {
		t.Errorf("charge took %v after its caller gave up at 20ms, want it to stop waiting", took)
	}
	if rec.Body.Len() != 0 {
		t.Errorf("body = %q, want nothing written for a caller that left", rec.Body)
	}
}

func TestLoadChargerReportsEveryProblem(t *testing.T) {
	vars := map[string]string{"LATENCY": "abc", "ERROR_RATE": "2"}
	env := config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	loadCharger(env)
	err := env.Err()
	for _, want := range []string{`LATENCY: "abc" is not a duration`, "ERROR_RATE: 2 is outside 0 to 1"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
}
