package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// catalog serves the catalog, read from the database.
type catalog struct {
	pool *pgxpool.Pool
	// timeout bounds each request's database work, so a slow or unreachable
	// database fails the request within this time instead of holding it.
	timeout time.Duration
	log     *slog.Logger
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
	ctx, cancel := context.WithTimeout(r.Context(), c.timeout)
	defer cancel()
	rows, err := c.pool.Query(ctx, "SELECT id, sku, name, price_cents FROM catalog_items WHERE id > $1 ORDER BY id LIMIT $2",
		after, limit+1)
	if err != nil {
		c.fail(w, r, err)
		return
	}
	items, err := pgx.CollectRows(rows, pgx.RowToStructByPos[item])
	if err != nil {
		c.fail(w, r, err)
		return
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
	writeJSON(w, http.StatusOK, p)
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
	ctx, cancel := context.WithTimeout(r.Context(), c.timeout)
	defer cancel()
	var it item
	err = c.pool.QueryRow(ctx, "SELECT id, sku, name, price_cents FROM catalog_items WHERE id = $1", id).
		Scan(&it.ID, &it.SKU, &it.Name, &it.PriceCents)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		writeJSON(w, http.StatusNotFound, errorResponse{"there is no item with that id"})
	case err != nil:
		c.fail(w, r, err)
	default:
		writeJSON(w, http.StatusOK, it)
	}
}

// fail answers a request the database couldn't serve: 503 when it ran out of
// time, which is worth retrying, and 500 otherwise.
func (c *catalog) fail(w http.ResponseWriter, r *http.Request, err error) {
	if r.Context().Err() != nil {
		// The client went away: nobody is waiting for an answer.
		return
	}
	c.log.ErrorContext(r.Context(), "couldn't read the catalog", "error", err.Error())
	if errors.Is(err, context.DeadlineExceeded) || pgconn.Timeout(err) {
		writeJSON(w, http.StatusServiceUnavailable, errorResponse{"the database didn't answer in time; try again"})
		return
	}
	writeJSON(w, http.StatusInternalServerError, errorResponse{"the catalog couldn't be read"})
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
