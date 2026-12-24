package schema

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	"go.yaml.in/yaml/v3"
)

// The database's exporter measures the order queue with the queries in this
// ConfigMap, relative to the repository root. They read tables the
// migrations make, so they are tested with the migrations: a schema change
// that breaks one fails here.
const queriesFile = "platform/data/orders-db-queries.yaml"

// exporterQuery is one query as CloudNativePG reads it.
type exporterQuery struct {
	Query            string                         `yaml:"query"`
	Primary          bool                           `yaml:"primary"`
	TargetDatabases  []string                       `yaml:"target_databases"`
	PredicateQuery   string                         `yaml:"predicate_query"`
	Metrics          []map[string]map[string]string `yaml:"metrics"`
	metricsByColumns map[string]string
}

func loadQueries(t *testing.T) map[string]*exporterQuery {
	t.Helper()
	dir, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	for !fileExists(filepath.Join(dir, queriesFile)) {
		if filepath.Dir(dir) == dir {
			t.Fatalf("can't find %s above the tests", queriesFile)
		}
		dir = filepath.Dir(dir)
	}
	content, err := os.ReadFile(filepath.Join(dir, queriesFile))
	if err != nil {
		t.Fatal(err)
	}
	var configMap struct {
		Data map[string]string `yaml:"data"`
	}
	if err := yaml.Unmarshal(content, &configMap); err != nil {
		t.Fatalf("%s: %v", queriesFile, err)
	}
	queries := map[string]*exporterQuery{}
	if err := yaml.Unmarshal([]byte(configMap.Data["queries"]), &queries); err != nil || len(queries) == 0 {
		t.Fatalf("%s: data.queries holds no queries: %v", queriesFile, err)
	}
	for name, q := range queries {
		q.metricsByColumns = map[string]string{}
		for _, m := range q.Metrics {
			for column, settings := range m {
				q.metricsByColumns[column] = settings["usage"]
			}
		}
		if !q.Primary || !slices.Equal(q.TargetDatabases, []string{"orders"}) || q.PredicateQuery == "" {
			t.Errorf("%s: primary %v, target_databases %v, predicate_query %q; want true, [orders] and a predicate",
				name, q.Primary, q.TargetDatabases, q.PredicateQuery)
		}
	}
	return queries
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// asExporter runs the predicate, then, if it says true, the query, the way
// CloudNativePG's exporter does: as cnpg_metrics_exporter, in one read-only
// transaction, with search_path pinned. It returns each row as column name
// to value, or ran=false when the predicate said no.
func asExporter(t *testing.T, conn *pgx.Conn, q *exporterQuery) (rows []map[string]any, ran bool) {
	t.Helper()
	ctx := context.Background()
	tx, err := conn.BeginTx(ctx, pgx.TxOptions{AccessMode: pgx.ReadOnly})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = tx.Rollback(ctx) }()
	if _, err := tx.Exec(ctx, "SET LOCAL search_path TO pg_catalog, public, pg_temp"); err != nil {
		t.Fatal(err)
	}
	var ok bool
	if err := tx.QueryRow(ctx, q.PredicateQuery).Scan(&ok); err != nil {
		t.Fatalf("predicate_query: %v", err)
	}
	if !ok {
		return nil, false
	}
	result, err := tx.Query(ctx, q.Query)
	if err != nil {
		t.Fatalf("query: %v", err)
	}
	rows, err = pgx.CollectRows(result, pgx.RowToMap)
	if err != nil {
		t.Fatalf("query: %v", err)
	}
	return rows, true
}

func exporterConn(t *testing.T, url string) *pgx.Conn {
	t.Helper()
	exporter, err := pg.AsExporter(url)
	if err != nil {
		t.Fatal(err)
	}
	conn, err := pgx.Connect(context.Background(), exporter)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close(context.Background()) })
	return conn
}

// migratedDatabase makes a database with the whole schema, and connects to
// it twice: as its owner, to write rows, and as the exporter.
func migratedDatabase(t *testing.T) (owner, exporter *pgx.Conn) {
	t.Helper()
	ctx := context.Background()
	url := pg.NewDatabase(t)
	db, err := sql.Open("pgx", url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	up(t, db)
	owner, err = pgx.Connect(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = owner.Close(ctx) })
	return owner, exporterConn(t, url)
}

// Before the migrations, every predicate says no, so no query runs, and
// none fails.
func TestTheQueueQueriesWaitForTheSchema(t *testing.T) {
	t.Parallel()
	url := pg.NewDatabase(t)
	conn := exporterConn(t, url)
	for name, q := range loadQueries(t) {
		if _, ran := asExporter(t, conn, q); ran {
			t.Errorf("%s ran on a database with no schema, want its predicate to skip it", name)
		}
	}
}

// Against the migrated schema with known rows, each query gives the numbers
// the rows call for, every column it returns is a declared metric, and
// every state appears, with 0 when no job is in it.
func TestTheQueueQueriesMeasureTheQueue(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	owner, conn := migratedDatabase(t)
	queries := loadQueries(t)

	pending, jobs := queries["orders_pending"], queries["process_order_jobs"]
	if pending == nil || jobs == nil {
		t.Fatalf("%s must have orders_pending and process_order_jobs, has %v", queriesFile, keys(queries))
	}

	// Empty: no order waits, and every state reads 0.
	rows, _ := asExporter(t, conn, pending)
	checkColumns(t, "orders_pending", pending, rows)
	if len(rows) != 1 || number(t, rows[0]["count"]) != 0 || number(t, rows[0]["oldest_age_seconds"]) != 0 {
		t.Errorf("orders_pending on no orders = %v, want count 0 and age 0", rows)
	}

	// Three pending orders, the oldest placed 90 s ago, and a completed one
	// placed earlier, which doesn't count. Jobs in several states, a
	// completed one and one of another kind, which don't count either.
	if _, err := owner.Exec(ctx, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents, status, created_at, completed_at, charge_id)
		VALUES ('a', sha256('a'), 1, 1, 100, 'pending', now() - interval '90 seconds', NULL, NULL),
			('b', sha256('b'), 1, 1, 100, 'pending', now() - interval '30 seconds', NULL, NULL),
			('c', sha256('c'), 1, 1, 100, 'pending', now(), NULL, NULL),
			('d', sha256('d'), 1, 1, 100, 'completed', now() - interval '1 hour', now(), 'ch-d')`); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `INSERT INTO river_job (kind, args, max_attempts, state, finalized_at)
		VALUES ('process_order', '{}', 25, 'available', NULL), ('process_order', '{}', 25, 'available', NULL),
			('process_order', '{}', 25, 'retryable', NULL), ('process_order', '{}', 25, 'discarded', now()),
			('process_order', '{}', 25, 'completed', now()), ('other_kind', '{}', 25, 'available', NULL)`); err != nil {
		t.Fatal(err)
	}

	rows, _ = asExporter(t, conn, pending)
	if len(rows) != 1 {
		t.Fatalf("orders_pending gave %d rows, want 1", len(rows))
	}
	if n, age := number(t, rows[0]["count"]), number(t, rows[0]["oldest_age_seconds"]); n != 3 || age < 90 || age > 100 {
		t.Errorf("orders_pending = count %v, oldest %v s; want 3, and about 90 s", n, age)
	}

	rows, _ = asExporter(t, conn, jobs)
	checkColumns(t, "process_order_jobs", jobs, rows)
	got := map[string]float64{}
	for _, row := range rows {
		state, _ := row["state"].(string)
		got[state] = number(t, row["count"])
	}
	want := map[string]float64{"available": 2, "scheduled": 0, "retryable": 1, "running": 0, "discarded": 1, "cancelled": 0}
	if len(got) != len(want) {
		t.Errorf("process_order_jobs gave states %v, want exactly %v", got, want)
	}
	for state, n := range want {
		if g, ok := got[state]; !ok || g != n {
			t.Errorf("process_order_jobs{state=%q} = %v (present %v), want %v", state, g, ok, n)
		}
	}
}

// checkColumns: the query returns exactly the columns its metrics declare.
func checkColumns(t *testing.T, name string, q *exporterQuery, rows []map[string]any) {
	t.Helper()
	if len(rows) == 0 {
		t.Errorf("%s returned no row", name)
		return
	}
	returned := keys(rows[0])
	declared := keys(q.metricsByColumns)
	if !slices.Equal(returned, declared) {
		t.Errorf("%s returns columns %v, but its metrics declare %v", name, returned, declared)
	}
}

func keys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}

// number reads a count (bigint) or an extract() (numeric) as a float, as the
// exporter does.
func number(t *testing.T, v any) float64 {
	t.Helper()
	switch n := v.(type) {
	case int64:
		return float64(n)
	case pgtype.Numeric:
		f, err := n.Float64Value()
		if err != nil {
			t.Fatal(err)
		}
		return f.Float64
	}
	t.Fatalf("%v (%T) isn't a number", v, v)
	return 0
}
