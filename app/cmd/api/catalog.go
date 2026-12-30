package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"runtime/debug"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/jackc/puddle/v2"
	"github.com/prometheus/client_golang/prometheus"
)

// catalog serves the catalog, from the database or from memory.
type catalog struct {
	pool *pgxpool.Pool
	// timeout bounds each question to the database, so a slow or unreachable
	// one fails the request within this time instead of holding it.
	timeout time.Duration
	// cache is nil when it is switched off (STALE_CACHE).
	cache   *cache
	answers *prometheus.CounterVec
	log     *slog.Logger
}

// Where an answer came from, as catalog_cache_requests_total counts it.
const (
	hit   = "hit"
	miss  = "miss"
	stale = "stale"
)

func newCatalog(pool *pgxpool.Pool, s settings, reg prometheus.Registerer, log *slog.Logger) *catalog {
	c := &catalog{
		pool:    pool,
		timeout: s.requestTimeout,
		answers: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "catalog_cache_requests_total",
			Help: "Catalog requests, by where their answer came from: hit (memory, still fresh), miss (the database, " +
				"its failures included) or stale (memory, older than CACHE_FRESH_FOR, because the database was slow or " +
				"failed). With STALE_CACHE=off, each one is a miss.",
		}, []string{"outcome"}),
		log: log,
	}
	if s.staleCache {
		c.cache = newCache(s.cache, int(pool.Stat().MaxConns()))
	}
	// Every outcome is there from the start, at 0, so that no old answers
	// read as 0 and not as nothing.
	for _, outcome := range []string{hit, miss, stale} {
		c.answers.WithLabelValues(outcome)
	}
	reg.MustRegister(c.answers)
	return c
}

type item struct {
	ID         int32  `json:"id"`
	SKU        string `json:"sku"`
	Name       string `json:"name"`
	PriceCents int32  `json:"price_cents"`
}

type page struct {
	Items []item `json:"items"`
	// Next is the URL of the page after this one, or absent on the last.
	Next string `json:"next,omitempty"`
}

type errorResponse struct {
	Error string `json:"error"`
}

// A page holds 20 items unless the client asks otherwise, and at most 100:
// 1.5 KB and 7.3 KB of JSON, measured.
const (
	defaultLimit = 20
	maxLimit     = 100
)

// list handles GET /catalog?after=<id>&limit=<n>: the items with an id
// greater than after (0 if absent), in order of id, limit of them. Paging is
// by key, not by offset: each page is a range of the primary key's index,
// as cheap at the thousandth page as at the first, where an OFFSET would read
// and throw away every row before the page. And a page never shifts when
// items are added before it.
//
// The response has the page's items and, unless it is the last page, the
// URL of the next one. One row more than the page is read: if it is there,
// there is a next page. A bad after or limit gets 400.
func (c *catalog) list(w http.ResponseWriter, r *http.Request) {
	after, limit, err := pageParams(r.URL.Query())
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errorResponse{err.Error()})
		return
	}
	// The page's own numbers, defaults included, not the URL as it came: with
	// and without limit=20 is the same page.
	c.send(w, r, fmt.Sprintf("page/%d/%d", after, limit), func(ctx context.Context) (answer, error) {
		return c.readPage(ctx, after, limit)
	})
}

func (c *catalog) readPage(ctx context.Context, after int32, limit int) (answer, error) {
	rows, err := c.pool.Query(ctx, "SELECT id, sku, name, price_cents FROM catalog_items WHERE id > $1 ORDER BY id LIMIT $2",
		after, limit+1)
	if err != nil {
		return answer{}, err
	}
	items, err := pgx.CollectRows(rows, pgx.RowToStructByPos[item])
	if err != nil {
		return answer{}, err
	}
	p := page{Items: items}
	if len(items) > limit {
		p.Items = items[:limit]
		p.Next = fmt.Sprintf("/catalog?after=%d&limit=%d", p.Items[limit-1].ID, limit)
	}
	if p.Items == nil {
		// [] rather than null, after the last item.
		p.Items = []item{}
	}
	return answer{code: http.StatusOK, body: p, items: len(p.Items)}, nil
}

// pageParams reads after and limit, with their defaults.
func pageParams(q url.Values) (after int32, limit int, err error) {
	if v := q.Get("after"); v != "" {
		n, err := strconv.ParseInt(v, 10, 32)
		if err != nil || n < 0 {
			return 0, 0, errors.New("after must be an item's id: a whole number, 0 or more")
		}
		after = int32(n)
	}
	limit = defaultLimit
	if v := q.Get("limit"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > maxLimit {
			return 0, 0, fmt.Errorf("limit must be a whole number from 1 to %d", maxLimit)
		}
		limit = n
	}
	return after, limit, nil
}

// item handles GET /catalog/{id}: 200 with the item, 404 if there is none,
// 400 if the id isn't a whole number.
func (c *catalog) item(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 32)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errorResponse{"the item's id must be a whole number"})
		return
	}
	c.send(w, r, fmt.Sprintf("item/%d", id), func(ctx context.Context) (answer, error) {
		return c.readItem(ctx, id)
	})
}

func (c *catalog) readItem(ctx context.Context, id int64) (answer, error) {
	var it item
	err := c.pool.QueryRow(ctx, "SELECT id, sku, name, price_cents FROM catalog_items WHERE id = $1", id).
		Scan(&it.ID, &it.SKU, &it.Name, &it.PriceCents)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return answer{code: http.StatusNotFound, body: errorResponse{"there is no item with that id"}}, nil
	case err != nil:
		return answer{}, err
	}
	return answer{code: http.StatusOK, body: it, items: 1}, nil
}

// send answers a request with what read finds in the database, or with what is
// in memory under key:
//
//   - A fresh answer in memory: that one. The database isn't asked.
//   - An old one: the database is asked again, and has until patience is over.
//     If it is slow, the request gets the old answer. The question goes on, and
//     whoever comes next gets what it finds. If too many old answers are being
//     renewed already, the request gets its old one at once.
//   - None: the request waits for the database, for up to the timeout.
//
// A database that fails gets the same treatment as a slow one: if there is an
// old answer, that is what users get, and not the error. Most of these errors
// are a slow database, too, seen by a request that joined a question shortly
// before its timeout. The others come from a database that restarts or changes
// its primary, and to a user, a price from a few minutes ago is worth more than
// an error then, too. What it hides, the log and the counter show, and maxAge
// ends it.
func (c *catalog) send(w http.ResponseWriter, r *http.Request, key string, read func(context.Context) (answer, error)) {
	if c.cache == nil {
		a, err := c.ask(r.Context(), read)
		if err != nil {
			c.fail(w, r, err)
			return
		}
		c.give(w, miss, a)
		return
	}

	old, found := c.cache.look(key)
	if found && c.cache.fresh(old) {
		c.give(w, hit, old)
		return
	}
	asked := c.cache.renew(r.Context(), key, found, func(ctx context.Context) (answer, error) {
		a, err := c.ask(ctx, read)
		// With an old answer, no request fails, so none logs it. A pool that
		// closes is the end of this process, and no failure of the database.
		if err != nil && found && !errors.Is(err, puddle.ErrClosedPool) && !errors.Is(err, context.Canceled) {
			c.logFailure(ctx, err)
		}
		return a, err
	})
	// With no old answer, this stays nil, and a nil channel never has anything:
	// the request waits for as long as the question takes.
	var enough <-chan time.Time
	if found {
		enough = time.After(c.cache.patience)
	}
	select {
	case got := <-asked:
		switch {
		case got.Err == nil:
			c.give(w, miss, got.Val.(answer))
		case found:
			c.give(w, stale, old)
		default:
			c.fail(w, r, got.Err)
		}
	case <-enough:
		c.give(w, stale, old)
	case <-r.Context().Done():
		// The client went away: nobody is waiting for an answer.
	}
}

// ask puts one question to the database, within the timeout.
//
// A panic becomes an error. In a request, net/http would catch it, but a
// question in the background has no request around it, and would end the process,
// and with it everybody's requests.
func (c *catalog) ask(ctx context.Context, read func(context.Context) (answer, error)) (a answer, err error) {
	ctx, cancel := context.WithTimeout(ctx, c.timeout)
	defer cancel()
	defer func() {
		if p := recover(); p != nil {
			err = fmt.Errorf("panic: %v\n%s", p, debug.Stack())
		}
	}()
	return read(ctx)
}

// give sends an answer, and counts where it came from.
func (c *catalog) give(w http.ResponseWriter, outcome string, a answer) {
	c.answers.WithLabelValues(outcome).Inc()
	writeJSON(w, a.code, a.body)
}

// fail answers a request that needed the database and got nothing from it: 503
// when it ran out of time, which is worth retrying, and 500 otherwise.
func (c *catalog) fail(w http.ResponseWriter, r *http.Request, err error) {
	if r.Context().Err() != nil {
		// The client went away: nobody is waiting for an answer.
		return
	}
	c.answers.WithLabelValues(miss).Inc()
	c.logFailure(r.Context(), err)
	// Busy is for those with an old answer, but a request can join such a
	// question just when that answer gets too old. The next try asks for itself.
	if errors.Is(err, context.DeadlineExceeded) || pgconn.Timeout(err) || errors.Is(err, errBusy) {
		writeJSON(w, http.StatusServiceUnavailable, errorResponse{"the database didn't answer in time; try again"})
		return
	}
	writeJSON(w, http.StatusInternalServerError, errorResponse{"the catalog couldn't be read"})
}

func (c *catalog) logFailure(ctx context.Context, err error) {
	c.log.ErrorContext(ctx, "couldn't read the catalog", "error", err.Error())
}

func writeJSON(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	enc := json.NewEncoder(w)
	// Go escapes & < > by default, for JSON pasted into HTML; next links
	// would read /catalog?after=20\u0026limit=20. The answers are only ever
	// JSON, so they are written as they are.
	enc.SetEscapeHTML(false)
	_ = enc.Encode(body)
}
