package githubread

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

var (
	ErrUnavailable = errors.New("GitHub read unavailable")
	ErrDenied      = errors.New("GitHub read denied")
	identifier     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

const maxResponseBytes = 2 << 20
const maxErrorBodyBytes = 16 << 10

type Config struct {
	BaseURL    string
	Region     string
	SigningKey string
	Timeout    time.Duration
	HTTPClient *http.Client
}

type Error struct {
	Status     int
	Code       string
	RetryAfter int
}

func (e *Error) Error() string { return e.Code }

func (e *Error) Unwrap() error {
	switch e.Status {
	case http.StatusBadRequest:
		return ErrInvalidRequest
	case http.StatusForbidden, http.StatusNotFound:
		return ErrDenied
	default:
		return ErrUnavailable
	}
}

type Result struct {
	Repository        string            `json:"repository"`
	Operation         string            `json:"operation"`
	CredentialVersion string            `json:"credential_version"`
	Items             []json.RawMessage `json:"items"`
	NextPage          *int              `json:"next_page"`
	Incomplete        bool              `json:"incomplete"`
	Raw               []byte            `json:"-"`
}

type Client struct {
	baseURL string
	region  string
	keys    [][]byte
	timeout time.Duration
	http    http.Client
}

func New(config Config) (*Client, error) {
	endpoint, err := url.Parse(config.BaseURL)
	if err != nil || endpoint.Scheme != "https" || endpoint.Hostname() == "" || endpoint.User != nil ||
		endpoint.Opaque != "" || endpoint.RawQuery != "" || endpoint.ForceQuery || endpoint.Fragment != "" ||
		(endpoint.Path != "" && endpoint.Path != "/") || endpoint.RawPath != "" ||
		!regexp.MustCompile(`^[a-zA-Z0-9_-]{1,32}$`).MatchString(config.Region) || config.Timeout <= 0 {
		return nil, errors.New("invalid GitHub read configuration")
	}
	keys := strings.Split(config.SigningKey, ",")
	for i := range keys {
		keys[i] = strings.TrimSpace(keys[i])
		if len(keys[i]) < 32 {
			return nil, errors.New("invalid GitHub read signing keys")
		}
	}
	if config.HTTPClient == nil || config.HTTPClient.Transport == nil {
		return nil, errors.New("explicit GitHub read transport required")
	}
	transport, ok := config.HTTPClient.Transport.(*http.Transport)
	if !ok || transport.Proxy != nil || (transport.TLSClientConfig != nil && transport.TLSClientConfig.InsecureSkipVerify) {
		return nil, errors.New("GitHub read transport must verify TLS and not use a proxy")
	}
	client := *config.HTTPClient
	client.Jar = nil
	client.CheckRedirect = func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }
	parsedKeys := make([][]byte, len(keys))
	for i, key := range keys {
		parsedKeys[i] = []byte(key)
	}
	return &Client{baseURL: strings.TrimSuffix(endpoint.String(), "/"), region: config.Region, keys: parsedKeys, timeout: config.Timeout, http: client}, nil
}

func (c *Client) Read(parent context.Context, authorization identity.Authorization, request Request) (Result, error) {
	registration := authorization.Registration
	now := time.Now()
	if parent == nil || registration.TeamID <= 0 || !identifier.MatchString(registration.RunID) ||
		!identifier.MatchString(registration.ExecutionID) || registration.Revoked ||
		authorization.ExpiresAt.IsZero() || registration.LeaseExpiresAt.IsZero() ||
		!now.Before(authorization.ExpiresAt) || !now.Before(registration.LeaseExpiresAt) {
		return Result{}, ErrDenied
	}
	if request.validate() != nil {
		return Result{}, ErrInvalidRequest
	}
	body, err := json.Marshal(request)
	if err != nil {
		return Result{}, ErrInvalidRequest
	}
	deadline := now.Add(c.timeout)
	for _, expires := range []time.Time{authorization.ExpiresAt, registration.LeaseExpiresAt} {
		if expires.Before(deadline) {
			deadline = expires
		}
	}
	if parentDeadline, ok := parent.Deadline(); ok && parentDeadline.Before(deadline) {
		deadline = parentDeadline
	}
	if !time.Now().Before(deadline) {
		return Result{}, ErrDenied
	}
	ctx, cancel := context.WithDeadline(parent, deadline)
	defer cancel()
	issued := time.Now().Unix()
	token, err := c.token(body, registration, request, issued)
	if err != nil {
		return Result{}, ErrUnavailable
	}
	endpoint := fmt.Sprintf("%s/api/projects/%d/internal/agent_egress/runs/%s/executions/%s/github_read/",
		c.baseURL, registration.TeamID, registration.RunID, registration.ExecutionID)
	out, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return Result{}, ErrUnavailable
	}
	out.Header.Set("Authorization", "Bearer "+token)
	out.Header.Set("Accept", "application/json")
	out.Header.Set("Accept-Encoding", "identity")
	out.Header.Set("Content-Type", "application/json")
	response, err := c.http.Do(out)
	if err != nil {
		return Result{}, unavailableWithContext(ctx)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return Result{}, responseError(ctx, response)
	}
	if len(response.Header.Values("Content-Encoding")) > 0 && response.Header.Get("Content-Encoding") != "identity" {
		return Result{}, ErrUnavailable
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, maxResponseBytes+1))
	if err != nil || len(data) > maxResponseBytes || ctx.Err() != nil {
		return Result{}, unavailableWithContext(ctx)
	}
	if !time.Now().Before(authorization.ExpiresAt) || !time.Now().Before(registration.LeaseExpiresAt) {
		return Result{}, ErrUnavailable
	}
	result, err := parseResult(data)
	if err != nil || result.Repository != request.Repository || result.Operation != request.Operation || !identifier.MatchString(result.CredentialVersion) {
		return Result{}, ErrUnavailable
	}
	result.Raw = append([]byte(nil), data...)
	return result, nil
}

func (c *Client) token(body []byte, authorization identity.Registration, request Request, issued int64) (string, error) {
	digest := sha256.Sum256(body)
	claims := jwt.MapClaims{
		"aud": "posthog:agent_egress_github", "sub": authorization.RunID,
		"team_id": authorization.TeamID, "execution_id": authorization.ExecutionID,
		"region": c.region, "repository": request.Repository, "operation": request.Operation,
		"body_sha256": hex.EncodeToString(digest[:]), "iat": issued, "exp": issued + 30,
	}
	return jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString(c.keys[0])
}

func unavailableWithContext(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return errors.Join(ErrUnavailable, err)
	}
	return ErrUnavailable
}

func responseError(ctx context.Context, response *http.Response) error {
	if ctx.Err() == nil && response.Body != nil {
		_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, maxErrorBodyBytes+1))
	}
	status := response.StatusCode
	code := map[int]string{400: "invalid_request", 403: "denied", 404: "denied", 429: "rate_limited", 502: "upstream_unavailable", 503: "unavailable", 504: "timeout"}[status]
	if code == "" {
		return unavailableWithContext(ctx)
	}
	retry := 0
	values := response.Header.Values("Retry-After")
	if len(values) == 1 {
		if parsed, err := strconv.Atoi(values[0]); err == nil && parsed > 0 {
			retry = parsed
			if retry > 3600 {
				retry = 3600
			}
		}
	}
	controlled := error(&Error{Status: status, Code: code, RetryAfter: retry})
	if err := ctx.Err(); err != nil {
		return errors.Join(controlled, err)
	}
	return controlled
}

func parseResult(data []byte) (Result, error) {
	var result Result
	if len(data) == 0 || !json.Valid(data) {
		return result, ErrUnavailable
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	token, err := decoder.Token()
	if err != nil || token != json.Delim('{') {
		return result, ErrUnavailable
	}
	allowed := map[string]bool{"repository": true, "operation": true, "credential_version": true, "items": true, "next_page": true, "incomplete": true}
	seen := make(map[string]bool)
	for decoder.More() {
		keyToken, err := decoder.Token()
		key, ok := keyToken.(string)
		if err != nil || !ok || !allowed[key] || seen[key] {
			return result, ErrUnavailable
		}
		seen[key] = true
		var value json.RawMessage
		if decoder.Decode(&value) != nil || (bytes.Equal(bytes.TrimSpace(value), []byte("null")) && key != "next_page") {
			return result, ErrUnavailable
		}
	}
	if _, err := decoder.Token(); err != nil {
		return result, ErrUnavailable
	}
	if _, err := decoder.Token(); err != io.EOF {
		return result, ErrUnavailable
	}
	if !seen["repository"] || !seen["operation"] || !seen["credential_version"] || !seen["items"] || !seen["incomplete"] || json.Unmarshal(data, &result) != nil || result.Items == nil {
		return Result{}, ErrUnavailable
	}
	if result.NextPage != nil && (*result.NextPage < 1 || *result.NextPage > 100) {
		return Result{}, ErrUnavailable
	}
	for _, item := range result.Items {
		if len(item) == 0 || item[0] != '{' || !json.Valid(item) {
			return Result{}, ErrUnavailable
		}
	}
	return result, nil
}
