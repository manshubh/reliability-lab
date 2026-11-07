package schema

import (
	"context"
	"database/sql"
	"fmt"
	"io/fs"
	"os"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib" // the "pgx" database/sql driver
	"github.com/pressly/goose/v3"
	"github.com/pressly/goose/v3/lock"
	"github.com/riverqueue/river/riverdriver/riverpgxv5"
	"github.com/riverqueue/river/rivermigrate"

	"reliability-lab/app/internal/pgtest"
)

var pg *pgtest.Server

// The schema's tests start from empty databases.
func TestMain(m *testing.M) {
	os.Exit(pgtest.Run(m, &pg, nil))
}

func open(t *testing.T) *sql.DB {
	t.Helper()
	db, err := sql.Open("pgx", pg.NewDatabase(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	return db
}

func up(t *testing.T, db *sql.DB) []*goose.MigrationResult {
	t.Helper()
	results, err := Up(context.Background(), db)
	if err != nil {
		t.Fatal(err)
	}
	return results
}

func migrationFiles(t *testing.T) []string {
	t.Helper()
	files, err := fs.Glob(Migrations, "*.sql")
	if err != nil || len(files) == 0 {
		t.Fatalf("no migrations found: %v", err)
	}
	return files
}

// tables lists the tables in the public schema, goose's own aside.
func tables(t *testing.T, db *sql.DB) []string {
	t.Helper()
	rows, err := db.QueryContext(context.Background(), `SELECT tablename FROM pg_tables
		WHERE schemaname = 'public' AND tablename <> 'goose_db_version' ORDER BY tablename`)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rows.Close() }()
	var names []string
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			t.Fatal(err)
		}
		names = append(names, name)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	return names
}

func TestUpAppliesEveryMigrationInOrderThenNothing(t *testing.T) {
	t.Parallel()
	db := open(t)
	files := migrationFiles(t)
	results := up(t, db)
	if len(results) != len(files) {
		t.Fatalf("applied %d migrations, want all %d", len(results), len(files))
	}
	for i, r := range results {
		if want := int64(i + 1); r.Source.Version != want {
			t.Errorf("migration %d applied was version %d, want %d: versions must run in sequence", i, r.Source.Version, want)
		}
	}
	got := strings.Join(tables(t, db), " ")
	want := "catalog_items orders river_job river_leader river_notification river_queue"
	if got != want {
		t.Errorf("tables = %s, want %s", got, want)
	}

	if again := up(t, db); len(again) != 0 {
		t.Errorf("a second run applied %d migrations, want none", len(again))
	}
	if v, err := Version(context.Background(), db); err != nil || v != int64(len(files)) {
		t.Errorf("Version = %d, %v; want %d, the last migration", v, err, len(files))
	}
}

// Every Down undoes its Up: after going down to version 0, only goose's own
// table is left, and going up again works.
func TestDownUndoesEveryMigration(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	db := open(t)
	up(t, db)
	p, err := newProvider(db)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.DownTo(ctx, 0); err != nil {
		t.Fatal(err)
	}
	if left := tables(t, db); len(left) != 0 {
		t.Errorf("after going down to version 0, tables %v are left", left)
	}
	var types int
	if err := db.QueryRowContext(ctx, `SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
		WHERE n.nspname = 'public' AND t.typtype = 'e'`).Scan(&types); err != nil {
		t.Fatal(err)
	}
	// River's migration 4 adds a value to its enum, which Postgres can't
	// remove, so its down migration leaves the type in place; migration 2's
	// down then drops it.
	if types != 0 {
		t.Errorf("after going down to version 0, %d enum type(s) are left", types)
	}
	if len(up(t, db)) != len(migrationFiles(t)) {
		t.Error("going up again didn't apply every migration")
	}
}

// Up holds goose's advisory lock while it migrates, so a second run waits
// for the first instead of interleaving with it. Here the test holds the
// lock: Up waits until its deadline and applies nothing, then succeeds once
// the lock is released.
func TestUpWaitsForTheLock(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	db := open(t)
	holder, err := db.Conn(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = holder.Close() }()
	if _, err := holder.ExecContext(ctx, "SELECT pg_advisory_lock($1)", lock.DefaultLockID); err != nil {
		t.Fatal(err)
	}

	short, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	if results, err := Up(short, db); err == nil || len(results) != 0 {
		t.Fatalf("with the lock held elsewhere, Up applied %d migrations (error %v), want it to wait", len(results), err)
	}
	if left := tables(t, db); len(left) != 0 {
		t.Fatalf("with the lock held elsewhere, tables %v were created", left)
	}

	if _, err := holder.ExecContext(ctx, "SELECT pg_advisory_unlock($1)", lock.DefaultLockID); err != nil {
		t.Fatal(err)
	}
	if got := len(up(t, db)); got != len(migrationFiles(t)) {
		t.Errorf("after the lock was released, Up applied %d migrations, want all", got)
	}
}

// The catalog's checksum: md5 of every row, ordered by id, as
// id,sku,name,price_cents lines. A change to the seed must change this on
// purpose.
const catalogChecksum = "928fbfeac2f0fa42fcceab7c0ec457b1"

func TestCatalogSeed(t *testing.T) {
	t.Parallel()
	db := open(t)
	up(t, db)
	var count, names, prices, low, high int
	var sum string
	if err := db.QueryRowContext(context.Background(), `SELECT count(*), count(DISTINCT name), count(DISTINCT price_cents),
			min(price_cents), max(price_cents),
			md5(string_agg(concat_ws(',', id, sku, name, price_cents), E'\n' ORDER BY id))
		FROM catalog_items`).Scan(&count, &names, &prices, &low, &high, &sum); err != nil {
		t.Fatal(err)
	}
	if count != 1000 || names != 1000 || prices != 1000 {
		t.Errorf("catalog has %d items, %d names and %d prices, want 1000 of each", count, names, prices)
	}
	if low < 199 || high > 9999 {
		t.Errorf("prices run from %d to %d cents, want them within 199 to 9999", low, high)
	}
	if sum != catalogChecksum {
		t.Errorf("catalog checksum = %s, want %s", sum, catalogChecksum)
	}
}

var riverFile = regexp.MustCompile(`^\d{5}_river_(\d{3})_[a-z0-9_]+\.sql$`)

// The River files must hold exactly the SQL that the River module in go.mod
// would apply, rendered as River's CLI prints it, so that bumping River
// without regenerating them fails here rather than in production.
func TestRiverMigrationsMatchRiver(t *testing.T) {
	t.Parallel()
	migrator, err := rivermigrate.New(riverpgxv5.New(nil), nil)
	if err != nil {
		t.Fatal(err)
	}
	ours := map[int]string{}
	for _, name := range migrationFiles(t) {
		if m := riverFile.FindStringSubmatch(name); m != nil {
			version, _ := strconv.Atoi(m[1])
			ours[version] = name
		}
	}
	for _, migration := range migrator.AllVersions() {
		// Version 1 is River's own version table; goose_db_version replaces it.
		if migration.Version == 1 {
			continue
		}
		name, ok := ours[migration.Version]
		if !ok {
			t.Errorf("River has migration %d (%s) and there is no file for it: add one after the last migration",
				migration.Version, migration.Name)
			continue
		}
		delete(ours, migration.Version)
		content, err := fs.ReadFile(Migrations, name)
		if err != nil {
			t.Fatal(err)
		}
		up, down, err := sections(string(content))
		if err != nil {
			t.Errorf("%s: %v", name, err)
			continue
		}
		if want := rendered(migration.Version, "up", migration.SQLUp); up != want {
			t.Errorf("%s: Up differs from River's migration %d; regenerate it with the command at its top", name, migration.Version)
		}
		if want := rendered(migration.Version, "down", migration.SQLDown); down != want {
			t.Errorf("%s: Down differs from River's migration %d; regenerate it with the command at its top", name, migration.Version)
		}
	}
	for version, name := range ours {
		t.Errorf("%s is for River migration %d, which River doesn't have", name, version)
	}
}

// rendered is what `river migrate-get --version N --up` (or --down) prints
// for the default schema: a comment naming the migration, then its SQL with
// the schema placeholder removed, so that tables go to the search path's
// schema. Trailing spaces are removed, as the repository's files have none.
func rendered(version int, direction, sql string) string {
	sql = strings.TrimSpace(strings.ReplaceAll(sql, "/* TEMPLATE: schema */", ""))
	text := fmt.Sprintf("-- River main migration %03d [%s]\n%s", version, direction, sql)
	lines := strings.Split(text, "\n")
	for i, line := range lines {
		lines[i] = strings.TrimRight(line, " \t")
	}
	return strings.Join(lines, "\n")
}

// sections returns the text between StatementBegin and StatementEnd in the
// file's Up and Down parts.
func sections(file string) (up, down string, err error) {
	block := regexp.MustCompile(`(?s)-- \+goose (Up|Down)\n-- \+goose StatementBegin\n(.*?)\n-- \+goose StatementEnd\n`)
	found := map[string]string{}
	for _, m := range block.FindAllStringSubmatch(file, -1) {
		found[m[1]] = m[2]
	}
	if len(found) != 2 {
		return "", "", fmt.Errorf("want one Up and one Down block, each between StatementBegin and StatementEnd")
	}
	return found["Up"], found["Down"], nil
}

// An order is completed with its charge, or pending without one: the
// database refuses anything in between.
func TestAChargeIsSetExactlyWhenTheOrderIsCompleted(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	db := open(t)
	up(t, db)
	insert := func(status, completedAt, chargeID string) error {
		_, err := db.ExecContext(ctx, `INSERT INTO orders (idempotency_key, request_hash, item_id, quantity, amount_cents, status, completed_at, charge_id)
			VALUES (gen_random_uuid()::text, sha256('x'), 1, 1, 100, $1, `+completedAt+`, `+chargeID+`)`, status)
		return err
	}
	for _, tt := range []struct {
		status, completedAt, chargeID string
		ok                            bool
	}{
		{"pending", "NULL", "NULL", true},
		{"completed", "now()", "'ch-1'", true},
		{"completed", "now()", "NULL", false},
		{"pending", "NULL", "'ch-1'", false},
	} {
		err := insert(tt.status, tt.completedAt, tt.chargeID)
		if (err == nil) != tt.ok {
			t.Errorf("status %s, charge %s: error %v, want ok=%v", tt.status, tt.chargeID, err, tt.ok)
		}
	}
}

// The exporter's role may read the tables the queue is measured from, and
// no other.
func TestTheExporterReadsOnlyTheQueuesTables(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	db := open(t)
	up(t, db)
	for table, want := range map[string]bool{"orders": true, "river_job": true, "catalog_items": false, "river_queue": false} {
		var got bool
		if err := db.QueryRowContext(ctx, "SELECT has_table_privilege('cnpg_metrics_exporter', $1, 'SELECT')", table).Scan(&got); err != nil {
			t.Fatal(err)
		}
		if got != want {
			t.Errorf("cnpg_metrics_exporter can read %s: %v, want %v", table, got, want)
		}
	}
}
