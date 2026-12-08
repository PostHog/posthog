package app

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/githubread"
	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/telemetry"
)

func newGitHubRead(config GitHubReadConfig, region string, outerTimeout time.Duration, expirations map[string]time.Time) (*githubread.Client, *http.Transport, error) {
	if config.requestTimeout() <= 0 || config.requestTimeout() >= outerTimeout || config.requestTimeout() > 30*time.Second {
		return nil, nil, errors.New("invalid GitHub API request timeout")
	}
	key, err := readFile(config.SigningKeyFile)
	if err != nil {
		return nil, nil, err
	}
	roots, err := loadRoots(config.CAFile)
	if err != nil {
		return nil, nil, err
	}
	if roots.pool == nil {
		return nil, nil, errors.New("GitHub API executor requires a CA bundle")
	}
	expirations["github_executor_ca"] = roots.expires
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	transport.DisableCompression = true
	transport.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: roots.pool}
	transport.MaxConnsPerHost = 4
	transport.MaxIdleConnsPerHost = 4
	client, err := githubread.New(githubread.Config{
		BaseURL: config.ExecutorURL, Region: region, SigningKey: strings.TrimSpace(string(key)),
		Timeout: config.requestTimeout(), HTTPClient: &http.Client{Transport: transport},
	})
	if err != nil {
		transport.CloseIdleConnections()
		return nil, nil, err
	}
	return client, transport, nil
}

type githubReadLimits struct {
	mu    sync.Mutex
	teams map[int64]bool
}

func newGitHubReadLimits() *githubReadLimits {
	return &githubReadLimits{teams: make(map[int64]bool)}
}

func (l *githubReadLimits) admit(teamID int64) (func(), bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.teams) >= 4 || l.teams[teamID] {
		return nil, false
	}
	l.teams[teamID] = true
	return func() {
		l.mu.Lock()
		defer l.mu.Unlock()
		delete(l.teams, teamID)
	}, true
}

func githubFailure(err error) (string, int, int) {
	var failure *githubread.Error
	switch {
	case errors.As(err, &failure):
		return failure.Code, failure.Status, failure.RetryAfter
	case errors.Is(err, githubread.ErrInvalidRequest):
		return "invalid_request", http.StatusBadRequest, 0
	case errors.Is(err, githubread.ErrDenied), errors.Is(err, identity.ErrUnauthorized):
		return "denied", http.StatusForbidden, 0
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout", http.StatusGatewayTimeout, 0
	case errors.Is(err, context.Canceled):
		return "canceled", http.StatusServiceUnavailable, 0
	default:
		return "unavailable", http.StatusServiceUnavailable, 0
	}
}

func readGitHubRequest(w http.ResponseWriter, r *http.Request) (githubread.Request, int) {
	if r.Method != http.MethodPost || r.URL.Path != "/v1/github/read" || r.URL.RawPath != "" ||
		r.URL.RawQuery != "" || r.URL.ForceQuery || r.URL.IsAbs() || r.URL.Host != "" ||
		r.Header.Get("Upgrade") != "" || len(r.Trailer) != 0 || r.Header.Get("Content-Type") != "application/json" ||
		r.Header.Get("Content-Encoding") != "" {
		return githubread.Request{}, http.StatusBadRequest
	}
	if r.ContentLength > 4096 {
		return githubread.Request{}, http.StatusRequestEntityTooLarge
	}
	deadline := time.Now().Add(3 * time.Second)
	if outer, ok := r.Context().Deadline(); ok && outer.Before(deadline) {
		deadline = outer
	}
	if http.NewResponseController(w).SetReadDeadline(deadline) != nil {
		return githubread.Request{}, http.StatusServiceUnavailable
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 4097))
	if err != nil {
		return githubread.Request{}, http.StatusBadRequest
	}
	if len(body) > 4096 {
		return githubread.Request{}, http.StatusRequestEntityTooLarge
	}
	operation, err := githubread.Parse(body)
	if err != nil || len(r.Trailer) != 0 {
		return githubread.Request{}, http.StatusBadRequest
	}
	return operation, 0
}

func (p *Proxy) serveGitHub(w http.ResponseWriter, r *http.Request, client *githubread.Client, authorization identity.Authorization, record *telemetry.Record, event *telemetry.Event) {
	event.Operation = "github_read"
	w.Header().Set("Cache-Control", "no-store")
	body := &gitBody{ReadCloser: r.Body}
	r = r.Clone(r.Context())
	r.Body = body
	defer func() { event.BytesReceived = body.bytes }()
	release, allowed := p.githubLimits.admit(authorization.TeamID)
	if !allowed {
		event.Outcome, event.Status = "concurrency_limited", http.StatusTooManyRequests
		record.Emit(*event)
		w.Header().Set("Retry-After", "1")
		rejectGit(w, r, event.Status)
		return
	}
	defer release()
	operation, status := readGitHubRequest(w, r)
	if status != 0 {
		event.Outcome, event.Status = "invalid_request", status
		record.Emit(*event)
		rejectGit(w, r, status)
		return
	}
	event.Operation = operation.Operation
	event.Outcome, event.Status = "allowed", http.StatusOK
	record.Emit(*event)
	event.Outcome, event.Status = "interrupted", 0
	result, err := client.Read(r.Context(), authorization, operation)
	if err == nil {
		_, err = p.authorize(r)
	}
	if err != nil {
		var retry int
		event.Outcome, event.Status, retry = githubFailure(err)
		if retry > 0 {
			w.Header().Set("Retry-After", strconv.Itoa(retry))
		}
		rejectGit(w, r, event.Status)
		return
	}
	event.CredentialVersion = result.CredentialVersion
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	event.Status = http.StatusOK
	n, err := w.Write(result.Raw)
	event.BytesSent = int64(n)
	if err == nil {
		event.Outcome, event.Status = "allowed", http.StatusOK
	}
}
