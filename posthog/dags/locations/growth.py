import dagster

from posthog.dags import workload_trust_policy_service_accounts

from products.growth.dags import (
    ai_enrichment,
    custom_product_push_campaigns,
    github_sdk_versions,
    identity_matching,
    oauth,
    product_push_campaigns,
    sdk_versions_rollup,
    team_production_event_activation,
)

from . import loggers, resources

jobs = [
    oauth.oauth_clear_expired_oauth_tokens_job,
    oauth.oauth_clear_stale_oauth_applications_job,
    github_sdk_versions.cache_github_sdk_versions_job,
    team_production_event_activation.detect_first_team_production_event_job,
    product_push_campaigns.product_push_campaigns_job,
    ai_enrichment.ai_enrichment_job,
    sdk_versions_rollup.sdk_versions_daily_rollup.job,
    # Manual-run only: growth names the organizations, product, and window per run.
    custom_product_push_campaigns.custom_product_push_campaigns_job,
    # Manual-run only: links each workload trust policy without a service account to a new one.
    workload_trust_policy_service_accounts.backfill_workload_trust_policy_service_accounts_job,
]
schedules = [
    oauth.oauth_clear_expired_oauth_tokens_schedule,
    oauth.oauth_clear_stale_oauth_applications_schedule,
    github_sdk_versions.cache_github_sdk_versions_schedule,
    team_production_event_activation.detect_first_team_production_event_schedule,
    product_push_campaigns.product_push_campaigns_schedule,
    ai_enrichment.ai_enrichment_schedule,
    sdk_versions_rollup.sdk_versions_daily_rollup.schedule,
]
# Identity matching processes internal PostHog data that only exists on Cloud US (team 2),
# so the job is not registered on Cloud EU.
if identity_matching.is_identity_matching_registered():
    jobs.append(identity_matching.identity_matching_job)

defs = dagster.Definitions(
    jobs=jobs,
    schedules=schedules,
    loggers=loggers,
    resources=resources,
)
