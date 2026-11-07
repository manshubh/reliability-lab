// Package pgtest runs Postgres for tests: one Docker container per test
// package, and a database of its own for every test.
//
// The container runs the image that platform/data/orders-db.yaml gives the
// cluster, read from that file, so the tests always run on the very build of
// Postgres that the services meet in the cluster, and bumping the cluster's
// image moves the tests with it.
//
// Each test's database is a copy of a template, which is prepared once per
// package (migrated, for example), so tests can't see each other's rows and
// can run in parallel. Every database is owned by an ordinary role, as the
// services' databases are, so a migration that would need a superuser fails
// here first.
//
// The tests need Docker. Without it they fail, and say why, rather than skip:
// a skipped test passes in silence, and the database code would go untested.
//
// testcontainers-go also starts Ryuk, its reaper, which removes the containers
// of a test binary that dies before cleaning up. Its image is set inside
// testcontainers-go (testcontainers/ryuk:0.14.0 at v0.44.0) and can't be
// pinned by digest from here; it moves with the module's version in go.mod.
package pgtest

import (
	"bufio"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/network"
	"github.com/testcontainers/testcontainers-go"
	"github.com/testcontainers/testcontainers-go/wait"
)

// The cluster's manifest, relative to the repository root, and the line in it
// that names the image.
const manifest = "platform/data/orders-db.yaml"

var imageLine = regexp.MustCompile(`^\s*imageName:\s*(\S+)\s*$`)

// owner is the role that owns every test database: not a superuser, like the
// orders role the operator creates in the cluster.
const owner = "app"

// exporter is the role CloudNativePG's metrics exporter runs its queries as,
// created by the operator in every cluster: a member of pg_monitor. It
// exists here too, so that a migration granting it access runs as it does in
// the cluster, and tests can run the exporter's queries as it. In the
// cluster it has no password, since it logs in over the pod's local socket;
// here it has the tests' password, to log in like the owner.
const exporter = "cnpg_metrics_exporter"

const templateName = "pgtest_template"

// The image is CloudNativePG's, which has no entrypoint script: the operator
// sets Postgres up itself. So the command does what an entrypoint would. On
// the first start, initdb creates the data directory, with the superuser's
// password from the environment, and the cluster's encoding and locale
// (UTF8, C). Clients outside the container log in with a password, over
// SCRAM, as in the cluster. A later start (after Stop) finds the data
// directory and keeps it.
//
// --no-sync and fsync=off: Postgres no longer waits for the disk. That only
// risks data if the machine itself crashes, and a test database is thrown
// away anyway; transactions, locks and constraints behave exactly the same.
const script = `set -e
if [ ! -s /tmp/pg/PG_VERSION ]; then
	printf '%s\n' "$PGTEST_PASSWORD" >/tmp/pwfile
	initdb --no-sync --encoding UTF8 --locale C --username postgres \
		--auth-local trust --auth-host scram-sha-256 --pwfile /tmp/pwfile -D /tmp/pg >/dev/null
	rm /tmp/pwfile
	echo 'host all all all scram-sha-256' >>/tmp/pg/pg_hba.conf
fi
exec postgres -D /tmp/pg -c listen_addresses='*' -c fsync=off`

// How long Start waits for Postgres, once its image is on the machine (a
// first pull isn't counted). It is ready in under a second on a laptop.
const readyTimeout = time.Minute

// A PrepareFunc sets up the template database at url, for example by
// applying migrations. It must close its connections before it returns: a
// database can't be copied while someone is connected to it.
type PrepareFunc func(ctx context.Context, url string) error

// Server is one Postgres container.
type Server struct {
	container *testcontainers.DockerContainer
	// admin connects as the superuser, to create and drop databases.
	admin    *pgxpool.Pool
	host     string
	port     string
	password string
	// template is the database every new one copies: the prepared one, or
	// Postgres's own template1 when nothing was prepared.
	template  string
	databases atomic.Int64
}

// Run is a TestMain for a package whose tests share one server. It starts
// the server, prepares the template with prepare (nil for empty databases),
// stores the server in *server, runs the tests and removes the container. It
// returns the exit code for os.Exit. If the server can't start, Run prints
// why and returns 1 without running any test.
func Run(m *testing.M, server **Server, prepare PrepareFunc) int {
	s, err := Start(context.Background(), prepare)
	if err != nil {
		fmt.Fprintf(os.Stderr, "pgtest: %v\n", err)
		return 1
	}
	*server = s
	code := m.Run()
	if err := s.Close(); err != nil {
		fmt.Fprintf(os.Stderr, "pgtest: %v\n", err)
	}
	return code
}

// Start starts a Postgres container and, if prepare isn't nil, prepares the
// template database with it.
func Start(ctx context.Context, prepare PrepareFunc) (_ *Server, err error) {
	image, err := clusterImage()
	if err != nil {
		return nil, err
	}
	s := &Server{password: rand.Text(), template: "template1"}
	// The host port is chosen here and kept, rather than left to Docker:
	// Docker picks a new one each time a container starts, and a test that
	// stops the database and starts it again must find it where it was.
	// Between choosing a free port and Docker binding it, another container
	// can take it, since test packages start theirs in parallel, so a start
	// that finds its port taken is tried again with another.
	for attempt := 1; ; attempt++ {
		if s.port, err = freePort(ctx); err != nil {
			return nil, err
		}
		s.container, err = s.run(ctx, image)
		if err == nil || attempt == portAttempts || !strings.Contains(err.Error(), "address already in use") {
			break
		}
		_ = testcontainers.TerminateContainer(s.container)
	}
	defer func() {
		if err != nil {
			_ = testcontainers.TerminateContainer(s.container)
		}
	}()
	if err != nil {
		return nil, fmt.Errorf("start Postgres in Docker (the tests need a Docker that answers): %w", err)
	}
	if s.host, err = s.container.Host(ctx); err != nil {
		return nil, fmt.Errorf("find the container's host: %w", err)
	}
	if s.admin, err = pgxpool.New(ctx, s.url("postgres", "postgres")); err != nil {
		return nil, err
	}
	defer func() {
		if err != nil {
			s.admin.Close()
		}
	}()
	// The password is only random characters (crypto/rand.Text), so it can
	// go into the statement as it is.
	if _, err = s.admin.Exec(ctx, fmt.Sprintf("CREATE ROLE %s LOGIN PASSWORD '%s'", owner, s.password)); err != nil {
		return nil, fmt.Errorf("create role %s: %w", owner, err)
	}
	if _, err = s.admin.Exec(ctx, fmt.Sprintf("CREATE ROLE %s LOGIN PASSWORD '%s' IN ROLE pg_monitor", exporter, s.password)); err != nil {
		return nil, fmt.Errorf("create role %s: %w", exporter, err)
	}
	if prepare != nil {
		if err = s.prepareTemplate(ctx, prepare); err != nil {
			return nil, err
		}
	}
	return s, nil
}

// How many ports Start tries before it gives up.
const portAttempts = 3

// run starts the container, publishing Postgres on s.port.
func (s *Server) run(ctx context.Context, image string) (*testcontainers.DockerContainer, error) {
	return testcontainers.Run(ctx, image,
		testcontainers.WithCmd("bash", "-c", script),
		testcontainers.WithEnv(map[string]string{"PGTEST_PASSWORD": s.password}),
		testcontainers.WithExposedPorts("5432/tcp"),
		testcontainers.WithHostConfigModifier(func(hc *container.HostConfig) {
			hc.PortBindings = network.PortMap{
				network.MustParsePort("5432/tcp"): {{HostPort: s.port}},
			}
		}),
		// SIGINT is Postgres's fast shutdown: it ends every session and
		// stops at once. Docker's default, SIGTERM, would wait for the
		// clients to disconnect, which a test's pool never does.
		testcontainers.WithConfigModifier(func(c *container.Config) { c.StopSignal = "SIGINT" }),
		testcontainers.WithWaitStrategy(
			wait.ForLog("database system is ready to accept connections").WithStartupTimeout(readyTimeout)),
	)
}

func (s *Server) prepareTemplate(ctx context.Context, prepare PrepareFunc) error {
	if _, err := s.admin.Exec(ctx, "CREATE DATABASE "+templateName+" OWNER "+owner); err != nil {
		return fmt.Errorf("create the template database: %w", err)
	}
	if err := prepare(ctx, s.url(owner, templateName)); err != nil {
		return fmt.Errorf("prepare the template database: %w", err)
	}
	// From now on it is only ever copied: no test can connect to it and
	// change what the next test gets.
	if _, err := s.admin.Exec(ctx, "ALTER DATABASE "+templateName+" WITH IS_TEMPLATE true ALLOW_CONNECTIONS false"); err != nil {
		return fmt.Errorf("seal the template database: %w", err)
	}
	s.template = templateName
	return nil
}

// NewDatabase creates a database for t, a copy of the template, and returns
// its URL. The database is dropped when t ends.
func (s *Server) NewDatabase(t testing.TB) string {
	t.Helper()
	name := "test_" + strconv.FormatInt(s.databases.Add(1), 10)
	ctx := context.Background()
	if _, err := s.admin.Exec(ctx, fmt.Sprintf("CREATE DATABASE %s OWNER %s TEMPLATE %s",
		name, owner, s.template)); err != nil {
		t.Fatalf("create database %s: %v", name, err)
	}
	t.Cleanup(func() {
		// FORCE ends any session the test left open.
		if _, err := s.admin.Exec(ctx, "DROP DATABASE "+name+" WITH (FORCE)"); err != nil {
			t.Errorf("drop database %s: %v", name, err)
		}
	})
	return s.url(owner, name)
}

// AsExporter returns the URL of the database at databaseURL (from
// NewDatabase), for logging in as the metrics exporter's role rather than as
// the database's owner.
func (s *Server) AsExporter(databaseURL string) (string, error) {
	u, err := url.Parse(databaseURL)
	if err != nil {
		return "", err
	}
	u.User = url.UserPassword(exporter, s.password)
	return u.String(), nil
}

// Stop stops Postgres, as an outage would: every connection is closed and new
// ones are refused. The data stays, for Start.
func (s *Server) Stop(ctx context.Context) error {
	timeout := 10 * time.Second
	return s.container.Stop(ctx, &timeout)
}

// Start starts Postgres again after Stop, at the same address and with the
// same databases, and returns once it accepts connections.
func (s *Server) Start(ctx context.Context) error {
	if err := s.container.Start(ctx); err != nil {
		return err
	}
	// The container's log still holds the first start's "ready" line, so
	// the wait strategy can't tell when this start is done. A connection can.
	ctx, cancel := context.WithTimeout(ctx, readyTimeout)
	defer cancel()
	for {
		err := s.admin.Ping(ctx)
		if err == nil {
			return nil
		}
		if ctx.Err() != nil {
			return fmt.Errorf("no connection to Postgres after a restart: %w", err)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// Close removes the container.
func (s *Server) Close() error {
	s.admin.Close()
	return testcontainers.TerminateContainer(s.container)
}

func (s *Server) url(user, database string) string {
	u := url.URL{
		Scheme: "postgres",
		User:   url.UserPassword(user, s.password),
		Host:   net.JoinHostPort(s.host, s.port),
		Path:   "/" + database,
		// The cluster's connections use TLS; the tests' don't, since the
		// container has no certificate.
		RawQuery: "sslmode=disable",
	}
	return u.String()
}

// freePort returns a port that nothing listens on now.
func freePort(ctx context.Context) (string, error) {
	var lc net.ListenConfig
	ln, err := lc.Listen(ctx, "tcp", ":0")
	if err != nil {
		return "", fmt.Errorf("find a free port: %w", err)
	}
	defer func() { _ = ln.Close() }()
	_, port, err := net.SplitHostPort(ln.Addr().String())
	return port, err
}

// clusterImage reads the image from the cluster's manifest, found by walking
// up from the working directory: go test runs each package in its own
// directory, somewhere below the repository root.
func clusterImage() (string, error) {
	dir, err := os.Getwd()
	if err != nil {
		return "", err
	}
	for {
		path := filepath.Join(dir, manifest)
		if _, err := os.Stat(path); err == nil {
			return imageFrom(path)
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return "", fmt.Errorf("can't find %s in any directory above the tests, so can't tell which Postgres image the cluster runs", manifest)
		}
		dir = parent
	}
}

// imageFrom returns the image named by the one imageName line in path.
func imageFrom(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer func() { _ = f.Close() }()
	var images []string
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		if m := imageLine.FindStringSubmatch(scanner.Text()); m != nil {
			images = append(images, m[1])
		}
	}
	if err := scanner.Err(); err != nil {
		return "", err
	}
	switch len(images) {
	case 1:
		return images[0], nil
	case 0:
		return "", fmt.Errorf("%s has no imageName line, so can't tell which Postgres image the cluster runs", path)
	default:
		return "", errors.New(path + " has more than one imageName line, so can't tell which Postgres image the cluster runs")
	}
}
