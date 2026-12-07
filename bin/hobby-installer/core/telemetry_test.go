package core

import (
	"reflect"
	"strings"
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

func TestReadImageCommit(t *testing.T) {
	compose, composeArgs := GetDockerComposeCommand()
	psKey := ":" + compose + " " + strings.Join(append(composeArgs, "-f", "docker-compose.yml", "ps", "-aq", "web"), " ")
	running := strings.Repeat("a", 40)
	tagged := strings.Repeat("b", 40)

	for _, tc := range []struct {
		name      string
		container string
		tagged    string
		want      string
	}{
		{name: "an existing web container reports the image it runs", container: "abc123\n", tagged: tagged, want: running},
		{name: "a fresh install reads the tagged image", tagged: tagged, want: tagged},
		{name: "an image built without a commit reports none", tagged: "unknown", want: ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Chdir(t.TempDir())
			m := newMockRunner()
			defer setupMock(t, m)()
			m.on(psKey, tc.container, nil)
			m.on(":docker inspect --format {{.Image}} abc123", "sha256:running\n", nil)
			m.on(":docker run --rm --pull never --entrypoint cat sha256:running /code/commit.txt", running+"\n", nil)
			m.on(":docker run --rm --pull never --entrypoint cat posthog/posthog:latest /code/commit.txt", tc.tagged+"\n", nil)

			if got := readImageCommit(); got != tc.want {
				t.Errorf("readImageCommit() = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestTelemetryCountsAnUpgradeOnlyWhenAnAppContainerExists(t *testing.T) {
	compose, composeArgs := GetDockerComposeCommand()
	psKey := ":" + compose + " " + strings.Join(append(composeArgs, "-f", "docker-compose.yml", "ps", "-aq", "web"), " ")

	for _, tc := range []struct {
		name      string
		isUpgrade bool
		container string
		want      bool
	}{
		{name: "an upgrade of a running install", isUpgrade: true, container: "abc123\n", want: true},
		{name: "a retry of a first install that left only the checkout", isUpgrade: true, container: "", want: false},
		{name: "a fresh install", isUpgrade: false, container: "abc123\n", want: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := newMockRunner()
			defer setupMock(t, m)()
			m.on(psKey, tc.container, nil)
			m.on(":docker inspect --format {{.Image}} abc123", "sha256:running\n", nil)

			if got := telemetryConfig(InstallConfig{IsUpgrade: tc.isUpgrade}).IsUpgrade; got != tc.want {
				t.Errorf("IsUpgrade = %v, want %v", got, tc.want)
			}
		})
	}
}
