// Package database connects the services to Postgres: a pool of connections
// configured from the environment, a readiness check that says whether the
// database answers, and the pool's metrics.
//
// The pool connects lazily: creating it never touches the database, so a
// service whose database is down starts, reports itself not ready, and
// serves once the database is back, rather than crash-looping.
package database

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/httpserver"
)

// Config is where the database is and how the pool uses it.
type Config struct {
	pool *pgxpool.Config
}

// LoadConfig reads DATABASE_URL (required) and the pool's settings. libpq's
// PG* variables, such as PGSSLMODE and PGSSLROOTCERT, fill in what the URL
// leaves out, as they would for psql. A bad value is reported through the
// Loader, with every other bad setting.
//
//   - DB_MAX_CONNS (8): the most connections the pool holds. Every pod of
//     every service shares the database's 100 (max_connections, 3 of them
//     kept for superusers), so each takes a few. Measured on orders: at 100
//     orders/s, a pod held at most 4; with its CPU limit cut to 50m, so
//     that requests piled up, one opened all 8.
//   - DB_CONNECT_TIMEOUT (2s): the longest a new connection may take,
//     including TLS and the password exchange. It must be set: pgx goes on
//     opening a connection after the request that asked for it gives up, and
//     with no timeout, a database that doesn't answer would keep the pool's
//     slots busy for minutes. The kernel alone gives up on an unanswered
//     connection only after 127 s (Linux's default), and never on a server
//     that accepts it and then says nothing.
//   - DB_PING_TIMEOUT (500ms): pgx pings a connection that has been idle
//     for more than a second before handing it out. A connection whose
//     database has gone silent would otherwise make that ping wait out the
//     request's whole deadline; after this long, pgx drops it and opens
//     another.
//
// pgx's other defaults stay: a connection is closed after an hour, or after
// 30 minutes idle, and none is kept open in advance: the readiness probe's
// ping, every few seconds, keeps one warm anyway.
func LoadConfig(l *config.Loader) Config {
	url := l.RequiredString("DATABASE_URL")
	maxConns := l.Int("DB_MAX_CONNS", 8)
	connectTimeout := l.Duration("DB_CONNECT_TIMEOUT", 2*time.Second)
	pingTimeout := l.Duration("DB_PING_TIMEOUT", 500*time.Millisecond)
	if maxConns < 1 || maxConns > 100 {
		l.Invalid("DB_MAX_CONNS", fmt.Sprintf("%d is outside 1 to 100, the database's max_connections", maxConns))
	}
	if connectTimeout <= 0 {
		l.Invalid("DB_CONNECT_TIMEOUT", "must be positive")
	}
	if pingTimeout <= 0 {
		l.Invalid("DB_PING_TIMEOUT", "must be positive")
	}
	if url == "" {
		return Config{}
	}
	pool, err := ParseURL(url)
	if err != nil {
		l.Invalid("DATABASE_URL", err.Error())
		return Config{}
	}
	pool.MaxConns = int32(maxConns)
	pool.ConnConfig.ConnectTimeout = connectTimeout
	pool.PingTimeout = pingTimeout
	return Config{pool: pool}
}

// ParseURL parses a connection string the way pgx does, with the PG*
// variables. Its error leaves the string out: pgx quotes it in its own
// message, hiding the password in it only on a best-effort basis.
func ParseURL(url string) (*pgxpool.Config, error) {
	c, err := pgxpool.ParseConfig(url)
	if err == nil {
		return c, nil
	}
	if _, reason, ok := strings.Cut(err.Error(), "`: "); ok {
		return nil, errors.New(reason)
	}
	return nil, errors.New("isn't a connection string pgx can parse")
}

// NewPool returns a pool for cfg. It opens no connection: the first comes
// with the first query or ping.
func NewPool(cfg Config) (*pgxpool.Pool, error) {
	if cfg.pool == nil {
		return nil, errors.New("database: no configuration; use LoadConfig")
	}
	return pgxpool.NewWithConfig(context.Background(), cfg.pool)
}

// Check is the readiness check: the database answers a ping, within the
// probe's time limit (see httpserver). It fails while the database is down
// or unreachable, and passes again once a connection can be made.
func Check(pool *pgxpool.Pool) httpserver.Check {
	return httpserver.Check{Name: "database", Check: pool.Ping}
}
