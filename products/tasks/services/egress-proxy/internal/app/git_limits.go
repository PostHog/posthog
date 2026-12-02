package app

import (
	"sync"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

const (
	gitTransfersPerExecution = 4
	gitTransfersPerTeam      = 8
	gitTransfersPerReplica   = 16
)

type gitTransferLimits struct {
	mu         sync.Mutex
	active     int
	teams      map[int64]int
	executions map[identity.LookupRequest]int
}

func newGitTransferLimits() *gitTransferLimits {
	return &gitTransferLimits{teams: make(map[int64]int), executions: make(map[identity.LookupRequest]int)}
}

func (l *gitTransferLimits) admit(registration identity.Registration) (func(), bool) {
	key := identity.LookupRequest{TeamID: registration.TeamID, RunID: registration.RunID, ExecutionID: registration.ExecutionID}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.active >= gitTransfersPerReplica || l.teams[key.TeamID] >= gitTransfersPerTeam || l.executions[key] >= gitTransfersPerExecution {
		return nil, false
	}
	l.active++
	l.teams[key.TeamID]++
	l.executions[key]++
	return func() {
		l.mu.Lock()
		defer l.mu.Unlock()
		l.active--
		l.teams[key.TeamID]--
		l.executions[key]--
		if l.teams[key.TeamID] == 0 {
			delete(l.teams, key.TeamID)
		}
		if l.executions[key] == 0 {
			delete(l.executions, key)
		}
	}, true
}
