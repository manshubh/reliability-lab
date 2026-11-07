package telemetry

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
)

func TestClientMetricsCountEveryCallByPeerAndCode(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/busy":
			w.WriteHeader(http.StatusServiceUnavailable)
		case "/slow":
			<-r.Context().Done()
		}
	}))
	defer server.Close()
	// A port nothing listens on: the call is refused.
	var lc net.ListenConfig
	ln, err := lc.Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	refused := "http://" + ln.Addr().String()
	_ = ln.Close()

	reg := prometheus.NewRegistry()
	m := NewClientMetrics(reg)
	client := &http.Client{Transport: m.RoundTripper("peer-a", http.DefaultTransport)}
	call := func(method, url string, timeout time.Duration) {
		ctx, cancel := context.WithTimeout(context.Background(), timeout)
		defer cancel()
		req, err := http.NewRequestWithContext(ctx, method, url, nil)
		if err != nil {
			t.Fatal(err)
		}
		resp, err := client.Do(req)
		if err == nil {
			_ = resp.Body.Close()
		}
	}
	call(http.MethodGet, server.URL+"/ok", time.Second)
	call(http.MethodPost, server.URL+"/busy", time.Second)
	call(http.MethodGet, server.URL+"/slow", 50*time.Millisecond)
	call(http.MethodGet, refused, time.Second)

	for _, want := range []struct{ method, code string }{
		{"GET", "200"}, {"POST", "503"}, {"GET", "timeout"}, {"GET", "error"},
	} {
		if got := testutil.ToFloat64(m.requests.WithLabelValues("peer-a", want.method, want.code)); got != 1 {
			t.Errorf(`http_client_requests_total{peer="peer-a",method=%q,code=%q} = %v, want 1`, want.method, want.code, got)
		}
	}
	if n := testutil.CollectAndCount(m.requests); n != 4 {
		t.Errorf("counter has %d series, want 4: the path must never become a label", n)
	}
	if n := testutil.CollectAndCount(m.duration); n != 4 {
		t.Errorf("histogram has %d series, want 4", n)
	}
}

func TestClientCode(t *testing.T) {
	timeout := &net.OpError{Op: "dial", Err: timeoutError{}}
	for _, tt := range []struct {
		err  error
		want string
	}{
		{context.DeadlineExceeded, "timeout"},
		{timeout, "timeout"},
		{context.Canceled, "error"},
		{errors.New("connection reset by peer"), "error"},
	} {
		if got := clientCode(nil, tt.err); got != tt.want {
			t.Errorf("clientCode(%v) = %s, want %s", tt.err, got, tt.want)
		}
	}
}

type timeoutError struct{}

func (timeoutError) Error() string   { return "i/o timeout" }
func (timeoutError) Timeout() bool   { return true }
func (timeoutError) Temporary() bool { return true }
