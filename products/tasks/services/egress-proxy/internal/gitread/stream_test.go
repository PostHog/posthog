package gitread

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

func TestIncompleteUploadCannotRenewItsReadDeadline(t *testing.T) {
	for _, http2 := range []bool{false, true} {
		t.Run(fmt.Sprint(http2), func(t *testing.T) {
			t.Parallel()
			reg := registration()
			reg.LeaseExpiresAt = time.Now().Add(time.Second)
			var checks, lookups atomic.Int32
			upstream := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
				t.Error("incomplete request reached the upstream")
			}))
			t.Cleanup(upstream.Close)
			adapter, err := New(Config{
				Authorize: func(*http.Request) (identity.Authorization, error) {
					checks.Add(1)
					fresh := authorization(reg)
					fresh.LeaseExpiresAt = time.Now().Add(time.Second)
					return fresh, nil
				},
				Lookup: func(_ context.Context, request LookupRequest) (ReadGrant, error) {
					lookups.Add(1)
					return readGrant(request.Identity), nil
				},
				Transport: transport(t, upstream), LookupTimeout: time.Second, RequestTimeout: 10 * time.Second,
			})
			if err != nil {
				t.Fatal(err)
			}
			result := make(chan error, 1)
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if (r.ProtoMajor == 2) != http2 {
					t.Errorf("unexpected protocol %s", r.Proto)
				}
				op, err := adapter.Prepare(r, authorization(reg))
				if err == nil {
					err = op.Forward(w)
				}
				result <- err
				w.WriteHeader(http.StatusBadRequest)
			}))
			server.EnableHTTP2 = http2
			server.StartTLS()
			t.Cleanup(server.Close)
			ctx, cancel := context.WithTimeout(t.Context(), 4*time.Second)
			defer cancel()
			body, sender := io.Pipe()
			defer body.Close()
			defer sender.Close()
			go func() {
				_, _ = io.WriteString(sender, strings.Repeat("a", maxRequestBytes-1))
				<-ctx.Done()
				_ = sender.CloseWithError(ctx.Err())
			}()
			request, _ := http.NewRequestWithContext(ctx, http.MethodPost, server.URL+"/v1/git/example/repo.git/git-upload-pack", body)
			request.ContentLength = maxRequestBytes
			request.Header.Set("Content-Type", "application/x-git-upload-pack-request")
			response, err := server.Client().Do(request)
			if response != nil {
				response.Body.Close()
			}
			if errors.Is(err, context.DeadlineExceeded) || ctx.Err() != nil {
				t.Fatalf("incomplete body survived its initial lease: %v", err)
			}
			select {
			case err := <-result:
				if !errors.Is(err, ErrInvalidRequest) || checks.Load() != 0 || lookups.Load() != 1 {
					t.Fatalf("incomplete body renewed authority: error=%v checks=%d lookups=%d", err, checks.Load(), lookups.Load())
				}
			case <-ctx.Done():
				t.Fatal("incomplete body did not stop")
			}
		})
	}
}

func TestUploadReadStopsAtTheCallerDeadline(t *testing.T) {
	for _, http2 := range []bool{false, true} {
		t.Run(fmt.Sprint(http2), func(t *testing.T) {
			t.Parallel()
			reg := registration()
			reg.LeaseExpiresAt = time.Now().Add(30 * time.Second)
			upstream := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
				t.Error("incomplete request reached the upstream")
			}))
			t.Cleanup(upstream.Close)
			adapter, err := New(Config{
				Authorize: func(*http.Request) (identity.Authorization, error) {
					return authorization(reg), nil
				},
				Lookup: func(_ context.Context, request LookupRequest) (ReadGrant, error) {
					return readGrant(request.Identity), nil
				},
				Transport: transport(t, upstream), LookupTimeout: time.Second, RequestTimeout: 30 * time.Second,
			})
			if err != nil {
				t.Fatal(err)
			}
			result := make(chan error, 1)
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// The caller bound is shorter than both the lease and the Git timeout,
				// so a stalled upload must stop at the caller's deadline.
				caller, cancel := context.WithTimeout(r.Context(), time.Second)
				defer cancel()
				op, err := adapter.Prepare(r.WithContext(caller), authorization(reg))
				if err == nil {
					err = op.Forward(w)
				}
				result <- err
				w.WriteHeader(http.StatusBadRequest)
			}))
			server.EnableHTTP2 = http2
			server.StartTLS()
			t.Cleanup(server.Close)
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			body, sender := io.Pipe()
			defer body.Close()
			defer sender.Close()
			go func() {
				_, _ = io.WriteString(sender, strings.Repeat("a", maxRequestBytes-1))
				<-ctx.Done()
				_ = sender.CloseWithError(ctx.Err())
			}()
			request, _ := http.NewRequestWithContext(ctx, http.MethodPost, server.URL+"/v1/git/example/repo.git/git-upload-pack", body)
			request.ContentLength = maxRequestBytes
			request.Header.Set("Content-Type", "application/x-git-upload-pack-request")
			started := time.Now()
			response, err := server.Client().Do(request)
			elapsed := time.Since(started)
			if response != nil {
				response.Body.Close()
			}
			if errors.Is(err, context.DeadlineExceeded) || ctx.Err() != nil {
				t.Fatalf("incomplete body survived its caller deadline: %v", err)
			}
			if elapsed >= 2*time.Second {
				t.Fatalf("stalled upload outlasted the caller deadline: %v", elapsed)
			}
			select {
			case err := <-result:
				if !errors.Is(err, ErrInvalidRequest) {
					t.Fatalf("stalled upload = %v; want invalid request", err)
				}
			case <-time.After(time.Second):
				t.Fatal("stalled upload did not stop")
			}
		})
	}
}

func TestTransferRechecksAuthority(t *testing.T) {
	for _, scenario := range []string{"renewed", "sequential lookups", "short initial lease", "revoked", "rebound", "withdrawn", "registry unavailable", "registry stalled", "lease not renewed", "credential expired", "capability expired", "hard deadline", "hard deadline revoked", "request timeout", "client disconnected"} {
		t.Run(scenario, func(t *testing.T) {
			t.Parallel()
			hardBound := scenario == "hard deadline" || scenario == "hard deadline revoked"
			lease, lookupTimeout := time.Second, time.Second
			if hardBound {
				lease = 30 * time.Second
			}
			if scenario == "sequential lookups" {
				lease, lookupTimeout = 2*time.Second, 500*time.Millisecond
			}
			if scenario == "short initial lease" {
				lease, lookupTimeout = 3*time.Second, 800*time.Millisecond
			}
			reg := registration()
			reg.LeaseExpiresAt = time.Now().Add(lease)
			if scenario == "short initial lease" {
				reg.LeaseExpiresAt = time.Now().Add(1800 * time.Millisecond)
			}
			initial := authorization(reg)
			grant := readGrant(reg)
			budget := 10 * time.Second
			if hardBound {
				initial.ExpiresAt = time.Now().Add(11 * time.Second)
				budget = 30 * time.Second
			}
			if scenario == "credential expired" {
				grant.ExpiresAt = time.Now().Add(700 * time.Millisecond)
			}
			if scenario == "capability expired" {
				initial.ExpiresAt = time.Now().Add(700 * time.Millisecond)
			}
			if scenario == "request timeout" {
				budget = 700 * time.Millisecond
			}
			complete, stopped := make(chan struct{}), make(chan struct{})
			prefix := strings.Repeat("a", 64<<10)
			upstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(stopped)
				_, token, _ := r.BasicAuth()
				if token != grant.Token {
					t.Error("transfer did not use its original upstream credential")
				}
				w.Header().Set("Content-Type", "application/x-git-upload-pack-result")
				_, _ = io.WriteString(w, prefix)
				_ = http.NewResponseController(w).Flush()
				select {
				case <-complete:
					_, _ = io.WriteString(w, "complete")
				case <-r.Context().Done():
				}
			}))
			t.Cleanup(upstream.Close)
			var lookups, checks atomic.Int32
			var completeOnce sync.Once
			lookupDelay := func(ctx context.Context) error {
				if scenario == "sequential lookups" || scenario == "short initial lease" {
					delay := 300 * time.Millisecond
					if scenario == "short initial lease" {
						delay = 600 * time.Millisecond
					}
					select {
					case <-time.After(delay):
					case <-ctx.Done():
						return ctx.Err()
					}
				}
				return nil
			}
			adapter, err := New(Config{
				Authorize: func(r *http.Request) (identity.Authorization, error) {
					checks.Add(1)
					if err := lookupDelay(r.Context()); err != nil {
						return identity.Authorization{}, err
					}
					fresh := authorization(reg)
					fresh.LeaseExpiresAt = time.Now().Add(lease)
					switch scenario {
					case "revoked", "hard deadline revoked":
						return identity.Authorization{}, identity.ErrUnauthorized
					case "rebound":
						fresh.ActorEpoch++
					case "registry unavailable":
						return identity.Authorization{}, identity.ErrUnavailable
					case "registry stalled":
						<-r.Context().Done()
					case "lease not renewed":
						fresh.LeaseExpiresAt = reg.LeaseExpiresAt
					}
					return fresh, nil
				},
				Lookup: func(ctx context.Context, request LookupRequest) (ReadGrant, error) {
					if request.Repository != "example/repo" {
						t.Error("renewal changed the repository")
					}
					if lookups.Add(1) == 1 {
						return grant, nil
					}
					if err := lookupDelay(ctx); err != nil {
						return ReadGrant{}, err
					}
					if scenario == "withdrawn" {
						return ReadGrant{}, ErrDenied
					}
					next := readGrant(request.Identity)
					next.Token, next.CredentialVersion = "synthetic-replacement", "version-2"
					if ((scenario == "renewed" && lookups.Load() >= 4) || ((scenario == "sequential lookups" || scenario == "short initial lease") && lookups.Load() >= 3)) && time.Now().After(reg.LeaseExpiresAt) {
						completeOnce.Do(func() { close(complete) })
					}
					return next, nil
				},
				Transport: transport(t, upstream), LookupTimeout: lookupTimeout, RequestTimeout: budget,
			})
			if err != nil {
				t.Fatal(err)
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				op, err := adapter.Prepare(r, initial)
				if err == nil {
					err = op.Forward(w)
				}
				if err != nil {
					http.Error(w, "transfer rejected", http.StatusServiceUnavailable)
				}
			}))
			t.Cleanup(server.Close)
			clientTimeout := 5 * time.Second
			if hardBound {
				clientTimeout = 15 * time.Second
			}
			ctx, cancel := context.WithTimeout(t.Context(), clientTimeout)
			defer cancel()
			request, _ := http.NewRequestWithContext(ctx, http.MethodPost, server.URL+"/v1/git/example/repo.git/git-upload-pack", strings.NewReader("0000"))
			request.Header.Set("Content-Type", "application/x-git-upload-pack-request")
			response, err := server.Client().Do(request)
			if err != nil {
				t.Fatal(err)
			}
			defer response.Body.Close()
			first := make([]byte, len(prefix))
			if _, err := io.ReadFull(response.Body, first); err != nil || string(first) != prefix || response.StatusCode != 200 {
				t.Fatalf("transfer did not begin: status=%d error=%v", response.StatusCode, err)
			}
			if scenario == "client disconnected" {
				cancel()
			}
			tail, readErr := io.ReadAll(response.Body)
			if scenario == "renewed" || scenario == "sequential lookups" || scenario == "short initial lease" {
				if readErr != nil || string(tail) != "complete" || time.Now().Before(reg.LeaseExpiresAt) {
					t.Fatalf("renewed transfer did not survive its original lease: tail=%q error=%v", tail, readErr)
				}
			} else if readErr == nil || errors.Is(readErr, context.DeadlineExceeded) {
				t.Fatalf("transfer did not abort at its authority boundary: %v", readErr)
			}
			if hardBound && (checks.Load() != 1 || lookups.Load() > 2) {
				t.Fatalf("hard deadline skipped or amplified renewal: checks=%d grant lookups=%d", checks.Load(), lookups.Load())
			}
			select {
			case <-stopped:
			case <-time.After(time.Second):
				t.Fatal("upstream survived transfer cancellation")
			}
		})
	}
}
