// Package orderjobs holds the jobs that go through River, the queue in the
// orders database, between the services: the orders service queues them and
// the worker runs them. Both import this package, so they agree on each
// job's kind and arguments.
package orderjobs

import (
	"uuid"

	"github.com/riverqueue/river"
)

// ProcessOrder asks for a placed order to be processed. orders queues one in
// the same transaction that stores the order, so every stored order has its
// job, and no job exists for an order that was rolled back.
type ProcessOrder struct {
	OrderID uuid.UUID `json:"order_id"`
}

// Kind names the job in River's table. Queued jobs carry it, so it must
// never change.
func (ProcessOrder) Kind() string { return "process_order" }

// InsertOpts gives every process_order job 100 attempts, where River gives 25.
// Once they are used up, River gives the job up, and its order stays pending
// for good. The worker waits 30 s at most between two attempts. So when
// payments-sim answers every charge with an error at once, and no breaker
// stops the calls, 25 last for 5 minutes on average, and some orders are given
// up after 3. 100 last for 24 minutes on average, and hardly ever for less than
// 19. That is a calculation, but after 10 minutes of it on the lab, no order was
// lost, and the one that had failed most often had failed 51 times. They cost
// little: River keeps each attempt's error in the job's row, and a hundred of
// payments-sim's 503s take 1.3 KB there, compressed.
//
// It is set here, not where orders queues the job, so that a test of the
// worker queues the same job.
func (ProcessOrder) InsertOpts() river.InsertOpts {
	return river.InsertOpts{MaxAttempts: 100}
}
