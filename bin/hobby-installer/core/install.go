package core

import (
	"fmt"
	"os"
	"time"
)

type InstallStatus int

const (
	InstallPending InstallStatus = iota
	InstallRunning
	InstallSuccess
	InstallFailed
	InstallSkipped
)

type InstallResult struct {
	Err    error
	Detail string
}

type InstallConfig struct {
	IsUpgrade bool
	Version   string
	Domain    string
}

type InstallStep struct {
	Name   string
	Run    func(cfg InstallConfig) InstallResult
	Skip   func(cfg InstallConfig) (bool, string)
	Hidden bool
}

func GetInstallSteps() []InstallStep {
	// Read before the update steps replace the checkout and the image, so an upgrade event can
	// report the commit it started from.
	var previous Commits
	var telemetryCfg InstallConfig
	var telemetryOptedOut bool
	return []InstallStep{
		{
			Name: "Send telemetry",
			Run: func(cfg InstallConfig) InstallResult {
				for _, key := range []string{"COMPOSE_PROJECT_NAME", "COMPOSE_FILE"} {
					_ = os.Unsetenv(key)
				}
				telemetryOptedOut = installerTelemetryOptedOut()
				if telemetryOptedOut {
					return InstallResult{}
				}
				telemetryCfg = telemetryConfig(cfg)
				if telemetryCfg.IsUpgrade {
					previous = ReadCommits()
				}
				SendStartEvent(telemetryCfg, previous)
				return InstallResult{Detail: "sent"}
			},
			Hidden: true,
		},
		{
			Name: "Setup git",
			Run: func(cfg InstallConfig) InstallResult {
				_ = AptUpdate()
				if err := SetupGit(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "git ready"}
			},
		},
		{
			Name: "Clone/update PostHog repository",
			Run: func(cfg InstallConfig) InstallResult {
				if DirExists("posthog") {
					if err := UpdatePostHog(); err != nil {
						return InstallResult{Err: err}
					}
					return InstallResult{Detail: "updated"}
				}
				if err := ClonePostHog(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "cloned"}
			},
		},
		{
			Name: "Checkout version",
			Run: func(cfg InstallConfig) InstallResult {
				if err := CheckoutVersion(cfg.Version); err != nil {
					return InstallResult{Err: err}
				}
				commit, _ := GetCurrentCommit()
				return InstallResult{Detail: fmt.Sprintf("at %s", commit)}
			},
		},
		{
			Name: "Generate configuration",
			Run: func(cfg InstallConfig) InstallResult {
				if FileExists(".env") {
					if err := FixEnvQuoting(); err != nil {
						GetLogger().WriteString(fmt.Sprintf("Warning: could not fix .env quoting: %v\n", err))
					}
					if err := UpdateEnvForUpgrade(cfg.Version); err != nil {
						return InstallResult{Err: err}
					}
					return InstallResult{Detail: "updated"}
				}
				config, err := NewEnvConfig(cfg.Domain, cfg.Version)
				if err != nil {
					return InstallResult{Err: err}
				}
				if err := config.WriteEnvFile(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "created .env"}
			},
		},
		{
			Name: "Copy instance settings to .env",
			Skip: func(cfg InstallConfig) (bool, string) {
				if !cfg.IsUpgrade {
					return true, "new install"
				}
				return !FileExists("docker-compose.yml"), "no existing stack"
			},
			Run: func(cfg InstallConfig) InstallResult {
				copied, err := CopyInstanceSettingsToEnv()
				if err != nil {
					return InstallResult{Err: fmt.Errorf("%w. If the database could not be read, start the old stack and run the upgrade again", err)}
				}
				return InstallResult{Detail: fmt.Sprintf("copied %d", len(copied))}
			},
		},
		{
			Name: "Download GeoIP database",
			Run: func(cfg InstallConfig) InstallResult {
				if GeoIPExists() {
					return InstallResult{Detail: "already exists"}
				}
				if err := DownloadGeoIP(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "downloaded"}
			},
		},
		{
			Name: "Create startup scripts",
			Run: func(cfg InstallConfig) InstallResult {
				if err := CreateComposeScripts(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "created"}
			},
		},
		{
			Name: "Copy Docker Compose files",
			Run: func(cfg InstallConfig) InstallResult {
				if err := CopyComposeFiles(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "copied"}
			},
		},
		{
			Name: "Setup Docker",
			Run: func(cfg InstallConfig) InstallResult {
				if IsDockerInstalled() && IsDockerRunning() {
					return InstallResult{Detail: "Docker ready"}
				}

				if !IsDockerInstalled() {
					if err := InstallDocker(); err != nil {
						return InstallResult{Err: err}
					}
					if err := InstallDockerCompose(); err != nil {
						return InstallResult{Err: err}
					}
					return InstallResult{Detail: "installed"}
				}

				if !IsDockerRunning() {
					// Docker installed but not running - try to start it
					if err := StartDockerDaemon(); err != nil {
						return InstallResult{Err: err}
					}

					return InstallResult{Detail: "daemon started"}
				}

				return InstallResult{Detail: "Docker ready"}
			},
		},
		{
			Name: "Pull Docker images",
			Run: func(cfg InstallConfig) InstallResult {
				if err := DockerComposePull(); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "images pulled"}
			},
		},
		{
			Name: "Merge object storage",
			Run: func(cfg InstallConfig) InstallResult {
				// The old objects stay on disk when this fails, and the next upgrade retries,
				// so a failure here must not stop the upgrade from starting the stack.
				if err := mergeObjectStorage(); err != nil {
					GetLogger().WriteString(fmt.Sprintf("Warning: could not merge object storage: %v\n", err))
					return InstallResult{Detail: "merge failed, see the install log, then retry with ./posthog/bin/merge-objectstorage-hobby"}
				}
				return InstallResult{Detail: "done"}
			},
		},
		{
			Name: "Start PostHog stack",
			Run: func(cfg InstallConfig) InstallResult {
				_ = DockerComposeStop()
				if err := DockerComposeUpWithRetry(3); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "started"}
			},
		},
		{
			Name: "Wait for PostHog to be ready",
			Run: func(cfg InstallConfig) InstallResult {
				if err := WaitForHealth(45 * time.Minute); err != nil {
					return InstallResult{Err: err}
				}
				return InstallResult{Detail: "PostHog is up!"}
			},
		},
		{
			Name: "Send completion telemetry",
			Run: func(cfg InstallConfig) InstallResult {
				if telemetryOptedOut || installerTelemetryOptedOut() {
					return InstallResult{}
				}
				SendCompleteEvent(telemetryCfg, previous, ReadCommits())
				return InstallResult{Detail: "sent"}
			},
			Hidden: true,
		},
	}
}
