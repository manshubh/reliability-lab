// Package schema is the orders database's schema: SQL migrations, built into
// the binary, and the code that applies them with goose. The migrate command
// applies them in the cluster, and the tests apply them to their own
// databases, so both run exactly the same SQL.
//
// Migrations are numbered in sequence (00001_..., 00002_...) and only ever
// added: a migration that has run anywhere is never edited, since goose
// records it as applied and would never run the new text.
//
// River, the job queue, keeps its jobs in tables of its own. River can
// create them itself, but here they are goose migrations like the rest, so
// one tool, one lock and one version table (goose_db_version) cover the
// whole schema, and the job table exists before any service starts. River's
// migration 1 is left out: it creates the table where River's own migrator
// records versions, which goose does instead.
//
// Each River file holds the SQL River's CLI prints for that migration, for
// the River version in go.mod, between StatementBegin and StatementEnd: it is
// sent as one statement, as River sends it, since goose would otherwise
// split it at every semicolon, including those inside function bodies.
// Trailing spaces are removed, as everywhere in the repository. When River
// is bumped, regenerate each file with the command at its top, at the new
// version, and add a file after the last for any migration River added.
// TestRiverMigrationsMatchRiver fails until they match what that River
// version would apply.
package schema

import (
	"context"
	"database/sql"
	"embed"
	"io/fs"

	"github.com/pressly/goose/v3"
	"github.com/pressly/goose/v3/lock"
)

//go:embed migrations/*.sql
var embedded embed.FS

// Migrations holds the SQL migrations, one file per version.
var Migrations = mustSub(embedded, "migrations")

func mustSub(fsys fs.FS, dir string) fs.FS {
	sub, err := fs.Sub(fsys, dir)
	if err != nil {
		panic(err)
	}
	return sub
}

// Up applies every pending migration to db, each in its own transaction, and
// returns what it applied, in order: nothing when the schema is up to date.
// When a migration fails, the error is a *goose.PartialError, which also
// lists the ones applied before it.
//
// It holds a Postgres advisory lock for the whole run, so two runs at once
// (two Jobs, or a Job and a test) take turns instead of interleaving: the
// second waits, retrying every 5 s for up to 5 minutes (goose's defaults),
// then finds nothing left to do.
func Up(ctx context.Context, db *sql.DB) ([]*goose.MigrationResult, error) {
	p, err := newProvider(db)
	if err != nil {
		return nil, err
	}
	return p.Up(ctx)
}

// Version returns the version of the last migration applied to db: 0 for a
// database that has none.
func Version(ctx context.Context, db *sql.DB) (int64, error) {
	p, err := newProvider(db)
	if err != nil {
		return 0, err
	}
	return p.GetDBVersion(ctx)
}

func newProvider(db *sql.DB) (*goose.Provider, error) {
	locker, err := lock.NewPostgresSessionLocker()
	if err != nil {
		return nil, err
	}
	// No logger: goose logs only in verbose mode, and then every statement,
	// River's hundreds of lines included. Callers log the results instead.
	return goose.NewProvider(goose.DialectPostgres, db, Migrations,
		goose.WithSessionLocker(locker),
		// Only the SQL files here: no Go migration registered elsewhere in
		// the binary can join in.
		goose.WithDisableGlobalRegistry(true),
	)
}
