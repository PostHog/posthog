from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_catalog.backend.logic.credential_redaction import REDACTED, redact_credentials

# The values are invented. Each one is put together here, so that no secret scanner reads it as a real credential.
_LETTERS = "FakeKeyForTests0123456789"


class TestRedactCredentials(SimpleTestCase):
    @parameterized.expand(
        [
            ("posthog_personal_key", "phx_" + _LETTERS, REDACTED),
            ("posthog_project_secret", "phs_" + _LETTERS, REDACTED),
            ("posthog_heatmap_secret", "phh_" + _LETTERS, REDACTED),
            ("ai_gateway_token", "phe_" + _LETTERS + "-_x", REDACTED),
            ("mcp_gateway_token", "mcp_gw_." + _LETTERS + ":1fake2:" + _LETTERS + "-_x", REDACTED),
            ("posthog_key_after_an_underscore", "my_phx_" + _LETTERS, f"my_{REDACTED}"),
            ("posthog_key_before_an_underscore", "phx_" + _LETTERS + "_prod", f"{REDACTED}_prod"),
            ("posthog_key_after_an_escaped_newline", "label:\\nphx_" + _LETTERS, f"label:\\n{REDACTED}"),
            ("legacy_personal_key", (_LETTERS + "-_" + _LETTERS)[:43], REDACTED),
            ("name_as_long_as_a_legacy_key", ("session_" * 6)[:43], None),
            ("github_token", "ghp_" + _LETTERS, REDACTED),
            ("github_installation_token", f"ghs_123456_eyJ{_LETTERS}.eyJ{_LETTERS}.{_LETTERS}-_x", REDACTED),
            ("github_fine_grained_token", "github_pat_" + _LETTERS, REDACTED),
            ("gitlab_token", "glpat-" + _LETTERS, REDACTED),
            ("google_api_key", "AIza" + "Fake0" * 7, REDACTED),
            (
                "private_key",
                "-----BEGIN RSA " + f"PRIVATE KEY-----\n{_LETTERS}\n-----END RSA " + "PRIVATE KEY-----",
                REDACTED,
            ),
            ("aws_access_key_id", "AKIA" + "FAKE0123" * 2, REDACTED),
            ("slack_token", "xoxb-" + _LETTERS, REDACTED),
            ("slack_app_token", "xapp-1-" + _LETTERS, REDACTED),
            ("stripe_key", "sk_" + "live_" + _LETTERS, REDACTED),
            ("openai_key", "sk-" + "proj-" + _LETTERS, REDACTED),
            ("webhook_signing_secret", "whsec_" + _LETTERS + "+/x=", REDACTED),
            (
                "slack_incoming_webhook",
                "https://hooks.slack.com/services/T0FAKE/B0FAKE/" + _LETTERS,
                f"https://{REDACTED}",
            ),
            (
                "discord_incoming_webhook",
                "https://discord.com/api/webhooks/123456/" + _LETTERS + "-_x",
                f"https://{REDACTED}",
            ),
            ("jwt", "Bearer " + ".".join(("eyJ" + _LETTERS, "eyJ" + _LETTERS, _LETTERS)), f"Bearer {REDACTED}"),
            ("jwt_with_spaced_claims", ".".join(("eyJ" + _LETTERS, "ewog" + _LETTERS, _LETTERS)), REDACTED),
            ("url_password", "https://ann:hunter22@example.com/a", f"https://ann:{REDACTED}@example.com/a"),
            ("url_password_without_a_user", "redis://:hunter22@example.com", f"redis://:{REDACTED}@example.com"),
            (
                "url_password_with_an_escaped_quote",
                "https://ann:hun''ter22@example.com/a",
                f"https://ann:{REDACTED}@example.com/a",
            ),
            (
                "url_password_after_an_escaped_quote_in_the_user",
                "https://o''connor:hunter22@example.com/a",
                f"https://o''connor:{REDACTED}@example.com/a",
            ),
            (
                "url_password_with_a_slash_and_a_hash",
                "redis://app:pa/ss#22@example.com:6379",
                f"redis://app:{REDACTED}@example.com:6379",
            ),
            (
                "url_password_with_an_at_sign",
                "postgres://ann:p@ssw0rd@example.com/db",
                f"postgres://ann:{REDACTED}@example.com/db",
            ),
            (
                "url_password_with_an_apostrophe_in_a_comment",
                "postgres://alice:pass'word@example.com/db",
                f"postgres://alice:{REDACTED}@example.com/db",
            ),
            ("project_token_is_public", "phc_" + _LETTERS, None),
            ("email", "ann@example.com", None),
            ("url_with_a_port_and_an_email", "https://example.com:443?to=ann@example.com", None),
            ("surrogate_key_column", "sk_customer_account_identifier", None),
            ("ordinary_password", "hunter22", None),
            # Two rare matches of ordinary text. Each one fails safe: the draft becomes noise.
            ("text_like_an_openai_key", "count of sk-learn-model-predictions-by-version", f"count of {REDACTED}"),
            ("like_pattern_for_a_url_password", "%://%:%@%", f"%://%:{REDACTED}@%"),
        ]
    )
    def test_redacts_only_known_formats(self, _name: str, value: str, expected: str | None) -> None:
        sql = "SELECT count() FROM events WHERE properties.value = '{}' AND timestamp > now() - INTERVAL 7 DAY"

        assert redact_credentials(sql.format(value)) == sql.format(value if expected is None else expected)
