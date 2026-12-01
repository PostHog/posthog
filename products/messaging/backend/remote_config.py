from posthog.integrations import IntegrationManager

PUSH_APP_ID_CONFIG_KEYS = {"firebase": "project_id", "apns": "bundle_id"}


def build_push_config(team_id: int) -> dict[str, list[str]]:
    """The app_ids this team can accept device registrations for.

    Mobile SDKs register a device token on launch whenever push capture is on, and the registration
    endpoint rejects any app_id with no matching integration. Publishing the configured ids lets an SDK
    skip the request entirely rather than posting a rejection on every process start.

    Always present, including as an empty list. An SDK cannot tell an unconfigured project from an
    older server that never sends the key, so absent has to keep meaning "attempt the registration".
    """
    integrations = IntegrationManager.kinds(*PUSH_APP_ID_CONFIG_KEYS).list(team_id)
    app_ids = sorted(
        {
            app_id
            for integration in integrations
            if isinstance(app_id := integration.config.get(PUSH_APP_ID_CONFIG_KEYS[integration.kind]), str) and app_id
        }
    )
    return {"appIds": app_ids}
