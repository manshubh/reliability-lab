package database

import (
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/prometheus/client_golang/prometheus"
)

// NewCollector returns the pool's metrics, for the service's registry. They
// are read from the pool's own counters at each scrape, so they cost nothing
// between scrapes and need no goroutine of their own.
//
// The pool is the first place a database in trouble shows: when queries
// slow down, connections stay in use longer, the pool runs out, and
// requests start waiting for a connection before their queries even begin.
// db_pool_connections{state="in_use"} against db_pool_connections_max says
// how close it is, and db_pool_acquire_waits_total how often it got there.
func NewCollector(pool *pgxpool.Pool) prometheus.Collector {
	return &collector{stat: pool.Stat}
}

type collector struct {
	stat func() *pgxpool.Stat
}

var (
	connectionsDesc = prometheus.NewDesc("db_pool_connections",
		"Connections in the pool, by state: in_use by a caller, idle, or opening.", []string{"state"}, nil)
	maxConnectionsDesc = prometheus.NewDesc("db_pool_connections_max",
		"The most connections the pool may hold (DB_MAX_CONNS).", nil, nil)
	acquiresDesc = prometheus.NewDesc("db_pool_acquires_total",
		"Connections handed out by the pool.", nil, nil)
	waitsDesc = prometheus.NewDesc("db_pool_acquire_waits_total",
		"Connections handed out only after a wait, because none was idle.", nil, nil)
	waitSecondsDesc = prometheus.NewDesc("db_pool_acquire_wait_seconds_total",
		"Time spent in those waits.", nil, nil)
	canceledDesc = prometheus.NewDesc("db_pool_acquires_canceled_total",
		"Requests for a connection given up because the caller's deadline passed or it went away.", nil, nil)
	openedDesc = prometheus.NewDesc("db_pool_connections_opened_total",
		"Connections the pool opened.", nil, nil)
)

func (c *collector) Describe(ch chan<- *prometheus.Desc) {
	ch <- connectionsDesc
	ch <- maxConnectionsDesc
	ch <- acquiresDesc
	ch <- waitsDesc
	ch <- waitSecondsDesc
	ch <- canceledDesc
	ch <- openedDesc
}

func (c *collector) Collect(ch chan<- prometheus.Metric) {
	s := c.stat()
	gauge := func(d *prometheus.Desc, v float64, labels ...string) {
		ch <- prometheus.MustNewConstMetric(d, prometheus.GaugeValue, v, labels...)
	}
	counter := func(d *prometheus.Desc, v float64) {
		ch <- prometheus.MustNewConstMetric(d, prometheus.CounterValue, v)
	}
	gauge(connectionsDesc, float64(s.AcquiredConns()), "in_use")
	gauge(connectionsDesc, float64(s.IdleConns()), "idle")
	gauge(connectionsDesc, float64(s.ConstructingConns()), "opening")
	gauge(maxConnectionsDesc, float64(s.MaxConns()))
	counter(acquiresDesc, float64(s.AcquireCount()))
	counter(waitsDesc, float64(s.EmptyAcquireCount()))
	counter(waitSecondsDesc, s.EmptyAcquireWaitTime().Seconds())
	counter(canceledDesc, float64(s.CanceledAcquireCount()))
	counter(openedDesc, float64(s.NewConnsCount()))
}
