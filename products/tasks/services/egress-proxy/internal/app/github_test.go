package app_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/app"
	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/telemetry"
)

const githubRequest = `{"operation":"pull_request_get","repository":"example/repo","pull_number":42}`
const githubVersion = "00000000-0000-4000-8000-000000000003"

type githubFixture struct {
	*proxyFixture
	calls atomic.Int32
}

func newGitHubFixture(t *testing.T, handler func(http.ResponseWriter, *http.Request)) *githubFixture {
	t.Helper()
	f := &githubFixture{}
	f.proxyFixture = newProxyFixture(t, func(p *proxyFixture) {
		f.proxyFixture = p
		key := "synthetic-github-executor-signing-key-000000000"
		executor := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			f.calls.Add(1)
			body, err := io.ReadAll(r.Body)
			if err != nil {
				t.Error(err)
				return
			}
			token, err := jwt.Parse(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "), func(_ *jwt.Token) (any, error) {
				return []byte(key), nil
			}, jwt.WithValidMethods([]string{"HS256"}), jwt.WithAudience("posthog:agent_egress_github"))
			if err != nil {
				t.Errorf("executor authentication: %v", err)
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			claims := token.Claims.(jwt.MapClaims)
			digest := sha256.Sum256(body)
			path := fmt.Sprintf("/api/projects/%d/internal/agent_egress/runs/%s/executions/%s/github_read/", p.registration.TeamID, p.registration.RunID, p.registration.ExecutionID)
			if r.Method != http.MethodPost || r.URL.Path != path || r.URL.RawQuery != "" ||
				claims["sub"] != p.registration.RunID || claims["execution_id"] != p.registration.ExecutionID ||
				claims["team_id"] != float64(p.registration.TeamID) || claims["region"] != "test-region" ||
				claims["operation"] != "pull_request_get" || claims["repository"] != "example/repo" ||
				claims["body_sha256"] != hex.EncodeToString(digest[:]) ||
				r.Header.Get("Content-Type") != "application/json" || r.Header.Get("Cookie") != "" ||
				r.Header.Get("X-Api-Key") != "" || r.Header.Get("X-Forwarded-For") != "" {
				t.Error("executor received unbound identity, operation or caller headers")
				w.WriteHeader(http.StatusForbidden)
				return
			}
			if handler != nil {
				handler(w, r)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Set-Cookie", "synthetic-private-executor-cookie")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"repository": "example/repo", "operation": "pull_request_get", "credential_version": githubVersion,
				"items": []map[string]any{{"number": 42, "title": "Synthetic pull request"}}, "next_page": nil, "incomplete": false,
			})
		}))
		t.Cleanup(executor.Close)
		p.config.GitHubRead = &app.GitHubReadConfig{
			ExecutorURL: executor.URL, SigningKeyFile: writeTestFile(t, "github-key", []byte(key)),
			CAFile: writeTestFile(t, "github-ca.pem", pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: executor.Certificate().Raw})),
		}
	})
	return f
}

func githubHTTP(t *testing.T, ctx context.Context, client *http.Client, endpoint, token, body string) *http.Response {
	t.Helper()
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	r.Header.Set("Authorization", "Bearer "+token)
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Cookie", "synthetic-guest-cookie")
	r.Header.Set("X-Api-Key", "synthetic-guest-key")
	r.Header.Set("X-Forwarded-For", "192.0.2.1")
	response, err := client.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	return response
}

func TestGitHubReadThroughRelayUsesServiceIdentityAndAudit(t *testing.T) {
	f := newGitHubFixture(t, nil)
	relay, err := app.NewRelay(app.RelayConfig{
		ServerConfig: app.ServerConfig{RequestTimeoutSeconds: 30}, Endpoint: f.endpoint,
		CertificateFile: f.relayCert.certFile, PrivateKeyFile: f.relayCert.keyFile,
		ServerCAFile: f.ca.certFile, ClientCAFile: f.ca.certFile,
	}, telemetry.NewMetrics())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(relay.Close)
	guest := httptest.NewServer(relay)
	t.Cleanup(guest.Close)
	response := githubHTTP(t, t.Context(), guest.Client(), guest.URL+"/v1/github/read", f.capability(t, f.signer, "initial"), githubRequest)
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil || response.StatusCode != http.StatusOK || !strings.Contains(string(body), "Synthetic pull request") ||
		response.Header.Get("Cache-Control") != "no-store" || response.Header.Get("Set-Cookie") != "" || f.calls.Load() != 1 {
		t.Fatalf("read status=%d body=%s calls=%d error=%v", response.StatusCode, body, f.calls.Load(), err)
	}
	if err := f.audit.Close(t.Context()); err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(&f.auditOutput)
	for _, phase := range []string{"admission", "completion"} {
		var event telemetry.Event
		if err := decoder.Decode(&event); err != nil || event.Phase != phase || event.Operation != "pull_request_get" ||
			event.Outcome != "allowed" || event.RunID != f.registration.RunID || event.TeamID != f.registration.TeamID {
			t.Fatalf("audit: %+v error=%v", event, err)
		}
		if phase == "completion" && (event.CredentialVersion != githubVersion || event.BytesSent != int64(len(body)) || event.BytesReceived != int64(len(githubRequest))) {
			t.Fatalf("completion audit: %+v", event)
		}
	}
	if decoder.Decode(new(telemetry.Event)) != io.EOF {
		t.Fatal("unexpected extra audit event")
	}
}

func TestGitHubReadRejectsBeforeExecutor(t *testing.T) {
	f := newGitHubFixture(t, nil)
	client := f.client(t, &f.relayCert)
	token := f.capability(t, f.signer, "initial")
	for _, tc := range []struct {
		name, path, body, token string
		status                  int
	}{
		{"missing capability", "/v1/github/read", githubRequest, "", 401},
		{"query", "/v1/github/read?key=value", githubRequest, token, 400},
		{"encoded path", "/v1/github/%72ead", githubRequest, token, 400},
		{"unknown route", "/v1/github/other", githubRequest, token, 400},
		{"unknown field", "/v1/github/read", `{"operation":"pull_request_get","repository":"example/repo","pull_number":42,"token":"synthetic"}`, token, 400},
		{"unsupported operation", "/v1/github/read", `{"operation":"pull_request_search","repository":"example/repo"}`, token, 400},
		{"oversized", "/v1/github/read", strings.Repeat(" ", 4097), token, 413},
	} {
		t.Run(tc.name, func(t *testing.T) {
			response := githubHTTP(t, t.Context(), client, f.endpoint+tc.path, tc.token, tc.body)
			defer response.Body.Close()
			if response.StatusCode != tc.status || f.calls.Load() != 0 {
				t.Fatalf("status=%d calls=%d", response.StatusCode, f.calls.Load())
			}
		})
	}
}

func TestGitHubReadReportsExecutorFailures(t *testing.T) {
	for _, tc := range []struct {
		status  int
		outcome string
	}{
		{429, "rate_limited"}, {502, "upstream_unavailable"}, {504, "timeout"},
	} {
		t.Run(tc.outcome, func(t *testing.T) {
			f := newGitHubFixture(t, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Retry-After", "2")
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, `{"detail":"synthetic-private-executor-error"}`)
			})
			response := githubHTTP(t, t.Context(), f.client(t, &f.relayCert), f.endpoint+"/v1/github/read", f.capability(t, f.signer, "initial"), githubRequest)
			defer response.Body.Close()
			body, err := io.ReadAll(response.Body)
			if err != nil || response.StatusCode != tc.status || response.Header.Get("Retry-After") != "2" || strings.Contains(string(body), "synthetic-private") {
				t.Fatalf("executor error status=%d body=%s error=%v", response.StatusCode, body, err)
			}
			metrics := httptest.NewRecorder()
			f.metrics.Handler().ServeHTTP(metrics, httptest.NewRequest(http.MethodGet, "/metrics", nil))
			for _, name := range []string{"egress_requests_total", "egress_request_duration_seconds_count"} {
				if !strings.Contains(metrics.Body.String(), fmt.Sprintf(`%s{outcome="%s"} 1`, name, tc.outcome)) {
					t.Fatalf("missing %s outcome=%s", name, tc.outcome)
				}
			}
		})
	}
}

func TestGitHubReadIsDisabledWithoutConfiguration(t *testing.T) {
	f := newProxyFixture(t)
	response := githubHTTP(t, t.Context(), f.client(t, &f.relayCert), f.endpoint+"/v1/github/read", f.capability(t, f.signer, "initial"), githubRequest)
	defer response.Body.Close()
	if response.StatusCode != http.StatusNotFound {
		t.Fatalf("disabled route status=%d", response.StatusCode)
	}
}

func TestGitHubReadRequiresExecutorCA(t *testing.T) {
	f := newGitHubFixture(t, nil)
	for _, caFile := range []string{"", writeTestFile(t, "invalid-ca.pem", []byte("not a certificate"))} {
		config := f.config
		github := *config.GitHubRead
		github.CAFile = caFile
		config.GitHubRead = &github
		proxy, err := app.NewProxy(config, f.audit, f.metrics)
		if proxy != nil {
			proxy.Close()
		}
		if err == nil {
			t.Fatal("executor enabled without a valid explicit CA")
		}
	}
	if f.calls.Load() != 0 {
		t.Fatal("invalid executor trust dispatched a request")
	}
}

func TestGitHubReadDiscardsResultsAfterAuthorityWithdrawal(t *testing.T) {
	started, release := make(chan struct{}), make(chan struct{})
	f := newGitHubFixture(t, func(w http.ResponseWriter, _ *http.Request) {
		close(started)
		<-release
		_ = json.NewEncoder(w).Encode(map[string]any{
			"repository": "example/repo", "operation": "pull_request_get", "credential_version": githubVersion,
			"items": []map[string]any{{"number": 42, "title": "Withheld result"}}, "next_page": nil, "incomplete": false,
		})
	})
	defer close(release)
	client := f.client(t, &f.relayCert)
	token := f.capability(t, f.signer, "initial")
	done := make(chan *http.Response, 1)
	failed := make(chan error, 1)
	go func() {
		r, _ := http.NewRequestWithContext(t.Context(), http.MethodPost, f.endpoint+"/v1/github/read", strings.NewReader(githubRequest))
		r.Header.Set("Authorization", "Bearer "+token)
		r.Header.Set("Content-Type", "application/json")
		response, err := client.Do(r)
		if err != nil {
			failed <- err
			return
		}
		done <- response
	}()
	select {
	case <-started:
	case err := <-failed:
		t.Fatal(err)
	case <-time.After(10 * time.Second):
		t.Fatal("executor did not receive request")
	}
	f.registryCode.Store(http.StatusNotFound)
	if err := f.proxy.Reload(); err != nil {
		t.Fatal(err)
	}
	release <- struct{}{}
	select {
	case response := <-done:
		defer response.Body.Close()
		body, err := io.ReadAll(response.Body)
		if err != nil || response.StatusCode != http.StatusForbidden || strings.Contains(string(body), "Withheld result") {
			t.Fatalf("withdrawn response status=%d body=%s error=%v", response.StatusCode, body, err)
		}
	case err := <-failed:
		t.Fatal(err)
	case <-time.After(10 * time.Second):
		t.Fatal("withdrawn request did not finish")
	}
}

func TestGitHubReadCapacitySurvivesReloadAndCancellation(t *testing.T) {
	started, stopped := make(chan struct{}), make(chan struct{})
	f := newGitHubFixture(t, func(_ http.ResponseWriter, r *http.Request) {
		close(started)
		<-r.Context().Done()
		close(stopped)
	})
	client := f.client(t, &f.relayCert)
	token := f.capability(t, f.signer, "initial")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		r, _ := http.NewRequestWithContext(ctx, http.MethodPost, f.endpoint+"/v1/github/read", strings.NewReader(githubRequest))
		r.Header.Set("Authorization", "Bearer "+token)
		r.Header.Set("Content-Type", "application/json")
		response, err := client.Do(r)
		if response != nil {
			response.Body.Close()
		}
		done <- err
	}()
	select {
	case <-started:
	case <-time.After(10 * time.Second):
		t.Fatal("executor did not receive admitted request")
	}
	if err := f.proxy.Reload(); err != nil {
		t.Fatal(err)
	}
	response := githubHTTP(t, t.Context(), client, f.endpoint+"/v1/github/read", token, githubRequest)
	response.Body.Close()
	if response.StatusCode != 429 || response.Header.Get("Retry-After") != "1" || f.calls.Load() != 1 {
		t.Fatalf("capacity refusal: status=%d calls=%d", response.StatusCode, f.calls.Load())
	}
	cancel()
	select {
	case <-stopped:
	case <-time.After(10 * time.Second):
		t.Fatal("guest cancellation did not reach executor")
	}
	<-done
}
