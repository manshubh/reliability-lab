package main

import (
	"container/list"
	"crypto/sha256"
	"fmt"
	"sync"
	"time"
)

// replays remembers the first successful answer given for each
// Idempotency-Key, so that a client sending the same charge again (the
// worker runs a job again after a crash, say) gets the same charge back
// instead of a second one, as a real payment provider's API does.
//
// It is in memory only: a restart of payments-sim's one pod forgets every
// key, and a repeat after that is charged again. That is acceptable for a
// simulator. It is bounded both ways, so a busy run can't grow it until the
// pod runs out of memory: a key is forgotten once it is older than ttl, or
// when limit newer keys have been stored since. Keys arrive in time order, so
// one queue, oldest first, serves both bounds.
type replays struct {
	limit int
	ttl   time.Duration
	now   func() time.Time

	mu    sync.Mutex
	keys  map[string]*list.Element
	queue *list.List // of *replay, oldest at the front
}

type replay struct {
	key    string
	hash   [sha256.Size]byte
	answer chargeResponse
	at     time.Time
}

func newReplays(limit int, ttl time.Duration) *replays {
	return &replays{limit: limit, ttl: ttl, now: time.Now, keys: map[string]*list.Element{}, queue: list.New()}
}

// chargeHash is what a key stands for: the request's values, not its bytes,
// so the same charge sent with other spacing or field order is the same
// request.
func chargeHash(req chargeRequest) [sha256.Size]byte {
	return sha256.Sum256(fmt.Appendf(nil, "order_id=%s\namount_cents=%d", req.OrderID, req.AmountCents))
}

// The outcomes of charging under a key.
const (
	charged  = iota // a new charge, now remembered under the key
	replayed        // the key's earlier charge, given again
	reused          // the key was used for a different charge: nothing is done
)

// charge returns the answer for req under key: the one remembered for the
// key, or, for a new key, the answer made by newCharge, which is then
// remembered. The lookup and the store are one step under the lock, so two
// requests with the same key at once can't both charge: the first to get
// here charges, and the second gets its answer.
func (r *replays) charge(key string, req chargeRequest, newCharge func() chargeResponse) (chargeResponse, int) {
	hash := chargeHash(req)
	r.mu.Lock()
	defer r.mu.Unlock()
	// The time is read under the lock, so keys enter the queue in time order.
	now := r.now()
	r.forgetOld(now)
	if e, ok := r.keys[key]; ok {
		earlier := e.Value.(*replay)
		if earlier.hash != hash {
			return chargeResponse{}, reused
		}
		return earlier.answer, replayed
	}
	answer := newCharge()
	r.keys[key] = r.queue.PushBack(&replay{key: key, hash: hash, answer: answer, at: now})
	for r.queue.Len() > r.limit {
		r.forget(r.queue.Front())
	}
	return answer, charged
}

// forgetOld drops the keys older than ttl, from the front of the queue.
func (r *replays) forgetOld(now time.Time) {
	for e := r.queue.Front(); e != nil && now.Sub(e.Value.(*replay).at) > r.ttl; e = r.queue.Front() {
		r.forget(e)
	}
}

func (r *replays) forget(e *list.Element) {
	delete(r.keys, e.Value.(*replay).key)
	r.queue.Remove(e)
}

// stored is how many keys are remembered now.
func (r *replays) stored() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.forgetOld(r.now())
	return r.queue.Len()
}
