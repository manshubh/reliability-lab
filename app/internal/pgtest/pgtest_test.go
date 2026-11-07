package pgtest

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
)

var pg *Server

func TestMain(m *testing.M) {
	os.Exit(Run(m, &pg, func(ctx context.Context, url string) error {
		conn, err := pgx.Connect(ctx, url)
		if err != nil {
			return err
		}
		defer func() { _ = conn.Close(ctx) }()
		_, err = conn.Exec(ctx, `CREATE TABLE notes (id int PRIMARY KEY, body text NOT NULL);
			INSERT INTO notes VALUES (1, 'prepared')`)
		return err
	}))
}

func connect(t *testing.T, url string) *pgx.Conn {
	t.Helper()
	conn, err := pgx.Connect(context.Background(), url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close(context.Background()) })
	return conn
}

func count(t *testing.T, conn *pgx.Conn) int {
	t.Helper()
	var n int
	if err := conn.QueryRow(context.Background(), "SELECT count(*) FROM notes").Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestEachDatabaseIsAFreshCopyOfTheTemplate(t *testing.T) {
	t.Parallel()
	first := connect(t, pg.NewDatabase(t))
	second := connect(t, pg.NewDatabase(t))
	if _, err := first.Exec(context.Background(), "INSERT INTO notes VALUES (2, 'only in the first')"); err != nil {
		t.Fatal(err)
	}
	if got := count(t, first); got != 2 {
		t.Errorf("first database has %d notes, want the prepared one plus its own", got)
	}
	if got := count(t, second); got != 1 {
		t.Errorf("second database has %d notes, want only the prepared one", got)
	}
}

func TestDatabasesBelongToAnOrdinaryRole(t *testing.T) {
	t.Parallel()
	conn := connect(t, pg.NewDatabase(t))
	var user string
	var super, owns bool
	if err := conn.QueryRow(context.Background(), `SELECT current_user, rolsuper,
			pg_get_userbyid(datdba) = current_user
		FROM pg_roles, pg_database WHERE rolname = current_user AND datname = current_database()`).
		Scan(&user, &super, &owns); err != nil {
		t.Fatal(err)
	}
	if user != owner || super || !owns {
		t.Errorf("connected as %s (superuser %v, owns the database %v), want %s, no superuser, owning it", user, super, owns, owner)
	}
}

// The exporter's role is there, as in the cluster: a member of pg_monitor,
// no superuser, and able to read no table it wasn't granted.
func TestTheExportersRoleIsThere(t *testing.T) {
	t.Parallel()
	url, err := pg.AsExporter(pg.NewDatabase(t))
	if err != nil {
		t.Fatal(err)
	}
	conn := connect(t, url)
	var user string
	var super, monitor, notes bool
	if err := conn.QueryRow(context.Background(), `SELECT current_user, rolsuper, pg_has_role('pg_monitor', 'MEMBER'),
			has_table_privilege('notes', 'SELECT')
		FROM pg_roles WHERE rolname = current_user`).Scan(&user, &super, &monitor, &notes); err != nil {
		t.Fatal(err)
	}
	if user != exporter || super || !monitor || notes {
		t.Errorf("connected as %s (superuser %v, pg_monitor %v, reads notes %v), want %s, a pg_monitor member reading no table",
			user, super, monitor, notes, exporter)
	}
}

// The server's version must be the one the image's tag names, such as 18.6
// in ghcr.io/cloudnative-pg/postgresql:18.6-202610120828-minimal-trixie@sha256:...
func TestServerRunsTheClusterImage(t *testing.T) {
	t.Parallel()
	image, err := clusterImage()
	if err != nil {
		t.Fatal(err)
	}
	_, tag, _ := strings.Cut(strings.Split(image, "@")[0], ":")
	want, _, _ := strings.Cut(tag, "-")
	var version string
	if err := connect(t, pg.NewDatabase(t)).QueryRow(context.Background(), "SHOW server_version").Scan(&version); err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(version, want+" ") && version != want {
		t.Errorf("server_version = %q, want %s, the version of the cluster's image %s", version, want, image)
	}
}

func TestStopRefusesConnectionsAndStartBringsTheDataBack(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	s, err := Start(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	url := s.NewDatabase(t)
	if _, err := connect(t, url).Exec(ctx, "CREATE TABLE kept (id int)"); err != nil {
		t.Fatal(err)
	}

	if err := s.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	if conn, err := pgx.Connect(ctx, url); err == nil {
		_ = conn.Close(ctx)
		t.Fatal("connected to a stopped server")
	}
	if err := s.Start(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := connect(t, url).Exec(ctx, "SELECT * FROM kept"); err != nil {
		t.Errorf("after a restart, at the same URL: %v", err)
	}
}

func TestImageFrom(t *testing.T) {
	dir := t.TempDir()
	write := func(content string) string {
		path := filepath.Join(dir, "cluster.yaml")
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}

	got, err := imageFrom(write("spec:\n  # a comment\n  imageName: example.org/pg:18.6@sha256:abc\n  instances: 2\n"))
	if err != nil || got != "example.org/pg:18.6@sha256:abc" {
		t.Errorf("imageFrom = %q, %v; want the imageName value", got, err)
	}
	for _, content := range []string{"spec:\n  instances: 2\n", "imageName: a\nimageName: b\n"} {
		if got, err := imageFrom(write(content)); err == nil {
			t.Errorf("imageFrom(%q) = %q, want an error", content, got)
		}
	}
}
