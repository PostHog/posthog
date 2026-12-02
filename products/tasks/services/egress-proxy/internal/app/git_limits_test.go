package app

import (
	"strconv"
	"sync"
	"testing"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

func TestGitTransferCapacityAndIsolation(t *testing.T) {
	for _, scope := range []struct {
		name string
		want int
	}{
		{"execution", 4}, {"team", 8}, {"replica", 16},
	} {
		t.Run(scope.name, func(t *testing.T) {
			limits := newGitTransferLimits()
			releases := make(chan func(), 64)
			var attempts sync.WaitGroup
			for i := range 64 {
				attempts.Go(func() {
					registration := identity.Registration{TeamID: 1, RunID: "run", ExecutionID: "execution"}
					if scope.name != "execution" {
						registration.ExecutionID = strconv.Itoa(i)
					}
					if scope.name == "replica" {
						registration.TeamID = int64(i + 1)
					}
					if release, ok := limits.admit(registration); ok {
						releases <- release
					}
				})
			}
			attempts.Wait()
			if len(releases) != scope.want {
				t.Fatalf("admitted %d requests, want %d", len(releases), scope.want)
			}
			other := identity.Registration{TeamID: 100, RunID: "other", ExecutionID: "other"}
			release, allowed := limits.admit(other)
			if allowed != (scope.name != "replica") {
				t.Fatalf("another team's admission = %v", allowed)
			}
			if allowed {
				release()
			}
			close(releases)
			for release := range releases {
				release()
			}
			if limits.active != 0 || len(limits.teams) != 0 || len(limits.executions) != 0 {
				t.Fatal("finished transfers retained capacity or identity state")
			}
			release, allowed = limits.admit(other)
			if !allowed {
				t.Fatal("released capacity could not be reused")
			}
			release()
		})
	}
}
