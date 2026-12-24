package githubread

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

const testKey = "01234567890123456789012345678901"

func TestParseCanonicalRequests(t *testing.T) {
	cases := []struct {
		body string
		want string
	}{
		{`{"operation":"pull_request_list","repository":"posthog/posthog"}`, `{"operation":"pull_request_list","repository":"posthog/posthog","state":"all","page":1,"per_page":30}`},
		{`{"operation":"pull_request_get","repository":"posthog/posthog","pull_number":7}`, `{"operation":"pull_request_get","repository":"posthog/posthog","pull_number":7}`},
	}
	for _, test := range cases {
		request, err := Parse([]byte(test.body))
		if err != nil {
			t.Fatal(err)
		}
		got, err := json.Marshal(request)
		if err != nil || string(got) != test.want {
			t.Fatalf("got %s, err %v", got, err)
		}
	}
}

func TestParseRejectsAmbiguousOrUnsupportedRequests(t *testing.T) {
	cases := []string{
		`null`, `[]`, `{"operation":"pull_request_list","repository":"PostHog/posthog"}`,
		`{"operation":"pull_request_get","repository":"a/b","pull_number":0}`,
		`{"operation":"pull_request_list","repository":"a/b","page":101}`,
		`{"operation":"pull_request_list","repository":"a/b","extra":1}`,
		`{"operation":"pull_request_list","repository":"a/b","repository":"x/y"}`,
		`{"operation":"search","repository":"a/b"}`,
		`{"operation":"pull_request_get","repository":"a/b","pull_number":1,"state":"all"}`,
		`{"operation":"pull_request_list","repository":"a/b","state":null}`,
	}
	for _, body := range cases {
		if _, err := Parse([]byte(body)); !errors.Is(err, ErrInvalidRequest) {
			t.Errorf("Parse(%s) error = %v", body, err)
		}
	}
	if _, err := Parse([]byte(`{"operation":"pull_request_list","repository":"a/b"}` + strings.Repeat(" ", 4096))); !errors.Is(err, ErrInvalidRequest) {
		t.Fatalf("oversized request error = %v", err)
	}
}

func TestReadSignsExactRequestAndValidatesResponse(t *testing.T) {
	var seenBody []byte
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenBody, _ = io.ReadAll(r.Body)
		if r.Method != http.MethodPost || r.URL.Path != "/api/projects/42/internal/agent_egress/runs/123e4567-e89b-12d3-a456-426614174000/executions/123e4567-e89b-12d3-a456-426614174001/github_read/" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL)
		}
		if r.Header.Get("Cookie") != "" || r.Header.Get("X-Forwarded-For") != "" {
			t.Errorf("forwarded ambient header")
		}
		verifyToken(t, r.Header.Get("Authorization"), seenBody)
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"repository":"posthog/posthog","operation":"pull_request_list","credential_version":"123e4567-e89b-12d3-a456-426614174002","items":[{"number":4}],"incomplete":false}`)
	}))
	defer server.Close()
	client := testClient(t, server, testKey)
	request, err := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
	if err != nil {
		t.Fatal(err)
	}
	result, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request)
	if err != nil {
		t.Fatal(err)
	}
	if result.CredentialVersion != "123e4567-e89b-12d3-a456-426614174002" || string(result.Raw) == "" || len(result.Raw) > maxResponseBytes {
		t.Fatalf("unexpected result %#v", result)
	}
	if string(seenBody) != `{"operation":"pull_request_list","repository":"posthog/posthog","state":"all","page":1,"per_page":30}` {
		t.Fatalf("unexpected body: %s", seenBody)
	}
}

func TestReadRejectsResponseMismatchAndUnknownFields(t *testing.T) {
	for _, response := range []string{
		`{"repository":"other/repo","operation":"pull_request_get","credential_version":"123e4567-e89b-12d3-a456-426614174002","items":[],"incomplete":false}`,
		`{"repository":"posthog/posthog","operation":"pull_request_get","credential_version":"123e4567-e89b-12d3-a456-426614174002","items":[],"incomplete":false,"token":"secret"}`,
	} {
		server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, response) }))
		client := testClient(t, server, testKey)
		request, _ := Parse([]byte(`{"operation":"pull_request_get","repository":"posthog/posthog","pull_number":3}`))
		if _, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request); !errors.Is(err, ErrUnavailable) {
			t.Errorf("Read error = %v", err)
		}
		server.Close()
	}
}

func TestReadBoundsRedirectResponseAndAuthorization(t *testing.T) {
	t.Run("redirect", func(t *testing.T) {
		server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, "/other", http.StatusFound)
		}))
		defer server.Close()
		client := testClient(t, server, testKey)
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		if _, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request); !errors.Is(err, ErrUnavailable) {
			t.Fatalf("Read error = %v", err)
		}
	})
	t.Run("large body", func(t *testing.T) {
		server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			io.WriteString(w, strings.Repeat("x", maxResponseBytes+1))
		}))
		defer server.Close()
		client := testClient(t, server, testKey)
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		if _, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request); !errors.Is(err, ErrUnavailable) {
			t.Fatalf("Read error = %v", err)
		}
	})
	t.Run("expired lease", func(t *testing.T) {
		client := &Client{timeout: time.Second}
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		if _, err := client.Read(context.Background(), testAuthorization(time.Now().Add(-time.Second)), request); !errors.Is(err, ErrDenied) {
			t.Fatalf("Read error = %v", err)
		}
	})
	t.Run("timeout and cancellation", func(t *testing.T) {
		started := make(chan struct{}, 2)
		gate := make(chan struct{}, 2)
		server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			started <- struct{}{}
			<-gate
			io.WriteString(w, `{"repository":"posthog/posthog","operation":"pull_request_list","credential_version":"123e4567-e89b-12d3-a456-426614174002","items":[],"incomplete":false}`)
		}))
		defer func() {
			close(gate)
			server.Close()
		}()
		transport := server.Client().Transport.(*http.Transport).Clone()
		transport.Proxy = nil
		client, err := New(Config{BaseURL: server.URL, Region: "us", SigningKey: testKey, Timeout: 40 * time.Millisecond,
			HTTPClient: &http.Client{Transport: transport}})
		if err != nil {
			t.Fatal(err)
		}
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		if _, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request); !errors.Is(err, ErrUnavailable) || !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("timeout error = %v", err)
		}
		<-started
		gate <- struct{}{}
		ctx, cancel := context.WithCancel(context.Background())
		finished := make(chan error, 1)
		go func() {
			_, err := client.Read(ctx, testAuthorization(time.Now().Add(time.Minute)), request)
			finished <- err
		}()
		<-started
		cancel()
		gate <- struct{}{}
		if err := <-finished; !errors.Is(err, ErrUnavailable) || !errors.Is(err, context.Canceled) {
			t.Fatalf("cancellation error = %v", err)
		}
	})
	t.Run("mid-body cancellation", func(t *testing.T) {
		bodyStarted := make(chan struct{})
		server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			w.Header().Set("Content-Length", "100")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "{")
			w.(http.Flusher).Flush()
			close(bodyStarted)
			<-r.Context().Done()
		}))
		defer server.Close()
		client := testClient(t, server, testKey)
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		ctx, cancel := context.WithCancel(context.Background())
		finished := make(chan error, 1)
		go func() {
			_, err := client.Read(ctx, testAuthorization(time.Now().Add(time.Minute)), request)
			finished <- err
		}()
		<-bodyStarted
		cancel()
		if err := <-finished; !errors.Is(err, ErrUnavailable) || !errors.Is(err, context.Canceled) {
			t.Fatalf("body cancellation error = %v", err)
		}
	})
}

func TestNewRejectsUnsafeConfigAndResponseErrorsAreBounded(t *testing.T) {
	for _, base := range []string{"http://example.com", "https://user@example.com", "https://example.com/path", "https://example.com/?x=1"} {
		if _, err := New(Config{BaseURL: base, Region: "us", SigningKey: testKey, Timeout: time.Second, HTTPClient: &http.Client{Transport: &http.Transport{}}}); err == nil {
			t.Errorf("accepted %s", base)
		}
	}
	for _, key := range []string{"short", testKey + ",", "," + testKey} {
		if _, err := New(Config{BaseURL: "https://example.com", Region: "us", SigningKey: key, Timeout: time.Second, HTTPClient: &http.Client{Transport: &http.Transport{}}}); err == nil {
			t.Errorf("accepted key list %q", key)
		}
	}
	if _, err := New(Config{BaseURL: "https://example.com", Region: "us", SigningKey: testKey, Timeout: time.Second,
		HTTPClient: &http.Client{Transport: &http.Transport{TLSClientConfig: &tls.Config{InsecureSkipVerify: true}}}}); err == nil {
		t.Fatal("accepted transport with disabled certificate verification")
	}
	cases := []struct {
		status int
		code   string
		cause  error
	}{
		{400, "invalid_request", ErrInvalidRequest}, {403, "denied", ErrDenied}, {404, "denied", ErrDenied},
		{429, "rate_limited", ErrUnavailable}, {502, "upstream_unavailable", ErrUnavailable},
		{503, "unavailable", ErrUnavailable}, {504, "timeout", ErrUnavailable},
	}
	for _, test := range cases {
		response := &http.Response{StatusCode: test.status}
		if test.status == 429 {
			response.Header = http.Header{"Retry-After": []string{"99999"}}
		}
		failure, ok := responseError(context.Background(), response).(*Error)
		if !ok || failure.Status != test.status || failure.Code != test.code || !errors.Is(failure, test.cause) {
			t.Errorf("unexpected controlled error %#v", responseError(context.Background(), response))
		}
		if test.status == 429 && failure.RetryAfter != 3600 {
			t.Errorf("retry-after = %d", failure.RetryAfter)
		}
	}
}

func TestErrorResponsesDrainSafely(t *testing.T) {
	t.Run("small 429 reuses TLS connection without exposing body", func(t *testing.T) {
		var connections atomic.Int32
		server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			w.Header().Set("Retry-After", "1")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, "private upstream response")
		}))
		server.EnableHTTP2 = false
		server.Config.ConnState = func(_ net.Conn, state http.ConnState) {
			if state == http.StateNew {
				connections.Add(1)
			}
		}
		server.StartTLS()
		defer server.Close()
		client := testClient(t, server, testKey)
		request, _ := Parse([]byte(`{"operation":"pull_request_list","repository":"posthog/posthog"}`))
		for i := 0; i < 2; i++ {
			_, err := client.Read(context.Background(), testAuthorization(time.Now().Add(time.Minute)), request)
			var controlled *Error
			if !errors.As(err, &controlled) || controlled.Status != http.StatusTooManyRequests || controlled.RetryAfter != 1 {
				t.Fatalf("unexpected rate-limit error: %v", err)
			}
			if strings.Contains(err.Error(), "private upstream response") {
				t.Fatalf("upstream body escaped in error: %v", err)
			}
		}
		if got := connections.Load(); got != 1 {
			t.Fatalf("small error bodies opened %d TLS connections, want 1", got)
		}
	})
	t.Run("large error body drain is capped", func(t *testing.T) {
		body := &countingBody{remaining: maxErrorBodyBytes * 100}
		failure := responseError(context.Background(), &http.Response{StatusCode: http.StatusServiceUnavailable, Body: body})
		if !errors.Is(failure, ErrUnavailable) || body.read != maxErrorBodyBytes+1 {
			t.Fatalf("drain read %d bytes; error = %v", body.read, failure)
		}
	})
	t.Run("slow error body drain stops on cancellation", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		body := &cancelBody{ctx: ctx, started: make(chan struct{})}
		finished := make(chan error, 1)
		go func() {
			finished <- responseError(ctx, &http.Response{StatusCode: http.StatusServiceUnavailable, Body: body})
		}()
		<-body.started
		cancel()
		if err := <-finished; !errors.Is(err, ErrUnavailable) || !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled error drain returned %v", err)
		}
	})
}

type countingBody struct {
	remaining int
	read      int
}

func (b *countingBody) Read(buffer []byte) (int, error) {
	if b.remaining == 0 {
		return 0, io.EOF
	}
	n := len(buffer)
	if n > b.remaining {
		n = b.remaining
	}
	b.remaining -= n
	b.read += n
	return n, nil
}

func (b *countingBody) Close() error { return nil }

type cancelBody struct {
	ctx     context.Context
	started chan struct{}
}

func (b *cancelBody) Read([]byte) (int, error) {
	close(b.started)
	<-b.ctx.Done()
	return 0, b.ctx.Err()
}

func (b *cancelBody) Close() error { return nil }

func testClient(t *testing.T, server *httptest.Server, key string) *Client {
	t.Helper()
	transport := server.Client().Transport.(*http.Transport).Clone()
	transport.Proxy = nil
	client, err := New(Config{BaseURL: server.URL, Region: "us", SigningKey: key, Timeout: 2 * time.Second,
		HTTPClient: &http.Client{Transport: transport}})
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func testAuthorization(expiry time.Time) identity.Authorization {
	return identity.Authorization{Registration: identity.Registration{RunID: "123e4567-e89b-12d3-a456-426614174000", TeamID: 42,
		ExecutionID: "123e4567-e89b-12d3-a456-426614174001", LeaseExpiresAt: expiry}, ExpiresAt: expiry}
}

func verifyToken(t *testing.T, value string, body []byte) {
	t.Helper()
	if !strings.HasPrefix(value, "Bearer ") {
		t.Fatal("missing bearer token")
	}
	claims := jwt.MapClaims{}
	token, err := jwt.ParseWithClaims(strings.TrimPrefix(value, "Bearer "), claims, func(token *jwt.Token) (any, error) {
		if token.Method != jwt.SigningMethodHS256 {
			return nil, errors.New("unexpected signing method")
		}
		return []byte(testKey), nil
	}, jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}))
	if err != nil || !token.Valid {
		t.Fatalf("invalid JWT: %v", err)
	}
	digest := sha256.Sum256(body)
	expires, expOK := claims["exp"].(float64)
	issued, iatOK := claims["iat"].(float64)
	teamID, teamOK := claims["team_id"].(float64)
	if claims["aud"] != "posthog:agent_egress_github" || claims["sub"] != "123e4567-e89b-12d3-a456-426614174000" || !teamOK || teamID != 42 || claims["execution_id"] != "123e4567-e89b-12d3-a456-426614174001" || claims["region"] != "us" || claims["repository"] != "posthog/posthog" || claims["operation"] != "pull_request_list" || claims["body_sha256"] != hex.EncodeToString(digest[:]) || !expOK || !iatOK || expires-issued != 30 {
		t.Fatalf("unexpected claims %#v", claims)
	}
	alteredBody := append(append([]byte(nil), body...), ' ')
	alteredDigest := sha256.Sum256(alteredBody)
	if claims["body_sha256"] == hex.EncodeToString(alteredDigest[:]) {
		t.Fatal("JWT digest did not bind the exact request body")
	}
}
