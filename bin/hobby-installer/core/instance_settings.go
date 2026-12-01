package core

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"strings"
)

var movedInstanceSettings = []string{
	"EMAIL_ENABLED", "EMAIL_HOST", "EMAIL_PORT", "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD", "EMAIL_USE_TLS",
	"EMAIL_USE_SSL", "EMAIL_DEFAULT_FROM", "EMAIL_REPLY_TO", "EMAIL_TIMEOUT", "GITHUB_APP_SLUG", "GITHUB_WEBHOOK_SECRET",
	"SLACK_APP_CLIENT_ID", "SLACK_APP_CLIENT_SECRET", "SLACK_APP_SIGNING_SECRET", "SUPPORT_SLACK_APP_CLIENT_ID",
	"SUPPORT_SLACK_APP_CLIENT_SECRET", "SUPPORT_SLACK_SIGNING_SECRET", "SUPPORT_TEAMS_APP_ID", "SUPPORT_TEAMS_APP_SECRET",
	"SUPPORT_TEAMS_APP_TENANT_ID", "SUPPORT_TEAMS_CATALOG_APP_ID", "CONVERSATIONS_EMAIL_INBOUND_DOMAIN",
	"CONVERSATIONS_HMAC_SIGNING_SECRET", "CONVERSATIONS_EMAIL_WEBHOOK_SIGNING_KEY", "CONVERSATIONS_EMAIL_MAILGUN_API_KEY",
	"GROWTH_RESCORE_WEBHOOK_SECRET", "REDIRECT_APP_TO_US",
}

var movedSecretSettings = map[string]bool{
	"EMAIL_HOST_PASSWORD": true, "GITHUB_WEBHOOK_SECRET": true, "SLACK_APP_CLIENT_SECRET": true,
	"SLACK_APP_SIGNING_SECRET": true, "SUPPORT_SLACK_APP_CLIENT_SECRET": true, "SUPPORT_SLACK_SIGNING_SECRET": true,
	"SUPPORT_TEAMS_APP_SECRET": true, "CONVERSATIONS_HMAC_SIGNING_SECRET": true,
	"CONVERSATIONS_EMAIL_WEBHOOK_SIGNING_KEY": true, "CONVERSATIONS_EMAIL_MAILGUN_API_KEY": true,
	"GROWTH_RESCORE_WEBHOOK_SECRET": true,
}

const instanceSettingPrefix = "constance:posthog:"

func decodeStoredSetting(raw string) string {
	var decoded any
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&decoded); err != nil || dec.More() {
		return raw
	}
	switch v := decoded.(type) {
	case string:
		return v
	case json.Number:
		return v.String()
	case nil:
		return ""
	default:
		return fmt.Sprint(v)
	}
}

func psql(sql string) (string, error) {
	name, args := GetDockerComposeCommand()
	cmd := exec.Command(name, append(args, "-f", "docker-compose.yml", "exec", "-T", "db", "psql", "-U", "posthog", "-d", "posthog", "-tA", "-F", "\t", "-c", sql)...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		return "", fmt.Errorf("%w: %s", err, stderr.String())
	}
	return stdout.String(), nil
}

func CopyInstanceSettingsToEnv() ([]string, error) {
	for _, key := range append([]string{"COMPOSE_PROJECT_NAME", "COMPOSE_FILE"}, movedInstanceSettings...) {
		_ = os.Unsetenv(key)
	}
	out, err := psql("SELECT key, raw_value FROM posthog_instancesetting WHERE key LIKE '" + instanceSettingPrefix + "%'")
	if err != nil {
		return nil, fmt.Errorf("could not read instance settings: %w", err)
	}
	stored := map[string]string{}
	for _, line := range strings.Split(out, "\n") {
		parts := strings.SplitN(line, "\t", 2)
		if len(parts) == 2 {
			stored[strings.TrimPrefix(parts[0], instanceSettingPrefix)] = parts[1]
		}
	}

	var copied, unmoved []string
	for _, key := range movedInstanceSettings {
		raw, ok := stored[key]
		if !ok {
			continue
		}
		value := decodeStoredSetting(raw)
		if movedSecretSettings[key] && (raw == "true" || raw == "false" || raw == "0") {
			value = ""
		}
		if envHasKey(key) {
			assigned := envAssignment(key)
			current, quote := assigned, byte(0)
			if len(assigned) >= 2 && (assigned[0] == '\'' || assigned[0] == '"') && assigned[len(assigned)-1] == assigned[0] {
				current, quote = assigned[1:len(assigned)-1], assigned[0]
			}
			if current != value || (strings.ContainsAny(value, "$\\") && quote != '\'') {
				unmoved = append(unmoved, key)
			}
			continue
		}
		if value == "" {
			continue
		}
		if strings.ContainsAny(value, "'\n\\") {
			unmoved = append(unmoved, key)
			continue
		}
		if err := AppendToEnv(key, "'"+value+"'"); err != nil {
			return copied, err
		}
		copied = append(copied, key)
	}
	if len(unmoved) > 0 {
		return copied, fmt.Errorf("these settings are saved on the instance settings page, but .env has a different value or needs it in single quotes, or the value has a quote, backslash or newline: %s. Put the value you want in .env, delete the setting's row from posthog_instancesetting if it differs, then run the upgrade again", strings.Join(unmoved, " "))
	}
	return copied, nil
}

func envAssignment(key string) string {
	data, err := os.ReadFile(".env")
	if err != nil {
		return ""
	}
	assigned := ""
	for _, line := range strings.Split(string(data), "\n") {
		if strings.HasPrefix(line, key+"=") {
			assigned = strings.TrimPrefix(line, key+"=")
		}
	}
	return assigned
}
