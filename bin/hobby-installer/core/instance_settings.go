package core

import (
	"encoding/json"
	"fmt"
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
	if err := json.Unmarshal([]byte(raw), &decoded); err != nil {
		return raw
	}
	switch v := decoded.(type) {
	case string:
		return v
	case nil:
		return ""
	default:
		return fmt.Sprint(v)
	}
}

func psql(sql string) (string, error) {
	cmd, args := GetDockerComposeCommand()
	return RunCommand(cmd, append(args, "exec", "-T", "db", "psql", "-U", "posthog", "-d", "posthog", "-tA", "-F", "\t", "-c", sql)...)
}

func CopyInstanceSettingsToEnv() ([]string, []string, error) {
	out, err := psql("SELECT key, raw_value FROM posthog_instancesetting WHERE key LIKE '" + instanceSettingPrefix + "%'")
	if err != nil {
		return nil, nil, fmt.Errorf("could not read instance settings: %w", err)
	}
	stored := map[string]string{}
	for _, line := range strings.Split(out, "\n") {
		parts := strings.SplitN(line, "\t", 2)
		if len(parts) == 2 {
			stored[strings.TrimPrefix(parts[0], instanceSettingPrefix)] = parts[1]
		}
	}

	var copied, skipped []string
	for _, key := range movedInstanceSettings {
		raw, ok := stored[key]
		if !ok || envHasKey(key) {
			continue
		}
		value := decodeStoredSetting(raw)
		if value == "" {
			continue
		}
		if strings.ContainsAny(value, "'\n\\") {
			skipped = append(skipped, key)
			continue
		}
		if err := AppendToEnv(key, "'"+value+"'"); err != nil {
			return copied, skipped, err
		}
		copied = append(copied, key)
		if movedSecretSettings[key] {
			if _, err := psql("DELETE FROM posthog_instancesetting WHERE key = '" + instanceSettingPrefix + key + "'"); err != nil {
				GetLogger().WriteString(fmt.Sprintf("Warning: could not delete the stored %s: %v\n", key, err))
			}
		}
	}
	return copied, skipped, nil
}
