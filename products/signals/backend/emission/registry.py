from __future__ import annotations

import enum
import dataclasses
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.facade.sources import github_split_schema_name
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class InternalSourceType(str, enum.Enum):
    """Source types for internal PostHog products (not data warehouse imports)."""

    CONVERSATIONS = "conversations"


@dataclasses.dataclass(frozen=True)
class SignalEmitterOutput:
    source_product: str
    source_type: str
    source_id: str
    description: str
    weight: float
    extra: dict[str, Any]
    signal_id: str | None = None
    idempotency_key: str | None = None
    existing_source_only: bool = False
    source_match_signal_id: str | None = None
    source_match_report_id: str | None = None


# Type for signal emitter functions (None if the source has not enough meaningful data)
SignalEmitter = Callable[[int, dict[str, Any]], SignalEmitterOutput | None]

# Type for record fetcher functions: (team, config, runtime_context) -> records
# Each source defines its own fetcher (data warehouse uses HogQL, conversations uses Django ORM, etc.)
# Uses Any for Team to avoid forward-reference issues with Pydantic model resolution.
RecordFetcher = Callable[[Any, "SignalSourceTableConfig", dict[str, Any]], list[dict[str, Any]]]


def redacted_record(record: dict[str, Any], unloggable_fields: tuple[str, ...]) -> dict[str, Any]:
    """A record safe to log, with the source's declared identity columns dropped."""
    if not unloggable_fields:
        return record
    return {k: v for k, v in record.items() if k not in unloggable_fields}


@frozen
class PreviewRecordDisplay:
    """HogQL expressions that identify a record to a person in the source filter preview."""

    id: str
    identifier: str
    title: str
    url: str


class OccurrenceFields(BaseModel):
    """Columns that count a record's occurrences, for the minimum occurrence gate (see `occurrence_gate.py`)."""

    model_config = ConfigDict(frozen=True)

    # The column the gate reads held records back by. Must be unique per record.
    id_field: str
    event_count_field: str
    user_count_field: str


class SignalSourceTableConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Must match SignalSourceConfig.SourceProduct and SignalSourceConfig.SourceType choices
    source_product: str
    source_type: str
    emitter: SignalEmitter
    # Each source defines how to fetch records — no default, must be explicit
    record_fetcher: RecordFetcher
    # Snapshot sources deduplicate only after successful emission or an intentional filter.
    record_processed_outputs: bool = False
    # Re-emissions from the same source record must return to its existing report instead of relying
    # on semantic matching. Use with an emitter-provided, material-version idempotency key.
    sync_with_source: bool = False
    # Field used to filter records by time window (e.g. "created_at")
    partition_field: str
    # Columns to SELECT — only what the emitter and extra metadata need
    fields: tuple[str, ...]
    # Optional filter clause (interpreted by the fetcher — HogQL for data warehouse, ORM for Postgres sources)
    where_clause: str | None = None
    # HogQL matching only the records the emitter turns into signals. Must agree with the emitter's skip
    # rule. Only the filter preview reads it; emission relies on the emitter dropping those records.
    emittable_where: str | None = None
    # A source has a filter preview only when every table that emits its signals sets this.
    preview_record: PreviewRecordDisplay | None = None
    # Optional ORDER BY expression (HogQL) for the fetcher's query, so the `max_records` limit keeps the
    # most important records instead of an arbitrary subset
    order_by: str | None = None
    # A unique column that breaks ties on the partition field, so a fetch that pages through a window
    # oldest first resumes after the exact last row instead of skipping rows that share its timestamp
    cursor_id_field: str | None = None
    # Max records to process per sync
    max_records: int = 1000
    # Set to True when the source stores datetime values as strings (e.g. GitHub JSON fields)
    partition_field_is_datetime_string: bool = False
    # How far back to look for new records on the first sync
    first_sync_lookback_days: int = 7
    # LLM prompt to check if a record is actionable before emitting. If None, all records == actionable.
    actionability_prompt: str | None = None
    # `extra` keys the actionability gate needs alongside the description, for sources whose verdict
    # depends on metadata the description doesn't carry (e.g. who filed a GitHub issue). Declared per
    # source rather than dumping all of `extra`, so a prompt only ever widens where its source asked.
    # Steered teams already see all of `extra`, so this is what unsteered teams get.
    actionability_context_fields: tuple[str, ...] = ()
    # Source columns to strip before a record reaches a log line, for columns carrying more identity
    # than the emitter keeps on `extra` (e.g. GitHub's nested user object, of which only the handle
    # survives). The shared pipeline logs whole records when an emitter fails.
    unloggable_fields: tuple[str, ...] = ()
    # LLM prompt to summarize descriptions that exceed the threshold. If None, no summarization is performed.
    summarization_prompt: str | None = None
    # How large the description can be before emitting
    description_summarization_threshold_chars: int | None = Field(default=None, gt=0)
    # Per-team allowlist: `scope_field` is the HogQL expression for a record's scope id and
    # `scope_config_key` names the list of allowed ids on `SignalSourceConfig.config`.
    scope_field: str | None = None
    scope_config_key: str | None = None
    # Set for sources whose records carry occurrence counts, so a team can hold records back until they
    # reach a minimum. The pair must also be listed in `contracts.MIN_OCCURRENCE_SOURCES`.
    occurrence_fields: OccurrenceFields | None = None

    @model_validator(mode="after")
    def _validate_prompt_placeholders(self) -> SignalSourceTableConfig:
        for field_name in ("actionability_prompt", "summarization_prompt"):
            value = getattr(self, field_name)
            if value is not None and "{description}" not in value:
                raise ValueError(f"{field_name} must contain {{description}} placeholder")
        return self

    @model_validator(mode="after")
    def _validate_scope_pair(self) -> SignalSourceTableConfig:
        if (self.scope_field is None) != (self.scope_config_key is None):
            raise ValueError("scope_field and scope_config_key must both be set or both be None")
        return self

    @model_validator(mode="after")
    def _validate_summarization_pair(self) -> SignalSourceTableConfig:
        has_prompt = self.summarization_prompt is not None
        has_threshold = self.description_summarization_threshold_chars is not None
        if has_prompt != has_threshold:
            raise ValueError(
                "summarization_prompt and description_summarization_threshold_chars must both be set or both be None"
            )
        return self

    @property
    def partition_expression(self) -> str:
        """HogQL for the record time that bounds a fetch window."""
        # toString() keeps the parse valid when the warehouse stored the column as a native timestamp.
        if self.partition_field_is_datetime_string:
            return f"parseDateTimeBestEffort(toString({self.partition_field}))"
        return self.partition_field


# Registry mapping (source_type, schema_name) -> config
_SIGNAL_TABLE_CONFIGS: dict[tuple[str, str], SignalSourceTableConfig] = {}


def register_signal_source(
    source_type: ExternalDataSourceType | InternalSourceType,
    schema_name: str,
    config: SignalSourceTableConfig,
) -> None:
    _SIGNAL_TABLE_CONFIGS[(source_type.value, schema_name)] = config


def _registry_key(source_type: str, schema_name: str) -> tuple[str, str]:
    """GitHub alone qualifies its schema rows (`owner/repo.issues`); emitters register the bare endpoint."""
    if source_type == ExternalDataSourceType.GITHUB.value:
        _, endpoint = github_split_schema_name(schema_name)
        return (source_type, endpoint)
    return (source_type, schema_name)


def get_signal_config(source_type: str, schema_name: str) -> SignalSourceTableConfig | None:
    return _SIGNAL_TABLE_CONFIGS.get(_registry_key(source_type, schema_name))


def is_signal_emission_registered(source_type: str, schema_name: str) -> bool:
    return _registry_key(source_type, schema_name) in _SIGNAL_TABLE_CONFIGS


def signal_configs_for(source_product: str, source_type: str) -> list[SignalSourceTableConfig]:
    return [
        config
        for config in _SIGNAL_TABLE_CONFIGS.values()
        if (config.source_product, config.source_type) == (source_product, source_type)
    ]


def warehouse_source_types_for(source_product: str, source_type: str) -> set[str]:
    """The warehouse source types whose schemas emit records for this signal source."""
    return {
        warehouse_source_type
        for (warehouse_source_type, _), config in _SIGNAL_TABLE_CONFIGS.items()
        if (config.source_product, config.source_type) == (source_product, source_type)
    }


def get_signal_source_identity(source_type: str, schema_name: str) -> tuple[str, str] | None:
    config = get_signal_config(source_type, schema_name)
    return (config.source_product, config.source_type) if config else None


def _register_all_emitters() -> None:
    # Tier-3 feedback / reviews
    from products.signals.backend.emission.aha_ideas import AHA_CONFIG
    from products.signals.backend.emission.ahrefs_site_audit_issues import AHREFS_SITE_AUDIT_ISSUES_CONFIG
    from products.signals.backend.emission.airbrake_groups import AIRBRAKE_CONFIG
    from products.signals.backend.emission.amazon_cloudwatch_alarm_history import AMAZON_CLOUDWATCH_ALARM_HISTORY_CONFIG
    from products.signals.backend.emission.app_store_connect_customer_reviews import APP_STORE_CONNECT_CONFIG
    from products.signals.backend.emission.appfigures_reviews import APPFIGURES_CONFIG
    from products.signals.backend.emission.appfollow_reviews import APPFOLLOW_CONFIG
    from products.signals.backend.emission.appsignal_anomaly_incidents import APPSIGNAL_ANOMALY_CONFIG
    from products.signals.backend.emission.appsignal_exception_incidents import APPSIGNAL_CONFIG
    from products.signals.backend.emission.appsignal_performance_incidents import APPSIGNAL_PERFORMANCE_CONFIG
    from products.signals.backend.emission.asana_tasks import ASANA_CONFIG
    from products.signals.backend.emission.asknicely_responses import ASKNICELY_CONFIG
    from products.signals.backend.emission.aws_guardduty_findings import AWS_GUARDDUTY_CONFIG
    from products.signals.backend.emission.aws_inspector_findings import AWS_INSPECTOR_CONFIG
    from products.signals.backend.emission.aws_macie_findings import AWS_MACIE_CONFIG
    from products.signals.backend.emission.aws_security_hub_findings import AWS_SECURITY_HUB_CONFIG
    from products.signals.backend.emission.azure_application_insights_exceptions import AZURE_EXCEPTIONS_CONFIG
    from products.signals.backend.emission.azure_devops_work_item_revisions import AZURE_DEVOPS_CONFIG
    from products.signals.backend.emission.beamer_feature_requests import BEAMER_CONFIG
    from products.signals.backend.emission.beamer_nps import BEAMER_NPS_CONFIG
    from products.signals.backend.emission.bettermode_posts import BETTERMODE_CONFIG
    from products.signals.backend.emission.betterstack_incidents import BETTERSTACK_CONFIG
    from products.signals.backend.emission.bigeye_issues import BIGEYE_CONFIG
    from products.signals.backend.emission.bing_webmaster_tools_crawl_issues import (
        BING_WEBMASTER_TOOLS_CRAWL_ISSUES_CONFIG,
    )
    from products.signals.backend.emission.bugherd_tasks import BUGHERD_CONFIG
    from products.signals.backend.emission.bugsnag_errors import BUGSNAG_CONFIG
    from products.signals.backend.emission.canny_posts import CANNY_CONFIG
    from products.signals.backend.emission.chameleon_responses import CHAMELEON_CONFIG
    from products.signals.backend.emission.checkly_error_groups import CHECKLY_CONFIG
    from products.signals.backend.emission.checkmarx_scan_results import CHECKMARX_CONFIG
    from products.signals.backend.emission.clickup_tasks import CLICKUP_CONFIG
    from products.signals.backend.emission.conversations_tickets import CONVERSATIONS_TICKETS_CONFIG
    from products.signals.backend.emission.cronitor_issues import CRONITOR_CONFIG
    from products.signals.backend.emission.cursor_bugbot_reviews import CURSOR_CONFIG
    from products.signals.backend.emission.datadog_error_issues import DATADOG_ERROR_ISSUES_CONFIG
    from products.signals.backend.emission.datadog_error_logs import DATADOG_ERROR_LOGS_CONFIG
    from products.signals.backend.emission.datadog_error_spans import DATADOG_ERROR_SPANS_CONFIG
    from products.signals.backend.emission.datadog_incidents import DATADOG_CONFIG
    from products.signals.backend.emission.datadog_monitor_alerts import DATADOG_MONITOR_ALERTS_CONFIG
    from products.signals.backend.emission.decagon_conversations import DECAGON_CONFIG
    from products.signals.backend.emission.discourse_posts import DISCOURSE_CONFIG
    from products.signals.backend.emission.dixa_conversations import DIXA_CONFIG
    from products.signals.backend.emission.dynamics365_cases import DYNAMICS365_CONFIG
    from products.signals.backend.emission.dynatrace_problems import DYNATRACE_CONFIG
    from products.signals.backend.emission.dynatrace_security_problems import DYNATRACE_SECURITY_CONFIG
    from products.signals.backend.emission.etsy_reviews import ETSY_CONFIG
    from products.signals.backend.emission.featurebase_posts import FEATUREBASE_CONFIG
    from products.signals.backend.emission.featurebase_survey_responses import FEATUREBASE_SURVEY_CONFIG
    from products.signals.backend.emission.firehydrant_alerts import FIREHYDRANT_ALERTS_CONFIG
    from products.signals.backend.emission.firehydrant_incidents import FIREHYDRANT_CONFIG
    from products.signals.backend.emission.formbricks_responses import FORMBRICKS_CONFIG
    from products.signals.backend.emission.freshdesk_tickets import FRESHDESK_CONFIG
    from products.signals.backend.emission.freshservice_tickets import FRESHSERVICE_CONFIG
    from products.signals.backend.emission.frill_ideas import FRILL_CONFIG
    from products.signals.backend.emission.front_conversations import FRONT_CONFIG
    from products.signals.backend.emission.g2_reviews import G2_CONFIG
    from products.signals.backend.emission.gainsight_px_survey_responses import GAINSIGHT_PX_CONFIG
    from products.signals.backend.emission.gitea_issues import GITEA_CONFIG
    from products.signals.backend.emission.gitguardian_secret_incidents import GITGUARDIAN_CONFIG
    from products.signals.backend.emission.github_code_scanning_alerts import GITHUB_CODE_SCANNING_ALERTS_CONFIG
    from products.signals.backend.emission.github_dependabot_alerts import GITHUB_DEPENDABOT_ALERTS_CONFIG
    from products.signals.backend.emission.github_issues import GITHUB_ISSUES_CONFIG
    from products.signals.backend.emission.github_secret_scanning_alerts import GITHUB_SECRET_SCANNING_ALERTS_CONFIG
    from products.signals.backend.emission.gitlab_issues import GITLAB_CONFIG
    from products.signals.backend.emission.google_play_console_error_issues import (
        GOOGLE_PLAY_CONSOLE_ERROR_ISSUES_CONFIG,
    )
    from products.signals.backend.emission.google_search_console_opportunities import GOOGLE_SEARCH_CONSOLE_CONFIG
    from products.signals.backend.emission.gorgias_tickets import GORGIAS_CONFIG
    from products.signals.backend.emission.grafana_irm_alert_groups import GRAFANA_IRM_ALERT_GROUPS_CONFIG
    from products.signals.backend.emission.grafana_irm_incidents import GRAFANA_IRM_CONFIG
    from products.signals.backend.emission.gumroad_product_reviews import GUMROAD_CONFIG
    from products.signals.backend.emission.helpscout_conversations import HELPSCOUT_CONFIG
    from products.signals.backend.emission.honeybadger_faults import HONEYBADGER_CONFIG
    from products.signals.backend.emission.hubspot_tickets import HUBSPOT_CONFIG
    from products.signals.backend.emission.incident_io_alerts import INCIDENT_IO_ALERTS_CONFIG
    from products.signals.backend.emission.incident_io_incidents import INCIDENT_IO_CONFIG
    from products.signals.backend.emission.infisical_secret_scanning_findings import INFISICAL_CONFIG
    from products.signals.backend.emission.instatus_incidents import INSTATUS_CONFIG
    from products.signals.backend.emission.intercom_conversations import INTERCOM_CONFIG
    from products.signals.backend.emission.intercom_tickets import INTERCOM_TICKETS_CONFIG
    from products.signals.backend.emission.jfrog_xray_violations import JFROG_XRAY_CONFIG
    from products.signals.backend.emission.jira_issues import JIRA_ISSUES_CONFIG
    from products.signals.backend.emission.judgeme_reviews_reviews import JUDGEME_REVIEWS_CONFIG
    from products.signals.backend.emission.kustomer_conversations import KUSTOMER_CONFIG
    from products.signals.backend.emission.lacework_alerts import LACEWORK_CONFIG
    from products.signals.backend.emission.langsmith_feedback import LANGSMITH_CONFIG
    from products.signals.backend.emission.linear_issues import LINEAR_ISSUES_CONFIG
    from products.signals.backend.emission.logicmonitor_alerts import LOGICMONITOR_ALERTS_CONFIG
    from products.signals.backend.emission.microsoft_defender_cloud_apps_alerts import (
        MICROSOFT_DEFENDER_CLOUD_APPS_CONFIG,
    )
    from products.signals.backend.emission.mintlify_feedback import MINTLIFY_CONFIG
    from products.signals.backend.emission.monday_items import MONDAY_CONFIG
    from products.signals.backend.emission.monte_carlo_alerts import MONTE_CARLO_CONFIG
    from products.signals.backend.emission.mux_errors import MUX_ERRORS_CONFIG
    from products.signals.backend.emission.newrelic_alert_issues import NEWRELIC_ALERT_ISSUES_CONFIG
    from products.signals.backend.emission.newrelic_errors import (
        NEWRELIC_JAVASCRIPT_ERRORS_CONFIG,
        NEWRELIC_TRANSACTION_ERRORS_CONFIG,
    )
    from products.signals.backend.emission.okendo_reviews import OKENDO_CONFIG
    from products.signals.backend.emission.opsgenie_alerts import OPSGENIE_CONFIG
    from products.signals.backend.emission.orca_security_alerts import ORCA_SECURITY_CONFIG
    from products.signals.backend.emission.pagerduty_incidents import PAGERDUTY_CONFIG
    from products.signals.backend.emission.pganalyze_issues import PGANALYZE_ISSUES_CONFIG
    from products.signals.backend.emission.plain_threads import PLAIN_CONFIG
    from products.signals.backend.emission.plane_work_items import PLANE_CONFIG
    from products.signals.backend.emission.productboard_notes import PRODUCTBOARD_CONFIG
    from products.signals.backend.emission.pylon_issues import PYLON_CONFIG
    from products.signals.backend.emission.qualtrics_survey_responses import QUALTRICS_CONFIG

    # Tier-2 security scanners
    from products.signals.backend.emission.rapid7_insightvm_vulnerabilities import RAPID7_INSIGHTVM_CONFIG
    from products.signals.backend.emission.raygun_error_groups import RAYGUN_CONFIG
    from products.signals.backend.emission.retently_feedback import RETENTLY_CONFIG
    from products.signals.backend.emission.roark_issues import ROARK_CONFIG
    from products.signals.backend.emission.rollbar_items import ROLLBAR_CONFIG
    from products.signals.backend.emission.rootly_alerts import ROOTLY_ALERTS_CONFIG
    from products.signals.backend.emission.rootly_incidents import ROOTLY_INCIDENTS_CONFIG
    from products.signals.backend.emission.semgrep_sast_findings import SEMGREP_CONFIG
    from products.signals.backend.emission.semgrep_sca_findings import SEMGREP_SCA_CONFIG
    from products.signals.backend.emission.semrush_site_audit_issue_details import (
        SEMRUSH_SITE_AUDIT_ISSUE_DETAILS_CONFIG,
    )
    from products.signals.backend.emission.sentinelone_threats import SENTINELONE_CONFIG
    from products.signals.backend.emission.sentry_issues import SENTRY_CONFIG
    from products.signals.backend.emission.sentry_user_feedback import SENTRY_FEEDBACK_CONFIG
    from products.signals.backend.emission.servicenow_incidents import SERVICENOW_CONFIG
    from products.signals.backend.emission.shortcut_stories import SHORTCUT_CONFIG
    from products.signals.backend.emission.sleekplan_posts import SLEEKPLAN_CONFIG
    from products.signals.backend.emission.snyk_issues import SNYK_CONFIG
    from products.signals.backend.emission.solarwinds_service_desk_incidents import SOLARWINDS_SERVICE_DESK_CONFIG
    from products.signals.backend.emission.sonarcloud_issues import SONARCLOUD_CONFIG
    from products.signals.backend.emission.sonarqube_issues import SONARQUBE_CONFIG
    from products.signals.backend.emission.splunk_observability_cloud_incidents import SPLUNK_OBSERVABILITY_CLOUD_CONFIG
    from products.signals.backend.emission.sprig_responses import SPRIG_CONFIG
    from products.signals.backend.emission.squadcast_incidents import SQUADCAST_CONFIG
    from products.signals.backend.emission.statuspage_incidents import STATUSPAGE_CONFIG
    from products.signals.backend.emission.surveymonkey_survey_responses import SURVEYMONKEY_CONFIG
    from products.signals.backend.emission.surveysparrow_responses import SURVEYSPARROW_CONFIG
    from products.signals.backend.emission.survicate_responses import SURVICATE_CONFIG
    from products.signals.backend.emission.tenable_vulnerability_management_vulnerabilities import (
        TENABLE_VULNERABILITY_MANAGEMENT_CONFIG,
    )
    from products.signals.backend.emission.trello_cards import TRELLO_CONFIG
    from products.signals.backend.emission.trigger_dev_errors import TRIGGER_DEV_CONFIG
    from products.signals.backend.emission.trustpilot_product_reviews import TRUSTPILOT_PRODUCT_REVIEWS_CONFIG
    from products.signals.backend.emission.trustpilot_service_reviews import TRUSTPILOT_CONFIG
    from products.signals.backend.emission.typeform_responses import TYPEFORM_CONFIG
    from products.signals.backend.emission.uptimerobot_incidents import UPTIMEROBOT_CONFIG
    from products.signals.backend.emission.usersnap_feedbacks import USERSNAP_CONFIG
    from products.signals.backend.emission.uservoice_nps_ratings import USERVOICE_NPS_CONFIG
    from products.signals.backend.emission.uservoice_suggestions import USERVOICE_CONFIG
    from products.signals.backend.emission.veracode_findings import VERACODE_CONFIG
    from products.signals.backend.emission.veracode_sca_findings import VERACODE_SCA_CONFIG
    from products.signals.backend.emission.vitally_conversations import VITALLY_CONFIG
    from products.signals.backend.emission.vitally_nps_responses import VITALLY_NPS_CONFIG
    from products.signals.backend.emission.woocommerce_product_reviews import WOOCOMMERCE_CONFIG
    from products.signals.backend.emission.wrike_tasks import WRIKE_CONFIG
    from products.signals.backend.emission.xmatters_incidents import XMATTERS_CONFIG
    from products.signals.backend.emission.yotpo_reviews import YOTPO_CONFIG
    from products.signals.backend.emission.zendesk_tickets import ZENDESK_TICKETS_CONFIG
    from products.signals.backend.emission.zenduty_incidents import ZENDUTY_CONFIG
    from products.signals.backend.emission.zoho_crm_cases import ZOHO_CRM_CONFIG

    register_signal_source(ExternalDataSourceType.ZENDESK, "tickets", ZENDESK_TICKETS_CONFIG)
    register_signal_source(ExternalDataSourceType.GITHUB, "issues", GITHUB_ISSUES_CONFIG)
    register_signal_source(ExternalDataSourceType.GITHUB, "dependabot_alerts", GITHUB_DEPENDABOT_ALERTS_CONFIG)
    register_signal_source(ExternalDataSourceType.GITHUB, "code_scanning_alerts", GITHUB_CODE_SCANNING_ALERTS_CONFIG)
    register_signal_source(
        ExternalDataSourceType.GITHUB, "secret_scanning_alerts", GITHUB_SECRET_SCANNING_ALERTS_CONFIG
    )
    register_signal_source(ExternalDataSourceType.LINEAR, "issues", LINEAR_ISSUES_CONFIG)
    register_signal_source(ExternalDataSourceType.JIRA, "issues", JIRA_ISSUES_CONFIG)
    register_signal_source(ExternalDataSourceType.PGANALYZE, "issues", PGANALYZE_ISSUES_CONFIG)
    register_signal_source(InternalSourceType.CONVERSATIONS, "tickets", CONVERSATIONS_TICKETS_CONFIG)
    # Tier-1 support / helpdesk (record kind: ticket)
    register_signal_source(ExternalDataSourceType.FRESHDESK, "tickets", FRESHDESK_CONFIG)
    register_signal_source(ExternalDataSourceType.FRESHSERVICE, "tickets", FRESHSERVICE_CONFIG)
    register_signal_source(ExternalDataSourceType.FRONT, "conversations", FRONT_CONFIG)
    register_signal_source(ExternalDataSourceType.GORGIAS, "tickets", GORGIAS_CONFIG)
    register_signal_source(ExternalDataSourceType.KUSTOMER, "conversations", KUSTOMER_CONFIG)
    register_signal_source(ExternalDataSourceType.DIXA, "conversations", DIXA_CONFIG)
    register_signal_source(ExternalDataSourceType.PLAIN, "threads", PLAIN_CONFIG)
    # Tier-1 issue trackers (record kind: issue)
    register_signal_source(ExternalDataSourceType.GITLAB, "issues", GITLAB_CONFIG)
    register_signal_source(ExternalDataSourceType.GITEA, "issues", GITEA_CONFIG)
    register_signal_source(ExternalDataSourceType.SHORTCUT, "stories", SHORTCUT_CONFIG)
    register_signal_source(ExternalDataSourceType.CLICKUP, "tasks", CLICKUP_CONFIG)
    register_signal_source(ExternalDataSourceType.WRIKE, "tasks", WRIKE_CONFIG)
    register_signal_source(ExternalDataSourceType.TRELLO, "cards", TRELLO_CONFIG)
    register_signal_source(ExternalDataSourceType.BUGHERD, "Tasks", BUGHERD_CONFIG)
    # Tier-1 error tracking (record kind: issue)
    register_signal_source(ExternalDataSourceType.SENTRY, "issues", SENTRY_CONFIG)
    register_signal_source(ExternalDataSourceType.ROLLBAR, "items", ROLLBAR_CONFIG)
    register_signal_source(ExternalDataSourceType.BUGSNAG, "errors", BUGSNAG_CONFIG)
    register_signal_source(ExternalDataSourceType.HONEYBADGER, "faults", HONEYBADGER_CONFIG)
    register_signal_source(ExternalDataSourceType.RAYGUN, "error_groups", RAYGUN_CONFIG)
    register_signal_source(ExternalDataSourceType.DATADOG, "error_tracking_issues", DATADOG_ERROR_ISSUES_CONFIG)
    register_signal_source(ExternalDataSourceType.DATADOG, "error_spans", DATADOG_ERROR_SPANS_CONFIG)
    register_signal_source(ExternalDataSourceType.DATADOG, "error_logs", DATADOG_ERROR_LOGS_CONFIG)
    register_signal_source(ExternalDataSourceType.DATADOG, "incidents", DATADOG_CONFIG)
    register_signal_source(ExternalDataSourceType.DATADOG, "monitor_alerts", DATADOG_MONITOR_ALERTS_CONFIG)
    # Tier-2 security scanners (record kind: scanner_finding)
    register_signal_source(ExternalDataSourceType.SNYK, "issues", SNYK_CONFIG)
    register_signal_source(ExternalDataSourceType.SONARQUBE, "issues", SONARQUBE_CONFIG)
    register_signal_source(ExternalDataSourceType.SEMGREP, "sast_findings", SEMGREP_CONFIG)
    register_signal_source(ExternalDataSourceType.RAPID7INSIGHTVM, "vulnerabilities", RAPID7_INSIGHTVM_CONFIG)
    # Tier-3 product feedback / feature requests (record kind: feedback)
    register_signal_source(ExternalDataSourceType.FEATUREBASE, "posts", FEATUREBASE_CONFIG)
    register_signal_source(ExternalDataSourceType.FRILL, "ideas", FRILL_CONFIG)
    register_signal_source(ExternalDataSourceType.AHA, "ideas", AHA_CONFIG)
    register_signal_source(ExternalDataSourceType.USERVOICE, "suggestions", USERVOICE_CONFIG)
    register_signal_source(ExternalDataSourceType.PRODUCTBOARD, "notes", PRODUCTBOARD_CONFIG)
    register_signal_source(ExternalDataSourceType.CANNY, "posts", CANNY_CONFIG)
    register_signal_source(ExternalDataSourceType.ASKNICELY, "responses", ASKNICELY_CONFIG)
    register_signal_source(ExternalDataSourceType.RETENTLY, "feedback", RETENTLY_CONFIG)
    # Tier-3 reviews (record kind: review)
    register_signal_source(ExternalDataSourceType.APPFIGURES, "reviews", APPFIGURES_CONFIG)
    register_signal_source(ExternalDataSourceType.APPFOLLOW, "reviews", APPFOLLOW_CONFIG)
    register_signal_source(ExternalDataSourceType.JUDGEMEREVIEWS, "reviews", JUDGEME_REVIEWS_CONFIG)
    # OAuth-connected support sources (record kind: ticket)
    register_signal_source(ExternalDataSourceType.INTERCOM, "conversations", INTERCOM_CONFIG)
    register_signal_source(ExternalDataSourceType.HUBSPOT, "tickets", HUBSPOT_CONFIG)
    # CRM case tools (record kind: ticket)
    register_signal_source(ExternalDataSourceType.DYNAMICS365, "Cases", DYNAMICS365_CONFIG)
    register_signal_source(ExternalDataSourceType.ZOHOCRM, "Cases", ZOHO_CRM_CONFIG)
    # Tier-2 support tools (record kind: ticket)
    register_signal_source(ExternalDataSourceType.HELPSCOUT, "conversations", HELPSCOUT_CONFIG)
    register_signal_source(ExternalDataSourceType.DECAGON, "conversations", DECAGON_CONFIG)
    register_signal_source(ExternalDataSourceType.VITALLY, "Conversations", VITALLY_CONFIG)
    register_signal_source(ExternalDataSourceType.INTERCOM, "tickets", INTERCOM_TICKETS_CONFIG)
    register_signal_source(ExternalDataSourceType.PYLON, "issues", PYLON_CONFIG)
    # Search analytics (record kind: search_opportunity)
    register_signal_source(
        ExternalDataSourceType.GOOGLESEARCHCONSOLE, "search_analytics_by_query_page", GOOGLE_SEARCH_CONSOLE_CONFIG
    )
    # SEO site audits (record kind: search_opportunity)
    register_signal_source(
        ExternalDataSourceType.BINGWEBMASTERTOOLS, "crawl_issues", BING_WEBMASTER_TOOLS_CRAWL_ISSUES_CONFIG
    )
    register_signal_source(ExternalDataSourceType.AHREFS, "site_audit_issues", AHREFS_SITE_AUDIT_ISSUES_CONFIG)
    register_signal_source(
        ExternalDataSourceType.SEMRUSH, "site_audit_issue_details", SEMRUSH_SITE_AUDIT_ISSUE_DETAILS_CONFIG
    )
    # Incident management / on-call (record kind: incident)
    register_signal_source(ExternalDataSourceType.PAGERDUTY, "incidents", PAGERDUTY_CONFIG)
    register_signal_source(ExternalDataSourceType.OPSGENIE, "alerts", OPSGENIE_CONFIG)
    register_signal_source(ExternalDataSourceType.INCIDENTIO, "incidents", INCIDENT_IO_CONFIG)
    register_signal_source(ExternalDataSourceType.FIREHYDRANT, "incidents", FIREHYDRANT_CONFIG)
    register_signal_source(ExternalDataSourceType.SQUADCAST, "incidents", SQUADCAST_CONFIG)
    register_signal_source(ExternalDataSourceType.SERVICENOW, "incidents", SERVICENOW_CONFIG)
    register_signal_source(ExternalDataSourceType.SOLARWINDSSERVICEDESK, "incidents", SOLARWINDS_SERVICE_DESK_CONFIG)
    register_signal_source(ExternalDataSourceType.GRAFANAIRM, "incidents", GRAFANA_IRM_CONFIG)
    register_signal_source(ExternalDataSourceType.XMATTERS, "incidents", XMATTERS_CONFIG)
    register_signal_source(ExternalDataSourceType.BETTERSTACK, "incidents", BETTERSTACK_CONFIG)
    register_signal_source(ExternalDataSourceType.DYNATRACE, "problems", DYNATRACE_CONFIG)
    register_signal_source(ExternalDataSourceType.STATUSPAGE, "incidents", STATUSPAGE_CONFIG)
    register_signal_source(ExternalDataSourceType.CRONITOR, "issues", CRONITOR_CONFIG)
    register_signal_source(ExternalDataSourceType.INSTATUS, "incidents", INSTATUS_CONFIG)
    register_signal_source(ExternalDataSourceType.ROOTLY, "incidents", ROOTLY_INCIDENTS_CONFIG)
    register_signal_source(ExternalDataSourceType.ZENDUTY, "incidents", ZENDUTY_CONFIG)
    register_signal_source(
        ExternalDataSourceType.SPLUNKOBSERVABILITYCLOUD, "incidents", SPLUNK_OBSERVABILITY_CLOUD_CONFIG
    )
    register_signal_source(ExternalDataSourceType.UPTIMEROBOT, "incidents", UPTIMEROBOT_CONFIG)
    # On-call alert tables have their own toggle, apart from the vendor's incident toggle (record kind: incident)
    register_signal_source(ExternalDataSourceType.ROOTLY, "alerts", ROOTLY_ALERTS_CONFIG)
    register_signal_source(ExternalDataSourceType.INCIDENTIO, "alerts", INCIDENT_IO_ALERTS_CONFIG)
    register_signal_source(ExternalDataSourceType.FIREHYDRANT, "alerts", FIREHYDRANT_ALERTS_CONFIG)
    register_signal_source(ExternalDataSourceType.GRAFANAIRM, "alert_groups", GRAFANA_IRM_ALERT_GROUPS_CONFIG)
    # Work trackers (record kind: issue)
    register_signal_source(ExternalDataSourceType.ASANA, "tasks", ASANA_CONFIG)
    register_signal_source(ExternalDataSourceType.MONDAY, "items", MONDAY_CONFIG)
    register_signal_source(ExternalDataSourceType.PLANE, "work_items", PLANE_CONFIG)
    register_signal_source(ExternalDataSourceType.AZUREDEVOPS, "work_item_revisions", AZURE_DEVOPS_CONFIG)
    # Data quality / observability (record kind: incident)
    register_signal_source(ExternalDataSourceType.MONTECARLO, "alerts", MONTE_CARLO_CONFIG)
    register_signal_source(ExternalDataSourceType.BIGEYE, "Issues", BIGEYE_CONFIG)
    # Tier-2 security tools (record kind: scanner_finding)
    register_signal_source(ExternalDataSourceType.LACEWORK, "alerts", LACEWORK_CONFIG)
    register_signal_source(ExternalDataSourceType.ORCASECURITY, "alerts", ORCA_SECURITY_CONFIG)
    register_signal_source(
        ExternalDataSourceType.TENABLEVULNERABILITYMANAGEMENT,
        "vulnerabilities",
        TENABLE_VULNERABILITY_MANAGEMENT_CONFIG,
    )
    # Error monitors (record kind: issue)
    register_signal_source(ExternalDataSourceType.TRIGGERDEV, "errors", TRIGGER_DEV_CONFIG)
    register_signal_source(ExternalDataSourceType.CHECKLY, "error_groups", CHECKLY_CONFIG)
    register_signal_source(ExternalDataSourceType.ROARK, "issue", ROARK_CONFIG)
    # Community, survey and docs feedback (record kind: feedback)
    register_signal_source(ExternalDataSourceType.SLEEKPLAN, "Posts", SLEEKPLAN_CONFIG)
    register_signal_source(ExternalDataSourceType.BETTERMODE, "posts", BETTERMODE_CONFIG)
    register_signal_source(ExternalDataSourceType.DISCOURSE, "posts", DISCOURSE_CONFIG)
    register_signal_source(ExternalDataSourceType.MINTLIFY, "feedback", MINTLIFY_CONFIG)
    register_signal_source(ExternalDataSourceType.LANGSMITH, "feedback", LANGSMITH_CONFIG)
    register_signal_source(ExternalDataSourceType.SPRIG, "Responses", SPRIG_CONFIG)
    register_signal_source(ExternalDataSourceType.GAINSIGHTPX, "survey_responses", GAINSIGHT_PX_CONFIG)
    # Tier-2 surveys (record kind: feedback)
    register_signal_source(ExternalDataSourceType.USERSNAP, "feedbacks", USERSNAP_CONFIG)
    register_signal_source(ExternalDataSourceType.TYPEFORM, "responses", TYPEFORM_CONFIG)
    register_signal_source(ExternalDataSourceType.QUALTRICS, "survey_responses", QUALTRICS_CONFIG)
    register_signal_source(ExternalDataSourceType.SURVEYMONKEY, "survey_responses", SURVEYMONKEY_CONFIG)
    register_signal_source(ExternalDataSourceType.FORMBRICKS, "responses", FORMBRICKS_CONFIG)
    register_signal_source(ExternalDataSourceType.SURVICATE, "responses", SURVICATE_CONFIG)
    register_signal_source(ExternalDataSourceType.SURVEYSPARROW, "responses", SURVEYSPARROW_CONFIG)
    # Business and product reviews (record kind: review)
    register_signal_source(ExternalDataSourceType.TRUSTPILOT, "service_reviews", TRUSTPILOT_CONFIG)
    register_signal_source(ExternalDataSourceType.OKENDO, "reviews", OKENDO_CONFIG)
    # Feedback, NPS and review tools (record kinds: feedback, review)
    register_signal_source(ExternalDataSourceType.BEAMER, "feature_requests", BEAMER_CONFIG)
    register_signal_source(ExternalDataSourceType.BEAMER, "nps", BEAMER_NPS_CONFIG)
    register_signal_source(ExternalDataSourceType.CHAMELEON, "responses", CHAMELEON_CONFIG)
    register_signal_source(ExternalDataSourceType.FEATUREBASE, "survey_responses", FEATUREBASE_SURVEY_CONFIG)
    register_signal_source(ExternalDataSourceType.USERVOICE, "nps_ratings", USERVOICE_NPS_CONFIG)
    register_signal_source(ExternalDataSourceType.VITALLY, "NPS_Responses", VITALLY_NPS_CONFIG)
    register_signal_source(ExternalDataSourceType.ETSY, "reviews", ETSY_CONFIG)
    register_signal_source(ExternalDataSourceType.G2, "reviews", G2_CONFIG)
    register_signal_source(ExternalDataSourceType.GUMROAD, "product_reviews", GUMROAD_CONFIG)
    register_signal_source(ExternalDataSourceType.TRUSTPILOT, "product_reviews", TRUSTPILOT_PRODUCT_REVIEWS_CONFIG)
    register_signal_source(ExternalDataSourceType.WOOCOMMERCE, "product_reviews", WOOCOMMERCE_CONFIG)
    register_signal_source(ExternalDataSourceType.YOTPO, "reviews", YOTPO_CONFIG)
    # Cloud security (record kind: scanner_finding)
    register_signal_source(ExternalDataSourceType.AWSSECURITYHUB, "findings", AWS_SECURITY_HUB_CONFIG)
    register_signal_source(ExternalDataSourceType.AWSGUARDDUTY, "findings", AWS_GUARDDUTY_CONFIG)
    register_signal_source(ExternalDataSourceType.AWSINSPECTOR, "findings", AWS_INSPECTOR_CONFIG)
    register_signal_source(
        ExternalDataSourceType.MICROSOFTDEFENDERCLOUDAPPS, "alerts", MICROSOFT_DEFENDER_CLOUD_APPS_CONFIG
    )
    # Tier-2 errors and code review (record kind: issue)
    register_signal_source(
        ExternalDataSourceType.GOOGLEPLAYCONSOLE, "error_issues", GOOGLE_PLAY_CONSOLE_ERROR_ISSUES_CONFIG
    )
    register_signal_source(ExternalDataSourceType.AZUREAPPLICATIONINSIGHTS, "exceptions", AZURE_EXCEPTIONS_CONFIG)
    register_signal_source(ExternalDataSourceType.APPSIGNAL, "exception_incidents", APPSIGNAL_CONFIG)
    register_signal_source(ExternalDataSourceType.CURSOR, "bugbot_reviews", CURSOR_CONFIG)
    # Monitoring alerts and error tracking. New Relic and AppSignal keep one record kind per product,
    # so one inbox toggle covers every table of the product.
    register_signal_source(ExternalDataSourceType.NEWRELIC, "alert_issues", NEWRELIC_ALERT_ISSUES_CONFIG)
    register_signal_source(ExternalDataSourceType.NEWRELIC, "javascript_errors", NEWRELIC_JAVASCRIPT_ERRORS_CONFIG)
    register_signal_source(ExternalDataSourceType.NEWRELIC, "transaction_errors", NEWRELIC_TRANSACTION_ERRORS_CONFIG)
    register_signal_source(ExternalDataSourceType.APPSIGNAL, "performance_incidents", APPSIGNAL_PERFORMANCE_CONFIG)
    register_signal_source(ExternalDataSourceType.APPSIGNAL, "anomaly_incidents", APPSIGNAL_ANOMALY_CONFIG)
    register_signal_source(
        ExternalDataSourceType.AMAZONCLOUDWATCH, "alarm_history", AMAZON_CLOUDWATCH_ALARM_HISTORY_CONFIG
    )
    register_signal_source(ExternalDataSourceType.LOGICMONITOR, "alerts", LOGICMONITOR_ALERTS_CONFIG)
    register_signal_source(ExternalDataSourceType.AIRBRAKE, "groups", AIRBRAKE_CONFIG)
    register_signal_source(ExternalDataSourceType.MUX, "errors", MUX_ERRORS_CONFIG)
    # Tier-2 code, secret and cloud security scanners (record kind: scanner_finding)
    register_signal_source(ExternalDataSourceType.SONARCLOUD, "issues", SONARCLOUD_CONFIG)
    register_signal_source(ExternalDataSourceType.CHECKMARX, "scan_results", CHECKMARX_CONFIG)
    register_signal_source(ExternalDataSourceType.VERACODE, "findings", VERACODE_CONFIG)
    register_signal_source(ExternalDataSourceType.VERACODE, "sca_findings", VERACODE_SCA_CONFIG)
    register_signal_source(ExternalDataSourceType.SEMGREP, "sca_findings", SEMGREP_SCA_CONFIG)
    register_signal_source(ExternalDataSourceType.GITGUARDIAN, "secret_incidents", GITGUARDIAN_CONFIG)
    register_signal_source(ExternalDataSourceType.INFISICAL, "secret_scanning_findings", INFISICAL_CONFIG)
    register_signal_source(ExternalDataSourceType.AWSMACIE, "findings", AWS_MACIE_CONFIG)
    register_signal_source(ExternalDataSourceType.SENTINELONE, "threats", SENTINELONE_CONFIG)
    register_signal_source(ExternalDataSourceType.JFROGARTIFACTORY, "xray_violations", JFROG_XRAY_CONFIG)
    register_signal_source(ExternalDataSourceType.DYNATRACE, "security_problems", DYNATRACE_SECURITY_CONFIG)
    # App reviews and error-report feedback. Sentry feedback is its own product so the Sentry
    # issues toggle stays independent.
    register_signal_source(ExternalDataSourceType.APPSTORECONNECT, "customer_reviews", APP_STORE_CONNECT_CONFIG)
    register_signal_source(ExternalDataSourceType.SENTRY, "project_user_feedback", SENTRY_FEEDBACK_CONFIG)


_register_all_emitters()
