package app_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/telemetry"
)

func TestGitCapacityRejectsBeforeBufferingAndSurvivesReload(t *testing.T) {
	for _, http2 := range []bool{false, true} {
		name := "http1"
		if http2 {
			name = "http2"
		}
		t.Run(name, func(t *testing.T) {
			release := make(chan struct{})
			releaseStreams := sync.OnceFunc(func() { close(release) })
			defer releaseStreams()
			f := newGitFixture(t, func(f *gitFixture) {
				f.stream = func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.WriteString(w, "0000")
					_ = http.NewResponseController(w).Flush()
					select {
					case <-release:
					case <-r.Context().Done():
					}
				}
			})
			client := f.client(t, &f.relayCert)
			client.Transport.(*http.Transport).ForceAttemptHTTP2 = http2
			token := f.capability(t, f.signer, "initial")
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			for range 4 {
				r, _ := http.NewRequestWithContext(ctx, http.MethodGet, f.endpoint+"/v1/git/example/repo.git/info/refs?service=git-upload-pack", nil)
				r.Header.Set("Authorization", "Bearer "+token)
				response, err := client.Do(r)
				if err != nil {
					t.Fatal(err)
				}
				defer response.Body.Close()
				if response.StatusCode != http.StatusOK {
					t.Fatalf("holding transfer: status=%d", response.StatusCode)
				}
			}
			for attempt := range 2 {
				if attempt == 1 {
					if err := f.proxy.Reload(); err != nil {
						t.Fatal(err)
					}
				}
				body, sender := io.Pipe()
				rejected, stop := context.WithTimeout(t.Context(), 2*time.Second)
				stopBody := context.AfterFunc(rejected, func() { _ = sender.CloseWithError(rejected.Err()) })
				r, _ := http.NewRequestWithContext(rejected, http.MethodPost, f.endpoint+"/v1/git/example/repo.git/git-upload-pack", body)
				r.ContentLength = 4 << 20
				r.Header.Set("Content-Type", "application/x-git-upload-pack-request")
				r.Header.Set("Authorization", "Bearer "+token)
				response, err := client.Do(r)
				stopBody()
				_ = sender.Close()
				_ = body.Close()
				stop()
				if err != nil {
					t.Fatalf("capacity rejection waited for unfinished body: %v", err)
				}
				response.Body.Close()
				if response.StatusCode != http.StatusTooManyRequests || response.Header.Get("Retry-After") != "1" {
					t.Fatalf("capacity rejection: %d", response.StatusCode)
				}
			}
			if f.grants.Load() != 4 || f.upstreams.Load() != 4 {
				t.Fatalf("refusal reached grant or upstream: %d/%d", f.grants.Load(), f.upstreams.Load())
			}
			cancel()
			deadline := time.Now().Add(2 * time.Second)
			for {
				r, _ := http.NewRequestWithContext(t.Context(), http.MethodGet, f.endpoint+"/v1/git/example/other.git/info/refs?service=git-upload-pack", nil)
				r.Header.Set("Authorization", "Bearer "+token)
				response, err := client.Do(r)
				if err != nil {
					t.Fatal(err)
				}
				response.Body.Close()
				if response.StatusCode == http.StatusForbidden {
					break
				}
				if response.StatusCode != http.StatusTooManyRequests || time.Now().After(deadline) {
					t.Fatalf("cancelled transfers retained capacity: status=%d", response.StatusCode)
				}
				time.Sleep(time.Millisecond)
			}
			for range 5 {
				requestStatus(t, client, f.endpoint+"/v1/git/example/other.git/info/refs?service=git-upload-pack", token, http.StatusForbidden)
			}
			releaseStreams()
			for range 5 {
				requestStatus(t, client, f.endpoint+"/v1/git/example/repo.git/info/refs?service=git-upload-pack", token, http.StatusOK)
			}
			if err := f.audit.Close(t.Context()); err != nil {
				t.Fatal(err)
			}
			pairs := map[string][]telemetry.Event{}
			decoder := json.NewDecoder(&f.auditOutput)
			for decoder.More() {
				var event telemetry.Event
				if err := decoder.Decode(&event); err != nil {
					t.Fatal(err)
				}
				pairs[event.RequestID] = append(pairs[event.RequestID], event)
			}
			limited := 0
			for _, events := range pairs {
				if len(events) != 2 || events[0].Phase != "admission" || events[1].Phase != "completion" {
					t.Fatalf("incomplete audit pair: %+v", events)
				}
				if events[0].Outcome == "concurrency_limited" {
					limited++
					for _, event := range events {
						if event.Status != http.StatusTooManyRequests || event.TeamID != f.registration.TeamID || event.ExecutionID != f.registration.ExecutionID || event.BytesReceived != 0 {
							t.Fatalf("incorrect capacity audit: %+v", event)
						}
					}
				}
			}
			if limited < 2 {
				t.Fatalf("only %d refusals audited", limited)
			}
			metrics := httptest.NewRecorder()
			f.metrics.Handler().ServeHTTP(metrics, httptest.NewRequest(http.MethodGet, "/metrics", nil))
			if !strings.Contains(metrics.Body.String(), `egress_requests_total{outcome="concurrency_limited"}`) {
				t.Fatal("capacity refusals missing from metrics")
			}
		})
	}
}
