package core

import (
	"strings"

	"github.com/posthog/posthog-go/v2"
)

const posthogAPIKey = "sTMFPsFhdP1Ssg"
const endpoint = "https://us.i.posthog.com"

var client posthog.Client

func init() {
	var err error
	client, err = posthog.NewWithConfig(posthogAPIKey, posthog.Config{
		Endpoint: endpoint,
	})
	if err != nil {
		client = nil
	}
}

// Commits identifies the code an install runs. Image is the commit the app image was built from,
// which is the code that runs. Repo is the checkout that supplies the compose files. A tag such as
// latest can point at a newer image than the checkout, so the two can differ.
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
	out, err := runCmdDir("posthog", "git", "rev-parse", "HEAD")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(out)
}

func readImageCommit() string {
	out, err := runCmd("docker", "run", "--rm", "--pull", "never", "--entrypoint", "cat", appImage(), "/code/commit.txt")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(out)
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
