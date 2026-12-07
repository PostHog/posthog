package core

import (
	"reflect"
	"testing"

	"github.com/posthog/posthog-go/v2"
)

func TestBuildEventReportsTheCommitsOfEachMode(t *testing.T) {
	previous := Commits{Repo: "aaa", Image: "bbb"}
	current := Commits{Repo: "ccc", Image: "ddd"}

	for _, tc := range []struct {
		name       string
		cfg        InstallConfig
		phase      string
		previous   Commits
		current    Commits
		event      string
		properties posthog.Properties
	}{
		{
			name:  "install start has no commit yet",
			cfg:   InstallConfig{Domain: "posthog.example.com", Version: "latest"},
			phase: "start",
			event: "magic_curl_install_start",
			properties: posthog.Properties{
				"domain": "posthog.example.com", "installer": "hobby-installer", "version": "latest",
			},
		},
		{
			name:    "install complete reports what runs",
			cfg:     InstallConfig{Domain: "posthog.example.com", Version: "latest"},
			phase:   "complete",
			current: current,
			event:   "magic_curl_install_complete",
			properties: posthog.Properties{
				"domain": "posthog.example.com", "installer": "hobby-installer", "version": "latest",
				"commit": "ddd", "repo_commit": "ccc", "stack_started": true,
			},
		},
		{
			name:     "upgrade start reports where it started",
			cfg:      InstallConfig{IsUpgrade: true, Domain: "posthog.example.com", Version: "latest"},
			phase:    "start",
			previous: previous,
			event:    "magic_curl_upgrade_start",
			properties: posthog.Properties{
				"domain": "posthog.example.com", "installer": "hobby-installer", "version": "latest",
				"previous_commit": "bbb", "previous_repo_commit": "aaa",
			},
		},
		{
			name:     "upgrade complete reports both ends",
			cfg:      InstallConfig{IsUpgrade: true, Domain: "posthog.example.com", Version: "latest"},
			phase:    "complete",
			previous: previous,
			current:  current,
			event:    "magic_curl_upgrade_complete",
			properties: posthog.Properties{
				"domain": "posthog.example.com", "installer": "hobby-installer", "version": "latest",
				"previous_commit": "bbb", "previous_repo_commit": "aaa", "commit": "ddd", "repo_commit": "ccc",
				"stack_started": true,
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			event := buildEvent(tc.cfg, tc.phase, tc.previous, tc.current)
			if event.Event != tc.event {
				t.Errorf("event = %q, want %q", event.Event, tc.event)
			}
			if event.DistinctId != tc.cfg.Domain {
				t.Errorf("distinct id = %q, want the domain %q", event.DistinctId, tc.cfg.Domain)
			}
			if !reflect.DeepEqual(event.Properties, tc.properties) {
				t.Errorf("properties = %v, want %v", event.Properties, tc.properties)
			}
		})
	}
}
