from typing import Optional, cast

from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    detect,
)
from products.warehouse_sources.sources.uptimerobot._config import UptimerobotSourceConfig
from products.warehouse_sources.sources.uptimerobot.settings import (
    DAILY_UPTIME_INITIAL_LOOKBACK_DAYS,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    RESPONSE_TIMES_INITIAL_LOOKBACK_DAYS,
    UPTIMEROBOT_ENDPOINTS,
)
from products.warehouse_sources.sources.uptimerobot.uptimerobot import (
    AUTH_ERROR_PREFIX,
    UptimeRobotResumeConfig,
    uptimerobot_source,
    validate_credentials as validate_uptimerobot_credentials,
)


@SourceRegistry.register
class UptimerobotSource(ResumableSource[UptimerobotSourceConfig, UptimeRobotResumeConfig]):
    codebase_detection = detect(env=("^UPTIMEROBOT_",))

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.UPTIMEROBOT

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.UPTIMEROBOT,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="UptimeRobot",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter your UptimeRobot API key to pull your uptime monitoring data into the PostHog Data warehouse.

Use your account's **read-only API key**, created under [Integrations & API](https://dashboard.uptimerobot.com/integrations) in your UptimeRobot dashboard. Monitor-specific API keys only grant access to a single monitor, so only the monitors, monitor logs, and response times tables sync with one.""",
            iconPath="/static/services/uptimerobot.png",
            docsUrl="https://posthog.com/docs/cdp/sources/uptimerobot",
            keywords=["uptime", "monitoring"],
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="ur1234567-...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.uptimerobot.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # UptimeRobot returns HTTP 200 with an in-body error for bad credentials; the transport
            # raises with this stable prefix when the API rejects the key. Retrying can never fix a
            # credential problem, so stop the sync.
            AUTH_ERROR_PREFIX: "Your UptimeRobot API key is invalid or has been revoked. Create a new read-only API key under Integrations & API in your UptimeRobot dashboard, then reconnect.",
            # A monitor-specific API key is only scoped to one monitor, so getAlertContacts/getMWindows/
            # getPSPs and the v3 endpoints come back as a raw HTTP 403 (not an in-body {"stat": "fail"}
            # error, so it bypasses AUTH_ERROR_PREFIX above and instead raises via
            # response.raise_for_status()). Match the
            # stable domain, not the per-request method in the URL path. Retrying can't grant a scoped
            # key access it was never issued.
            "403 Client Error: Forbidden for url: https://api.uptimerobot.com": "Your UptimeRobot API key doesn't have permission to sync this table. Monitor-specific API keys only grant access to a single monitor, so only the monitors, monitor logs, and response times tables sync with one. Monitor groups also need an UptimeRobot plan that includes them. Reconnect with a full-account read-only API key under Integrations & API in your UptimeRobot dashboard.",
            # v2's in-body equivalent of the 403 above: a monitor-scoped key hitting an
            # account-wide v2 endpoint (getAlertContacts/getMWindows/getPSPs) gets {"stat": "fail",
            # "error": {"type": "not_authorized", ...}} instead of an HTTP status. Same fix applies.
            "UptimeRobot API error (not_authorized)": "Your UptimeRobot API key doesn't have permission to sync this table. Monitor-specific API keys only grant access to a single monitor, so only the monitors, monitor logs, and response times tables sync with one. Reconnect with a full-account read-only API key under Integrations & API in your UptimeRobot dashboard.",
        }

    def get_retryable_errors(self) -> set[str]:
        # 429/5xx are already retried internally with backoff (see uptimerobot.py's tenacity-wrapped
        # _post); if those retries still exhaust, the failure is transient and self-recovering, so
        # let Temporal retry the activity without surfacing it as tracked exception noise.
        return {"UptimeRobot API error (retryable)"}

    def get_schemas(
        self,
        config: UptimerobotSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        def _description(endpoint: str) -> str | None:
            if endpoint == "monitor_logs":
                return "Up/down/pause event history per monitor. Incremental syncs only fetch logs newer than the last synced event"
            if endpoint == "response_times":
                return (
                    f"Response-time samples per monitor, fetched in 7-day windows. "
                    f"Only syncs the last {RESPONSE_TIMES_INITIAL_LOOKBACK_DAYS} days on initial sync"
                )
            if endpoint == "monitor_daily_uptime":
                return (
                    f"Uptime percentage, downtime and incident count per monitor per finished UTC day. "
                    f"Syncs the last {DAILY_UPTIME_INITIAL_LOOKBACK_DAYS} days on initial sync and on full refresh"
                )
            if endpoint in ("incident_alerts", "incident_activity_log"):
                return (
                    "Read for each incident. Incremental syncs only revisit incidents that are ongoing or "
                    "resolved after the last synced entry, so a comment added later needs a full refresh"
                )
            return None

        def _build_schema(endpoint: str) -> SourceSchema:
            endpoint_config = UPTIMEROBOT_ENDPOINTS[endpoint]
            return SourceSchema(
                name=endpoint,
                supports_incremental=endpoint_config.supports_incremental,
                supports_append=endpoint_config.supports_incremental,
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
                description=_description(endpoint),
            )

        schemas = [_build_schema(endpoint) for endpoint in ENDPOINTS]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: UptimerobotSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_uptimerobot_credentials(config.api_key)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[UptimeRobotResumeConfig]:
        return ResumableSourceManager[UptimeRobotResumeConfig](inputs, UptimeRobotResumeConfig)

    def source_for_pipeline(
        self,
        config: UptimerobotSourceConfig,
        resumable_source_manager: ResumableSourceManager[UptimeRobotResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return uptimerobot_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            incremental_field=inputs.incremental_field,
        )
