// Package orderjobs holds the jobs that go through River, the queue in the
// orders database, between the services: the orders service queues them and
// the worker runs them. Both import this package, so they agree on each
// job's kind and arguments.
package orderjobs

import "uuid"

// ProcessOrder asks for a placed order to be processed. orders queues one in
// the same transaction that stores the order, so every stored order has its
// job, and no job exists for an order that was rolled back.
type ProcessOrder struct {
	OrderID uuid.UUID `json:"order_id"`
}

// Kind names the job in River's table. Queued jobs carry it, so it must
// never change.
func (ProcessOrder) Kind() string { return "process_order" }
