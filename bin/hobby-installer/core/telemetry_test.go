package core

import (
	"os"
	"os/exec"
	"path/filepath"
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
			m.on(":docker run --rm --pull never --network none --entrypoint cat sha256:running /code/commit.txt", running+"\n", nil)
			m.on(":docker run --rm --pull never --network none --entrypoint cat posthog/posthog:latest /code/commit.txt", tc.tagged+"\n", nil)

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

func TestTelemetryUsesTheHobbyComposeProject(t *testing.T) {
	t.Setenv("COMPOSE_PROJECT_NAME", "other-stack")
	t.Setenv("COMPOSE_FILE", "other-compose.yml")

	originalClient, originalRunCmd := client, runCmd
	t.Cleanup(func() {
		client = originalClient
		runCmd = originalRunCmd
	})
	client = nil

	probed := false
	runCmd = func(name string, args ...string) (string, error) {
		if strings.HasSuffix(strings.Join(args, " "), "ps -aq web") {
			probed = true
			for _, key := range []string{"COMPOSE_PROJECT_NAME", "COMPOSE_FILE"} {
				if value, exists := os.LookupEnv(key); exists {
					t.Errorf("Compose probe inherited %s=%q", key, value)
				}
			}
		}
		return "", nil
	}

	for _, step := range GetInstallSteps() {
		if step.Name == "Send telemetry" {
			step.Run(InstallConfig{IsUpgrade: true})
			if !probed {
				t.Fatal("upgrade telemetry did not probe for a web container")
			}
			return
		}
	}
	t.Fatal("no start telemetry step")
}

type recordingTelemetryClient struct {
	posthog.Client
	events []posthog.Capture
}

func (c *recordingTelemetryClient) Enqueue(message posthog.Message) error {
	c.events = append(c.events, message.(posthog.Capture))
	return nil
}

func TestInstallerTelemetryHonorsCaptureOptOut(t *testing.T) {
	for _, tc := range []struct {
		name     string
		env      string
		file     string
		optedOut bool
	}{
		{name: "default"},
		{name: "explicit false", env: "off", file: "OPT_OUT_CAPTURE=0"},
		{name: "environment wins over a false file", env: "YeS", file: "OPT_OUT_CAPTURE=false", optedOut: true},
		{name: "file wins over a false environment", env: "false", file: "export OPT_OUT_CAPTURE = 'On' # local preference", optedOut: true},
		{name: "last file value wins", file: "OPT_OUT_CAPTURE=true\nOPT_OUT_CAPTURE=0"},
		{name: "file values are data", file: "OPT_OUT_CAPTURE=$(touch unexpected)"},
	} {
		for _, isUpgrade := range []bool{false, true} {
			action := "install"
			if isUpgrade {
				action = "upgrade"
			}
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				t.Chdir(t.TempDir())
				t.Setenv("OPT_OUT_CAPTURE", tc.env)
				if tc.file != "" {
					if err := os.WriteFile(".env", []byte(tc.file), 0o600); err != nil {
						t.Fatal(err)
					}
				}

				originalClient := client
				sender := &recordingTelemetryClient{}
				client = sender
				t.Cleanup(func() { client = originalClient })

				m := newMockRunner()
				defer setupMock(t, m)()
				compose, args := GetDockerComposeCommand()
				m.on(":"+compose+" "+strings.Join(append(args, "-f", "docker-compose.yml", "ps", "-aq", "web"), " "), "web-container", nil)
				m.on(":docker inspect --format {{.Image}} web-container", "sha256:running", nil)

				steps := GetInstallSteps()
				cfg := InstallConfig{IsUpgrade: isUpgrade, Domain: "hobby.example.com", Version: "latest"}
				steps[0].Run(cfg)
				steps[len(steps)-1].Run(cfg)

				if FileExists("unexpected") {
					t.Fatal(".env executed a command")
				}
				if tc.optedOut {
					if len(sender.events) != 0 || len(m.calls) != 0 {
						t.Fatalf("opted out but sent %d events and ran %d metadata probes", len(sender.events), len(m.calls))
					}
					return
				}
				if len(sender.events) != 2 || sender.events[0].Event != "magic_curl_"+action+"_start" ||
					sender.events[1].Event != "magic_curl_"+action+"_complete" || len(m.calls) == 0 {
					t.Fatalf("expected start and completion events and metadata probes, got %v and %v", sender.events, m.calls)
				}
			})
		}
	}
}

func TestReadRepoCommitUsesOnlyTheHobbyCheckout(t *testing.T) {
	parent := t.TempDir()
	checkout := filepath.Join(parent, "posthog")
	git := func(dir string, args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null"}
		var stderr strings.Builder
		cmd.Stderr = &stderr
		out, err := cmd.Output()
		if err != nil {
			t.Fatalf("git %v: %v: %s", args, err, stderr.String())
		}
		return strings.TrimSpace(string(out))
	}
	createCommit := func(dir, message string) string {
		git(dir, "init", "-q")
		git(dir, "-c", "user.name=Hobby Test", "-c", "user.email=hobby@example.com",
			"-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", message)
		return git(dir, "rev-parse", "HEAD")
	}

	createCommit(parent, "parent")
	if err := os.Mkdir(checkout, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Chdir(parent)
	if got := readRepoCommit(); got != "" {
		t.Errorf("incomplete checkout reported revision %q", got)
	}

	primary := t.TempDir()
	want := createCommit(primary, "hobby")
	git(primary, "worktree", "add", "--detach", checkout)
	t.Setenv("GIT_DIR", filepath.Join(parent, ".git"))
	t.Setenv("GIT_WORK_TREE", parent)
	t.Setenv("GIT_COMMON_DIR", filepath.Join(parent, ".git"))
	if got := readRepoCommit(); got != want {
		t.Errorf("linked worktree reported revision %q, want %q", got, want)
	}
}
