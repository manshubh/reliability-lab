package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io/fs"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/pgtest"
	"reliability-lab/app/internal/schema"
)

var pg *pgtest.Server

func TestMain(m *testing.M) {
	os.Exit(pgtest.Run(m, &pg, nil))
}

func lookup(vars map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := vars[k]; return v, ok }
}

// logLines decodes the JSON lines the logger wrote.
func logLines(t *testing.T, buf *bytes.Buffer) []map[string]any {
	t.Helper()
	var lines []map[string]any
	for line := range strings.SplitSeq(strings.TrimSpace(buf.String()), "\n") {
		var m map[string]any
		if err := json.Unmarshal([]byte(line), &m); err != nil {
			t.Fatalf("log line %q isn't JSON: %v", line, err)
		}
		lines = append(lines, m)
	}
	return lines
}

func TestMigrateLogsEachMigrationThenNothingToDo(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	conn, err := pgx.ParseConfig(pg.NewDatabase(t))
	if err != nil {
		t.Fatal(err)
	}
	db := stdlib.OpenDB(*conn)
	t.Cleanup(func() { _ = db.Close() })
	files, err := fs.Glob(schema.Migrations, "*.sql")
	if err != nil {
		t.Fatal(err)
	}

	var buf bytes.Buffer
	if err := migrate(ctx, slog.New(slog.NewJSONHandler(&buf, nil)), db); err != nil {
		t.Fatal(err)
	}
	lines := logLines(t, &buf)
	if len(lines) != len(files)+1 {
		t.Fatalf("logged %d lines, want one per migration (%d) and a summary: %s", len(lines), len(files), buf.String())
	}
	for i, file := range files {
		if lines[i]["msg"] != "applied migration" || lines[i]["migration"] != file {
			t.Errorf("line %d = %v, want %q applied", i, lines[i], file)
		}
	}
	last := lines[len(lines)-1]
	if last["msg"] != "schema up to date" || last["applied"] != float64(len(files)) || last["schema_version"] != float64(len(files)) {
		t.Errorf("summary = %v, want every migration applied, at version %d", last, len(files))
	}

	buf.Reset()
	if err := migrate(ctx, slog.New(slog.NewJSONHandler(&buf, nil)), db); err != nil {
		t.Fatal(err)
	}
	if lines := logLines(t, &buf); len(lines) != 1 || lines[0]["applied"] != float64(0) {
		t.Errorf("a second run logged %s, want only a summary with nothing applied", buf.String())
	}
}

func TestWaitForDatabaseGivesUpAtTheDeadline(t *testing.T) {
	t.Parallel()
	// Nothing listens on port 1, so every attempt is refused at once.
	conn, err := pgx.ParseConfig("postgres://nobody:secret@127.0.0.1:1/none?sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	db := stdlib.OpenDB(*conn)
	t.Cleanup(func() { _ = db.Close() })
	var buf bytes.Buffer
	start := time.Now()
	err = waitForDatabase(context.Background(), slog.New(slog.NewJSONHandler(&buf, nil)), db, 1500*time.Millisecond)
	if took := time.Since(start); err == nil || took < time.Second || took > 4*time.Second {
		t.Errorf("waitForDatabase = %v after %s, want an error after about 1.5s", err, took)
	}
	if lines := logLines(t, &buf); len(lines) != 1 {
		t.Errorf("logged %s, want one warning, not one per attempt", buf.String())
	}
}

func TestSettingsReportEveryProblemWithoutThePassword(t *testing.T) {
	t.Parallel()
	env := config.FromLookup(lookup(map[string]string{
		"DATABASE_URL":  "postgres://orders:s3cret@orders-db-rw.app:notaport/orders",
		"DATABASE_WAIT": "-1s",
	}))
	loadSettings(env)
	err := env.Err()
	if err == nil {
		t.Fatal("Err() = nil, want the bad URL and the bad wait")
	}
	for _, want := range []string{"DATABASE_URL: invalid port", "DATABASE_WAIT: must be positive"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("Err() = %v, want it to contain %q", err, want)
		}
	}
	if strings.Contains(err.Error(), "s3cret") {
		t.Errorf("Err() = %v, which shows the password", err)
	}

	env = config.FromLookup(lookup(nil))
	loadSettings(env)
	if err := env.Err(); err == nil || !strings.Contains(err.Error(), "DATABASE_URL") {
		t.Errorf("Err() = %v, want DATABASE_URL reported missing", err)
	}
}
