package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
	"uuid"

	"github.com/prometheus/client_golang/prometheus/testutil"

	"reliability-lab/app/internal/config"
)

func newCharger(latency time.Duration, errorRate float64) *charger {
	env := config.FromLookup(func(string) (string, bool) { return "", false })
	c := loadCharger(env)
	c.latency, c.errorRate = latency, errorRate
	c.random = func() float64 { return 0.5 }
	return c
}

func post(ctx context.Context, c *charger, body string) *httptest.ResponseRecorder {
	return postWithKey(ctx, c, "", body)
}

func postWithKey(ctx context.Context, c *charger, key, body string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/charge", strings.NewReader(body))
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	c.charge(rec, req)
	return rec
}

func chargeID(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var resp chargeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil || resp.ChargeID == "" {
		t.Fatalf("body %q has no charge_id: %v", rec.Body, err)
	}
	return resp.ChargeID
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

func TestTheSameKeyGetsTheSameCharge(t *testing.T) {
	c := newCharger(0, 0)
	first := postWithKey(context.Background(), c, "order-7", `{"order_id": "o-7", "amount_cents": 500}`)
	// The same values, spaced and ordered differently: the same request.
	again := postWithKey(context.Background(), c, "order-7", `{ "amount_cents":500,"order_id":"o-7" }`)
	if first.Code != http.StatusOK || again.Code != http.StatusOK {
		t.Fatalf("statuses = %d then %d, want 200 twice; bodies %s %s", first.Code, again.Code, first.Body, again.Body)
	}
	if a, b := chargeID(t, first), chargeID(t, again); a != b {
		t.Errorf("charge IDs %s then %s, want the first charge replayed", a, b)
	}
	if got := testutil.ToFloat64(c.replayed); got != 1 {
		t.Errorf("charge_replays_total = %v, want 1", got)
	}
	other := postWithKey(context.Background(), c, "order-8", `{"order_id": "o-7", "amount_cents": 500}`)
	if chargeID(t, other) == chargeID(t, first) {
		t.Error("another key got the same charge, want a new one")
	}
	// Without a key, nothing is remembered: every request is a new charge.
	one, two := post(context.Background(), c, goodBody), post(context.Background(), c, goodBody)
	if chargeID(t, one) == chargeID(t, two) {
		t.Error("two charges without a key got the same charge ID")
	}
}

func TestTheSameKeyForADifferentChargeIsRefused(t *testing.T) {
	c := newCharger(0, 0)
	postWithKey(context.Background(), c, "k", `{"order_id": "o-1", "amount_cents": 500}`)
	for _, body := range []string{`{"order_id": "o-1", "amount_cents": 501}`, `{"order_id": "o-2", "amount_cents": 500}`} {
		if rec := postWithKey(context.Background(), c, "k", body); rec.Code != http.StatusUnprocessableEntity {
			t.Errorf("body %s: status = %d, want 422; body %s", body, rec.Code, rec.Body)
		}
	}
}

// A failed charge isn't remembered: the retry is a new charge, and it is the
// one remembered from then on.
func TestAFailureIsNotRemembered(t *testing.T) {
	c := newCharger(0, 1)
	if rec := postWithKey(context.Background(), c, "k", goodBody); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
	if n := c.replays.stored(); n != 0 {
		t.Errorf("%d keys remembered after a failure, want none", n)
	}
	c.errorRate = 0
	first := chargeID(t, postWithKey(context.Background(), c, "k", goodBody))
	if again := chargeID(t, postWithKey(context.Background(), c, "k", goodBody)); again != first {
		t.Errorf("charge IDs %s then %s, want the first success replayed", first, again)
	}
}

// Requests with one key at once, as when a job still running elsewhere is
// run again: one charge is made, and every request gets it.
func TestConcurrentRequestsWithTheSameKeyGetOneCharge(t *testing.T) {
	c := newCharger(10*time.Millisecond, 0)
	const n = 20
	ids := make([]string, n)
	var wg sync.WaitGroup
	for i := range n {
		wg.Go(func() {
			rec := postWithKey(context.Background(), c, "k", goodBody)
			if rec.Code == http.StatusOK {
				ids[i] = chargeID(t, rec)
			}
		})
	}
	wg.Wait()
	for i, id := range ids {
		if id == "" || id != ids[0] {
			t.Errorf("request %d got charge %q, request 0 got %q", i, id, ids[0])
		}
	}
	if got := testutil.ToFloat64(c.replayed); got != n-1 {
		t.Errorf("charge_replays_total = %v, want %d", got, n-1)
	}
}

func TestKeysAreForgottenByAgeAndByCount(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	r := newReplays(2, time.Minute)
	r.now = func() time.Time { return now }
	req := chargeRequest{OrderID: "o", AmountCents: 1}
	n := 0
	newCharge := func() chargeResponse { n++; return chargeResponse{ChargeID: strings.Repeat("c", n)} }
	r.charge("a", req, newCharge)
	r.charge("b", req, newCharge)
	r.charge("c", req, newCharge) // the third key: "a", the oldest, goes
	if _, outcome := r.charge("a", req, newCharge); outcome != charged {
		t.Errorf("key a after two newer keys: outcome %d, want a new charge", outcome)
	}
	if _, outcome := r.charge("c", req, newCharge); outcome != replayed {
		t.Errorf("key c: outcome %d, want a replay", outcome)
	}
	now = now.Add(time.Minute + time.Second)
	if got := r.stored(); got != 0 {
		t.Errorf("%d keys remembered after the TTL, want none", got)
	}
}

func TestBadKeysAreRefused(t *testing.T) {
	c := newCharger(0, 0)
	for _, key := range []string{strings.Repeat("k", 256), "bad-\xff-utf8"} {
		if rec := postWithKey(context.Background(), c, key, goodBody); rec.Code != http.StatusBadRequest {
			t.Errorf("key %.20q: status = %d, want 400", key, rec.Code)
		}
	}
	if rec := postWithKey(context.Background(), c, strings.Repeat("é", 255), goodBody); rec.Code != http.StatusOK {
		t.Errorf("a key of 255 characters: status = %d, want 200", rec.Code)
	}
}

func TestLoadChargerReportsEveryProblem(t *testing.T) {
	vars := map[string]string{"LATENCY": "abc", "ERROR_RATE": "2", "IDEMPOTENCY_KEYS": "0", "IDEMPOTENCY_TTL": "0s"}
	env := config.FromLookup(func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	loadCharger(env)
	err := env.Err()
	for _, want := range []string{`LATENCY: "abc" is not a duration`, "ERROR_RATE: 2 is outside 0 to 1",
		"IDEMPOTENCY_KEYS: must be at least 1", "IDEMPOTENCY_TTL: must be positive"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
}
