// Command migrate brings the orders database's schema up to date, then
// exits: it applies the migrations in internal/schema that the database
// doesn't have yet, logs a line for each, and changes nothing when the
// schema is current. `make up` runs it as the Kubernetes Job migrate before
// it deploys the services, so they never start against an older schema
// than they were built for.
//
// Settings: DATABASE_URL (required; libpq's PG* variables, such as
// PGSSLMODE, fill in what the URL leaves out), DATABASE_WAIT (1m) and
// LOG_LEVEL (info).
//
// It exits 0 once the schema is up to date, and 1 when it couldn't get it
// there.
package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"path"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"github.com/pressly/goose/v3"

	"reliability-lab/app/internal/config"
	"reliability-lab/app/internal/schema"
	"reliability-lab/app/internal/telemetry"
)

const service = "migrate"

func main() {
	os.Exit(run())
}

func run() int {
	// Every setting is read before any is checked, so a bad Job spec is
	// reported in full by the first failure.
	env := config.New()
	level := telemetry.LogLevel(env)
	settings := loadSettings(env)

	version, _ := telemetry.BuildInfo()
	log := telemetry.NewLogger(os.Stdout, level, service, version)
	if err := env.Err(); err != nil {
		log.Error("invalid configuration", "problems", strings.Split(err.Error(), "\n"))
		return 1
	}

	// The kubelet sends SIGTERM when the Job's deadline passes or the Job
	// is deleted. Cancelling ends the current migration's transaction, which
	// Postgres rolls back, so no migration is ever left half applied.
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	db := stdlib.OpenDB(*settings.conn)
	defer func() { _ = db.Close() }()
	if err := waitForDatabase(ctx, log, db, settings.wait); err != nil {
		log.Error("the database isn't reachable", "error", err.Error())
		return 1
	}
	if err := migrate(ctx, log, db); err != nil {
		return 1
	}
	return 0
}

type settings struct {
	conn *pgx.ConnConfig
	wait time.Duration
}

func loadSettings(env *config.Loader) settings {
	s := settings{
		conn: parseURL(env, env.RequiredString("DATABASE_URL")),
		wait: env.Duration("DATABASE_WAIT", time.Minute),
	}
	if s.wait <= 0 {
		env.Invalid("DATABASE_WAIT", "must be positive")
	}
	return s
}

// migrate applies what is pending and logs a line per migration, then the
// version the schema is at. It logs its own errors.
func migrate(ctx context.Context, log *slog.Logger, db *sql.DB) error {
	start := time.Now()
	results, err := schema.Up(ctx, db)
	var partial *goose.PartialError
	if errors.As(err, &partial) {
		results = partial.Applied
	}
	for _, r := range results {
		log.Info("applied migration", "migration", path.Base(r.Source.Path), "seconds", r.Duration.Seconds())
	}
	if err != nil {
		attrs := []any{"error", err.Error()}
		if partial != nil && partial.Failed != nil {
			attrs = append(attrs, "migration", path.Base(partial.Failed.Source.Path))
		}
		log.Error("migration failed; it was rolled back, and those before it stay applied", attrs...)
		return err
	}
	current, err := schema.Version(ctx, db)
	if err != nil {
		log.Error("couldn't read the schema's version", "error", err.Error())
		return err
	}
	log.Info("schema up to date", "schema_version", current, "applied", len(results),
		"seconds", time.Since(start).Seconds())
	return nil
}

// parseURL reads the connection settings, reporting a problem through env.
// The URL is only parsed here, not dialled.
func parseURL(env *config.Loader, url string) *pgx.ConnConfig {
	if url == "" {
		return nil
	}
	c, err := pgx.ParseConfig(url)
	if err != nil {
		env.Invalid("DATABASE_URL", parseProblem(err))
		return nil
	}
	return c
}

// parseProblem is pgx's reason for rejecting a connection string, without
// the string itself, which pgx quotes in its message: the string holds the
// password, and pgx hides it only on a best-effort basis.
func parseProblem(err error) string {
	if _, reason, ok := strings.Cut(err.Error(), "`: "); ok {
		return reason
	}
	return "isn't a connection string pgx can parse"
}

// waitForDatabase pings db until it answers, for up to wait. The Job may
// start while the database does: a new cluster's primary, or a failover,
// which stopped writes for 2.5 to 3 s when measured.
func waitForDatabase(ctx context.Context, log *slog.Logger, db *sql.DB, wait time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, wait)
	defer cancel()
	for attempt := 1; ; attempt++ {
		// Each attempt is bounded too, so a connection that hangs (an
		// unreachable address, say) can't use up the whole wait on its own.
		ping, cancelPing := context.WithTimeout(ctx, 5*time.Second)
		err := db.PingContext(ping)
		cancelPing()
		if err == nil {
			return nil
		}
		if attempt == 1 {
			log.Warn("the database doesn't answer yet; retrying every second", "error", err.Error(),
				"for", wait.String())
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("no answer within %s: %w", wait, err)
		case <-time.After(time.Second):
		}
	}
}
