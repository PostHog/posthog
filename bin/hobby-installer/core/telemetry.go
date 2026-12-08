package core

import (
	"os"
	"regexp"
	"strings"

	"github.com/posthog/posthog-go/v2"
)

const posthogAPIKey = "sTMFPsFhdP1Ssg"
const endpoint = "https://us.i.posthog.com"

var client posthog.Client

// An image built without COMMIT_HASH holds a placeholder such as unknown instead of a commit.
var commitHash = regexp.MustCompile(`^[0-9a-f]{40}$`)

var optOutCaptureAssignment = regexp.MustCompile(`^[[:space:]]*(export[[:space:]]+)?OPT_OUT_CAPTURE[[:space:]]*=[[:space:]]*("[^"]*"|'[^']*'|[^[:space:]#]*)([[:space:]]+#.*)?[[:space:]]*$`)

func installerTelemetryOptedOut() bool {
	if captureOptOutValue(os.Getenv("OPT_OUT_CAPTURE")) {
		return true
	}

	data, err := os.ReadFile(".env")
	if err != nil {
		return false
	}
	value := ""
	for line := range strings.SplitSeq(string(data), "\n") {
		if assignment := optOutCaptureAssignment.FindStringSubmatch(line); assignment != nil {
			value = strings.Trim(assignment[2], `"'`)
		}
	}
	return captureOptOutValue(value)
}

func captureOptOutValue(value string) bool {
	switch strings.ToLower(value) {
	case "y", "yes", "t", "true", "on", "1":
		return true
	default:
		return false
	}
}

func init() {
	var err error
	client, err = posthog.NewWithConfig(posthogAPIKey, posthog.Config{
		Endpoint: endpoint,
	})
	if err != nil {
		client = nil
	}
}

// Image is the commit the app image was built from, which is the code that runs. Repo is the checkout
// that supplies the compose files. A tag such as latest can point at a newer image than the checkout.
type Commits struct {
	Repo  string
	Image string
}

func ReadCommits() Commits {
	return Commits{Repo: readRepoCommit(), Image: readImageCommit()}
}

func readRepoCommit() string {
	if !DirExists("posthog") {
		return ""
	}
	out, err := runCmdDir("posthog", "env", "-u", "GIT_COMMON_DIR", "git", "--git-dir=.git", "rev-parse", "--verify", "HEAD")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(out)
}

func readImageCommit() string {
	image := webContainerImage()
	if image == "" {
		image = appImage()
	}
	out, err := runCmd("docker", "run", "--rm", "--pull", "never", "--network", "none", "--entrypoint", "cat", image, "/code/commit.txt")
	if err != nil {
		return ""
	}
	commit := strings.TrimSpace(out)
	if !commitHash.MatchString(commit) {
		return ""
	}
	return commit
}

// The web container keeps the image it was created from, so it shows the code that runs even when a
// pull has already moved the tag. A fresh install has no container yet.
func webContainerImage() string {
	cmd, args := GetDockerComposeCommand()
	ids, err := runCmd(cmd, append(args, "-f", "docker-compose.yml", "ps", "-aq", "web")...)
	if err != nil {
		return ""
	}
	fields := strings.Fields(ids)
	if len(fields) == 0 {
		return ""
	}
	image, err := runCmd("docker", "inspect", "--format", "{{.Image}}", fields[0])
	if err != nil {
		return ""
	}
	return strings.TrimSpace(image)
}

func appImage() string {
	registry := ReadEnvValue("REGISTRY_URL")
	if registry == "" {
		registry = "posthog/posthog"
	}
	tag := ReadEnvValue("POSTHOG_APP_TAG")
	if tag == "" {
		tag = "latest"
	}
	return registry + ":" + tag
}

// A first install that failed leaves the checkout behind, so a retry is still an install until an app
// container exists.
func telemetryConfig(cfg InstallConfig) InstallConfig {
	cfg.IsUpgrade = cfg.IsUpgrade && webContainerImage() != ""
	return cfg
}

func SendStartEvent(cfg InstallConfig, previous Commits) {
	enqueue(buildEvent(cfg, "start", previous, Commits{}))
}

func SendCompleteEvent(cfg InstallConfig, previous, current Commits) {
	enqueue(buildEvent(cfg, "complete", previous, current))
}

func buildEvent(cfg InstallConfig, phase string, previous, current Commits) posthog.Capture {
	action := "install"
	if cfg.IsUpgrade {
		action = "upgrade"
	}
	properties := posthog.NewProperties().
		Set("domain", cfg.Domain).
		Set("installer", "hobby-installer").
		Set("version", cfg.Version)
	setIfPresent(properties, "previous_commit", previous.Image)
	setIfPresent(properties, "previous_repo_commit", previous.Repo)
	setIfPresent(properties, "commit", current.Image)
	setIfPresent(properties, "repo_commit", current.Repo)
	if phase == "complete" {
		properties.Set("stack_started", true)
	}

	return posthog.Capture{
		DistinctId: cfg.Domain,
		Event:      "magic_curl_" + action + "_" + phase,
		Properties: properties,
	}
}

func setIfPresent(properties posthog.Properties, key, value string) {
	if value != "" {
		properties.Set(key, value)
	}
}

func enqueue(event posthog.Capture) {
	if client == nil {
		return
	}
	_ = client.Enqueue(event)
}

func CloseTelemetry() {
	if client != nil {
		_ = client.Close()
	}
}
