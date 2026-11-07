package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
	"uuid"

	"reliability-lab/app/internal/telemetry"
)

// payments charges orders at payments-sim.
type payments struct {
	url     string
	timeout time.Duration
	client  *http.Client
}

func newPayments(s settings, m *telemetry.ClientMetrics) *payments {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	// Go keeps only 2 idle connections per host by default. With more charges
	// than that in flight at once, every connection beyond the second would be
	// closed after its call and a new one opened for the next: a slow
	// payments-sim, with every job waiting on it, would see a new connection
	// for most charges. One per job that can run at once.
	transport.MaxIdleConnsPerHost = s.maxWorkers
	return &payments{
		url:     strings.TrimSuffix(s.paymentsURL, "/") + "/charge",
		timeout: s.chargeTimeout,
		// Traced outside the metrics, so the traceparent header that the
		// tracing adds is part of the call that is measured.
		client: &http.Client{Transport: telemetry.TraceCalls(m.RoundTripper("payments-sim", transport))},
	}
}

type chargeRequest struct {
	OrderID     string `json:"order_id"`
	AmountCents int64  `json:"amount_cents"`
}

type chargeResponse struct {
	ChargeID string `json:"charge_id"`
}

// charge charges amountCents for the order, and returns the charge's ID. The
// order's ID is the Idempotency-Key: however many times one order is
// charged, payments-sim makes one charge and answers every repeat with it.
//
// Any answer but 200, or none within the timeout, is an error, and the
// attempt fails; River tries again later. A 503 is payments-sim failing on
// purpose, and anything else is unexpected, so no error is treated as
// permanent yet.
func (p *payments) charge(ctx context.Context, orderID uuid.UUID, amountCents int64) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, p.timeout)
	defer cancel()
	body, err := json.Marshal(chargeRequest{OrderID: orderID.String(), AmountCents: amountCents})
	if err != nil {
		return "", err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.url, bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Idempotency-Key", orderID.String())
	resp, err := p.client.Do(req)
	if err != nil {
		return "", err
	}
	defer func() {
		// Read to the end, or the connection is closed instead of reused.
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64<<10))
		_ = resp.Body.Close()
	}()
	if resp.StatusCode != http.StatusOK {
		// The start of the answer goes into the error, which River keeps
		// with the attempt in the job's row.
		start, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
		return "", fmt.Errorf("payments-sim answered %d: %s", resp.StatusCode, bytes.TrimSpace(start))
	}
	var answer chargeResponse
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&answer); err != nil {
		return "", fmt.Errorf("payments-sim's answer isn't a charge: %w", err)
	}
	if answer.ChargeID == "" {
		return "", errors.New("payments-sim's answer has no charge_id")
	}
	return answer.ChargeID, nil
}
