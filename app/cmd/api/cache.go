package main

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"golang.org/x/sync/singleflight"

	"reliability-lab/app/internal/config"
)

// cache keeps the catalog's answers in memory, one for each question: an item,
// or a page. It hands them out, asks for new ones, and drops them. What an old
// answer is good for isn't decided here, but where a request is answered (see
// catalog.send).
type cache struct {
	cacheSettings
	flights singleflight.Group
	// renewals has an entry for each question under way that is asked although
	// there is an old answer. It is full when no more of them may be asked.
	renewals chan struct{}

	mu   sync.Mutex
	kept map[string]answer
	// items is how many the kept answers have together, of maxItems.
	items int
}

type cacheSettings struct {
	freshFor time.Duration
	patience time.Duration
	maxAge   time.Duration
	maxItems int
}

// answer is what the database said to one question, ready to be sent. All who
// ask the same get the very same one, so nobody may change it: not the body,
// and not the items that it points to.
type answer struct {
	code int
	body any
	// items is how many are in the body: 0 for an item that isn't there, and
	// for a page after the last one.
	items int
	// askedAt is when the question was asked, not when the answer came: the
	// catalog may have changed since then.
	askedAt time.Time
}

// loadCacheSettings reads how the catalog is kept in memory:
//
//   - CACHE_FRESH_FOR (2m): how long an answer is given out without asking the
//     database again. A change to the catalog shows this much later at most,
//     as long as the database is fast.
//   - CACHE_PATIENCE (100ms): how long a request waits for the database when
//     there is an old answer that it could have. A healthy database needs
//     about a millisecond, so after 100 it is slow, and there is still room
//     before the 250 ms in which users are promised an answer.
//   - CACHE_MAX_AGE (1h): the oldest answer ever given out. It gives whoever
//     is called to a slow database an hour in which users don't feel it. A day
//     would be easier on them, but a query that never works again would then
//     go unnoticed for a day.
//   - CACHE_MAX_ITEMS (20000): how many items are kept at once. It counts the
//     items in the answers, not the answers, as a page of 100 takes far more
//     memory than a single item. Measured on the heap: what the baseline load
//     asks for is 1,000 answers with 5,700 items, and takes 1 MiB. Filled to
//     the limit, it is 2 MiB with pages of 100, and 8 MiB with the smallest
//     ones. The pod has 64 MiB.
func loadCacheSettings(env *config.Loader) cacheSettings {
	s := cacheSettings{
		freshFor: env.Duration("CACHE_FRESH_FOR", 2*time.Minute),
		patience: env.Duration("CACHE_PATIENCE", 100*time.Millisecond),
		maxAge:   env.Duration("CACHE_MAX_AGE", time.Hour),
		maxItems: env.Int("CACHE_MAX_ITEMS", 20_000),
	}
	if s.freshFor <= 0 {
		env.Invalid("CACHE_FRESH_FOR", "must be positive")
	}
	if s.patience <= 0 {
		env.Invalid("CACHE_PATIENCE", "must be positive")
	}
	if s.maxAge < s.freshFor {
		env.Invalid("CACHE_MAX_AGE", fmt.Sprintf("must be at least CACHE_FRESH_FOR (%s)", s.freshFor))
	}
	if s.maxItems < maxLimit {
		env.Invalid("CACHE_MAX_ITEMS", fmt.Sprintf("must be at least %d, the items on the largest page", maxLimit))
	}
	return s
}

// newCache returns an empty cache for a pool of this many connections. The
// renewal of old answers may keep half of them busy, and no more. Nobody waits
// for it, so nothing else holds it back: when the database hangs, each old
// answer that somebody asks for would take a connection for as long as the
// timeout. Soon there would be none left for the readiness check, and the pod
// would get no more requests, with every answer in memory.
//
// In normal times, a renewal takes a millisecond, and hardly two meet. With the
// database's answers 150 ms late, under the baseline load, one or two are under
// way in a pod at any time.
func newCache(s cacheSettings, connections int) *cache {
	return &cache{
		cacheSettings: s,
		renewals:      make(chan struct{}, max(1, connections/2)),
		kept:          map[string]answer{},
	}
}

// look returns the answer kept under key, unless it is older than maxAge.
func (c *cache) look(key string) (a answer, found bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	a, found = c.kept[key]
	if !found || time.Since(a.askedAt) > c.maxAge {
		return answer{}, false
	}
	return a, true
}

func (c *cache) fresh(a answer) bool {
	return time.Since(a.askedAt) < c.freshFor
}

// errBusy says that as many old answers are being renewed as may be at once.
var errBusy = errors.New("too many old answers are being renewed already")

// renew asks for a new answer and keeps it. While the question is under way,
// everyone else who asks it waits for the same answer, so a slow database gets
// each question once, and not once for each user.
//
// haveOld says that the request has an old answer. Then the question may be
// refused, at once and with errBusy. One that somebody has to wait for never is.
//
// The question goes on when the request that asked it is over: ask gets the
// request's values, such as its trace, but not its end. If the request took the
// old answer and left, and its query were cancelled for that, pgx would close
// the connection, and opening the next one takes several round trips to a
// database that is slow already. And nobody would ever get the new answer. So
// ask has to limit its own time.
func (c *cache) renew(ctx context.Context, key string, haveOld bool, ask func(context.Context) (answer, error)) <-chan singleflight.Result {
	ctx = context.WithoutCancel(ctx)
	return c.flights.DoChan(key, func() (any, error) {
		if haveOld {
			select {
			case c.renewals <- struct{}{}:
				defer func() { <-c.renewals }()
			default:
				return nil, errBusy
			}
		}
		askedAt := time.Now()
		a, err := ask(ctx)
		if err != nil {
			return nil, err
		}
		a.askedAt = askedAt
		c.keep(key, a)
		return a, nil
	})
}

// keep stores an answer in the place of the one before. If there is no room for
// it, others go, whichever come first: to know the ones that nobody needs, each
// request would have to leave a note, and in the lab it never comes to that.
//
// An answer with nothing in it isn't kept: no such item, or a page after the
// last one. Anybody can ask for any number, and there are billions of those. But
// it does end the answer that was there: what that one had is gone.
func (c *cache) keep(key string, a answer) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.drop(key)
	if a.items == 0 {
		return
	}
	for other := range c.kept {
		if c.items+a.items <= c.maxItems {
			break
		}
		c.drop(other)
	}
	c.kept[key] = a
	c.items += a.items
}

// drop forgets the answer under key, if there is one. The caller has the lock.
func (c *cache) drop(key string) {
	c.items -= c.kept[key].items
	delete(c.kept, key)
}
