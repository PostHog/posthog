# Web app specific settings/middleware/apps setup
import os
import json
from datetime import datetime, timedelta

from django.core.exceptions import ImproperlyConfigured

import structlog
from corsheaders.defaults import default_headers
from whitenoise.compress import Compressor

from posthog.openapi.enum_names import ChoicesEnumNameOverrides
from posthog.run_mode import derive_run_mode
from posthog.scopes.exposure import get_scope_descriptions
from posthog.settings.base_variables import BASE_DIR, CLOUD_DEPLOYMENT, DEBUG, TEST
from posthog.settings.utils import generate_rsa_private_key_pem, get_from_env, get_list, str_to_bool
from posthog.utils_cors import CORS_ALLOWED_TRACING_HEADERS

logger = structlog.get_logger(__name__)

####
# Deprecated insight `dashboards` field: session-authenticated callers always need to opt in with
# `include_dashboards`. While False, API-token callers still receive the field; flipping to True
# enforces the opt-in for them too. Env-toggleable so token enforcement can be reverted without a
# code change.
INSIGHT_DASHBOARDS_OPT_IN_ENFORCED = get_from_env("INSIGHT_DASHBOARDS_OPT_IN_ENFORCED", False, type_cast=str_to_bool)

####
# django-axes

# lockout after too many attempts
AXES_ENABLED = get_from_env("AXES_ENABLED", not TEST, type_cast=str_to_bool)
AXES_HANDLER = "axes.handlers.cache.AxesCacheHandler"
AXES_FAILURE_LIMIT = get_from_env("AXES_FAILURE_LIMIT", 30, type_cast=int)
AXES_COOLOFF_TIME = timedelta(minutes=10)
AXES_LOCKOUT_CALLABLE = "posthog.api.authentication.axes_locked_out"
AXES_IPWARE_META_PRECEDENCE_ORDER = ["HTTP_X_FORWARDED_FOR", "REMOTE_ADDR"]
# Keep legacy 403 status code for lockouts (django-axes 6.0+ defaults to 429)
AXES_HTTP_RESPONSE_CODE = 403

####
# Application definition

# TODO: Automatically generate these like we do for the frontend
# NOTE: `hogli product:bootstrap` adds a new product here; Hoglint needs no per-product entry
PRODUCTS_APPS = [
    "products.account_audits.backend.apps.AccountAuditsConfig",
    "products.ai_training.backend.apps.AiTrainingConfig",
    "products.ml_inference.backend.apps.MlInferenceConfig",
    "products.analytics_platform.backend.apps.AnalyticsPlatformConfig",
    "products.early_access_features.backend.apps.EarlyAccessFeaturesConfig",
    "products.tasks.backend.apps.TasksConfig",
    "products.canvas.backend.apps.CanvasConfig",
    "products.stamphog.backend.apps.StamphogConfig",
    "products.knowledge_writer.backend.apps.KnowledgeWriterConfig",
    "products.highlights.backend.apps.HighlightsConfig",
    "products.board_specs.backend.apps.BoardSpecsConfig",
    "products.today.backend.apps.TodayConfig",
    "products.ui_customization.backend.apps.UiCustomizationConfig",
    "products.links.backend.apps.LinksConfig",
    "products.field_notes.backend.apps.FieldNotesConfig",
    "products.aeo.backend.apps.AEOConfig",
    "products.revenue_analytics.backend.apps.RevenueAnalyticsConfig",
    "products.user_interviews.backend.apps.UserInterviewsConfig",
    "products.ai_observability.backend.apps.AIObservabilityConfig",
    "products.ai_gateway.backend.apps.AiGatewayConfig",
    "products.llm_analytics.backend.apps.LlmAnalyticsConfig",
    "products.skills.backend.apps.SkillsConfig",
    "products.endpoints.backend.apps.EndpointsConfig",
    "products.marketing_analytics.backend.apps.MarketingAnalyticsConfig",
    "products.error_tracking.backend.apps.ErrorTrackingConfig",
    "products.notebooks.backend.apps.NotebooksConfig",
    "products.surveys.backend.apps.SurveysConfig",
    "products.data_warehouse.backend.apps.DataWarehouseConfig",
    "products.managed_warehouse.backend.apps.ManagedWarehouseConfig",
    "products.data_modeling.backend.apps.DataModelingConfig",
    "products.live_debugger.backend.apps.LiveDebuggerConfig",
    "products.experiments.backend.apps.ExperimentsConfig",
    "products.feature_flags.backend.apps.FeatureFlagsConfig",
    "products.customer_analytics.backend.apps.CustomerAnalyticsConfig",
    "products.conversations.backend.apps.ConversationsConfig",
    "products.slack_app.backend.apps.SlackAppConfig",
    "products.product_tours.backend.apps.ProductToursConfig",
    "products.workflows.backend.apps.WorkflowsConfig",
    "products.cdp.backend.apps.CdpConfig",
    "products.posthog_ai.backend.apps.PosthogAiConfig",
    "products.signals.backend.apps.SignalsConfig",
    "products.visual_review.backend.apps.VisualReviewConfig",
    "products.release.backend.apps.ReleaseConfig",
    "products.replay_vision.backend.apps.ReplayVisionConfig",
    "products.mcp_store.backend.apps.McpStoreConfig",
    "products.event_definitions.backend.apps.EventDefinitionsConfig",
    "products.review_hog.backend.apps.ReviewHogConfig",
    "products.logs.backend.apps.LogsConfig",
    "products.billing_alerts.backend.apps.BillingAlertsConfig",
    "products.context_layer.backend.apps.ContextLayerAppConfig",
    "products.tracing.backend.apps.TracingConfig",
    "products.metrics.backend.apps.MetricsConfig",
    "products.apm.backend.apps.ApmConfig",
    "products.notifications.backend.apps.NotificationsConfig",
    "products.cross_project_dashboards.backend.apps.CrossProjectDashboardsConfig",
    "products.dashboards.backend.apps.DashboardsConfig",
    "products.messaging.backend.apps.MessagingConfig",
    "products.mcp_analytics.backend.apps.McpAnalyticsConfig",
    "products.mcp_registry.backend.apps.McpRegistryConfig",
    "products.platform_features.backend.apps.PlatformFeaturesConfig",
    "products.streamlit_apps.backend.apps.StreamlitAppsConfig",
    "products.legal_documents.backend.apps.LegalDocumentsConfig",
    "products.commands.backend.apps.CommandsConfig",
    "products.access_control.backend.apps.AccessControlConfig",
    "products.warehouse_sources_queue.backend.apps.WarehouseSourcesQueueConfig",
    "products.business_knowledge.backend.apps.BusinessKnowledgeConfig",
    "products.web_analytics.backend.apps.WebAnalyticsConfig",
    "products.warehouse_sources.backend.apps.WarehouseSourcesConfig",
    "products.data_tools.backend.apps.DataToolsConfig",
    "products.alerts.backend.apps.AlertsConfig",
    "products.alerts_platform.backend.apps.AlertsPlatformConfig",
    "products.actions.backend.apps.ActionsConfig",
    "products.autoresearch.backend.apps.AutoresearchConfig",
    "products.product_analytics.backend.apps.ProductAnalyticsConfig",
    "products.wizard.backend.apps.WizardConfig",
    "products.exports.backend.apps.ExportsConfig",
    "products.annotations.backend.apps.AnnotationsConfig",
    "products.batch_exports.backend.apps.BatchExportsConfig",
    "products.engineering_analytics.backend.apps.EngineeringAnalyticsConfig",
    "products.managed_migrations.backend.apps.ManagedMigrationsConfig",
    "products.session_replay.backend.apps.ReplayConfig",
    "products.cohorts.backend.apps.CohortsConfig",
    "products.growth.backend.apps.GrowthConfig",
    "products.reminders.backend.apps.RemindersConfig",
    "products.approvals.backend.apps.ApprovalsConfig",
    "products.pulse.backend.apps.PulseConfig",
    "products.data_catalog.backend.apps.DataCatalogConfig",
    "products.data_quality.backend.apps.DataQualityConfig",
    "products.security.backend.apps.SecurityConfig",
    "products.webmcp.backend.apps.WebmcpConfig",
    "products.warehouse_suggestions.backend.apps.WarehouseSuggestionsConfig",
    "products.groups.backend.apps.GroupsConfig",
    "products.subscriptions.backend.apps.SubscriptionsConfig",
    "products.uptime_monitoring.backend.apps.UptimeMonitoringConfig",
    "products.authorization.backend.apps.AuthorizationConfig",
    "products.agent_transcripts.backend.apps.AgentTranscriptsConfig",
]

INSTALLED_APPS = [
    "whitenoise.runserver_nostatic",  # makes sure that whitenoise handles static files in development
    # `SimpleAdminConfig` skips Django's eager `autodiscover_modules('admin')` at
    # startup. We invoke autodiscover ourselves from `register_all_admin()` (called by
    # the admin URL conf in `ee/urls.py`, and by `LazyAdminRegistry`), which keeps
    # every product/admin import out of `django.setup()`.
    "django.contrib.admin.apps.SimpleAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    # Replaces django.contrib.sessions: a custom session model on the same django_session table
    # (see posthog/session). SessionMiddleware still works without the contrib app installed.
    "posthog.session",
    "django.contrib.messages",
    "django.contrib.postgres",
    "django.contrib.staticfiles",
    "posthog.apps.PostHogConfig",
    "rest_framework",
    "loginas",
    "corsheaders",
    "social_django",
    "django_filters",
    "axes",
    "django_structlog",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    *PRODUCTS_APPS,
    "django_otp",
    "django_otp.plugins.otp_static",
    "django_otp.plugins.otp_totp",
    # 'django_otp.plugins.otp_email',  # <- if you want email capability.
    # See above for automatically generated apps for all of our products
    "two_factor",
    # 'two_factor.plugins.phonenumber',  # <- if you want phone number capability.
    # 'two_factor.plugins.email',  # <- if you want email capability.
    # 'two_factor.plugins.yubikey',  # <- for yubikey capability.
    "oauth2_provider",
    "django_admin_inline_paginator",
]

_UNVERSIONED_STATIC_MIDDLEWARE = (
    ["posthog.middleware.UnversionedStaticPathMiddleware"] if derive_run_mode(CLOUD_DEPLOYMENT, DEBUG).is_hobby else []
)

MIDDLEWARE = [
    "django_prometheus.middleware.PrometheusBeforeMiddleware",
    # Outside every middleware that can swap the response, so the deferred work rides on the one sent.
    "posthog.after_response.AfterResponseMiddleware",
    # Outside every middleware that can answer early (IP allowlist, CSRF, auth, IP restrictions),
    # so the build skew counter sees the status of each API response the client receives.
    "posthog.client_build_middleware.ClientBuildSkewMiddleware",
    # Outside the same middleware, so hog gets its notices on every answer, an early refusal included.
    "posthog.cli_notices.CliNoticeMiddleware",
    "posthog.gzip_middleware.ScopedGZipMiddleware",
    # Must precede per_request_logging_context_middleware, the only client-IP reader that runs on
    # the request path. AllowIPMiddleware and axes read the IP at or after the view.
    "posthog.middleware.ManagedProxyClientIPMiddleware",
    "posthog.middleware.per_request_logging_context_middleware",
    "django_structlog.middlewares.RequestMiddleware",
    "posthog.middleware.Fix204Middleware",
    # Above every middleware that can answer without calling the view, such as the HTTPS
    # redirect from SecurityMiddleware, so those responses carry the noindex header too.
    "posthog.robots_tag_middleware.RobotsTagMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "posthog.middleware.OAuthCoopMiddleware",
    # NOTE: we need healthcheck high up to avoid hitting middlewares that may be
    # using dependencies that the healthcheck should be checking. It should be
    # ok below the above middlewares however.
    "posthog.health.healthcheck_middleware",
    "posthog.middleware.ShortCircuitMiddleware",
    "posthog.middleware.AllowIPMiddleware",
    *_UNVERSIONED_STATIC_MIDDLEWARE,  # Must precede WhiteNoise — it reads the path this rewrites
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "posthog.middleware.OAuthCorsPreflightMiddleware",  # Must precede CorsMiddleware — echoes custom headers on OAuth preflights
    "corsheaders.middleware.CorsMiddleware",
    "posthog.csp_middleware.CSPMiddleware",
    # Above every middleware that can answer without calling the view, so those responses get the
    # header too. A view that allows framing still opts out with xframe_options_exempt.
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Below WhiteNoise, which serves the files that exist, and below CSPMiddleware and
    # XFrameOptionsMiddleware, so that the 404 gets their headers. Above the middleware that loads
    # the session and the user from the database.
    "posthog.middleware.MissingStaticFileMiddleware",
    "django.middleware.common.CommonMiddleware",
    # Below CorsMiddleware so responses get CORS headers; above auth/CSRF and URL
    # resolution so the /api/environments → /api/projects rewrite is in place before the
    # request is routed and authenticated.
    "posthog.middleware.EnvironmentsRewriteMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "posthog.middleware.QueryTimeCountingMiddleware",
    "posthog.middleware.AuthenticationMiddleware",
    # Must run immediately after AuthenticationMiddleware so downstream middleware
    # (activity logging, structlog binding, etc.) sees the swapped staff user on /admin/* paths.
    "posthog.middleware.AdminImpersonationMiddleware",
    # Opens one authorization session per request, so `authorization.check()` without a subject
    # uses the request's user. Middleware above this line runs outside the session and must pass a subject.
    "products.authorization.backend.middleware.AuthorizationSessionMiddleware",
    "posthog.middleware.SocialAuthExceptionMiddleware",
    "posthog.middleware.SessionAgeMiddleware",
    "posthog.middleware.KnownLoginDeviceCookieMiddleware",
    "posthog.session.middleware.UserAuthSessionActivityMiddleware",
    "posthog.session.middleware.SessionRiskMiddleware",
    "posthog.middleware.ActivityLoggingMiddleware",
    "posthog.middleware.user_logging_context_middleware",
    "django_otp.middleware.OTPMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "posthog.middleware.AutoLogoutImpersonateMiddleware",
    "posthog.middleware.ImpersonationReadOnlyMiddleware",
    "posthog.middleware.ImpersonationBlockedPathsMiddleware",
    "posthog.middleware.NewEventsSchemaCookieMiddleware",
    "posthog.middleware.CsvNeverCacheMiddleware",
    "axes.middleware.AxesMiddleware",
    "posthog.middleware.AutoProjectMiddleware",
    # Must stay after AutoProjectMiddleware, which switches the user into the organization a
    # `/project/<id>` URL names. Ahead of it, the check judges the organization being left.
    "posthog.middleware.ActiveOrganizationMiddleware",
    "posthog.middleware.IPRestrictionsMiddleware",
    "posthog.middleware.CHQueries",
    "django_prometheus.middleware.PrometheusAfterMiddleware",
    "posthog.middleware.PostHogTokenCookieMiddleware",
    "posthoganalytics.integrations.django.PosthogContextMiddleware",
]

DJANGO_STRUCTLOG_CELERY_ENABLED = True

if DEBUG:
    # rebase_migration command
    INSTALLED_APPS.append("django_linear_migrations")

# Append Enterprise Edition as an app if available
try:
    from ee.apps import EnterpriseConfig  # noqa: F401
except ImportError:
    pass
else:
    INSTALLED_APPS.append("ee.apps.EnterpriseConfig")

# Use django-extensions if it exists
try:
    import django_extensions  # noqa: F401
except ImportError:
    pass
else:
    INSTALLED_APPS.append("django_extensions")

# Django builtin setting
# Max size of a POST body (for event ingestion)
DATA_UPLOAD_MAX_MEMORY_SIZE = 20971520  # 20 MB

ROOT_URLCONF = "posthog.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, "frontend/dist"), os.path.join(BASE_DIR, "posthog/templates")],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "loginas.context_processors.impersonated_session_status",
                "posthog.helpers.impersonation.impersonation_context",
            ],
            "builtins": [
                "posthog.templatetags.posthog_assets",
                "posthog.templatetags.posthog_filters",
            ],
        },
    }
]

WSGI_APPLICATION = "posthog.wsgi.application"

####
# Authentication

AUTHENTICATION_BACKENDS: list[str] = [
    "axes.backends.AxesStandaloneBackend",
    "social_core.backends.github.GithubOAuth2",
    "social_core.backends.gitlab.GitLabOAuth2",
    "posthog.api.sso.ChatGPTOpenIdConnect",
    "django.contrib.auth.backends.ModelBackend",
    "posthog.auth.WebauthnBackend",
]

AUTH_USER_MODEL = "posthog.User"

LOGIN_URL = "/login"
LOGOUT_URL = "/logout"
LOGIN_REDIRECT_URL = "/"
APPEND_SLASH = False
CORS_URLS_REGEX = r"^(/site_app/|/array/|/static/|/oauth/token/?|/toolbar_oauth/check|/api/(?!early_access_features|surveys|web_experiments).*$)"
CORS_ALLOW_HEADERS = default_headers + CORS_ALLOWED_TRACING_HEADERS + ("x-posthog-client-provenance",)
CORS_EXPOSE_HEADERS = ["X-PostHog-Events-Default-After", "X-Request-ID"]
X_FRAME_OPTIONS = "SAMEORIGIN"
REDIRECT_APP_TO_US: bool = get_from_env("REDIRECT_APP_TO_US", False, type_cast=str_to_bool)

SOCIAL_AUTH_JSONFIELD_ENABLED = True
SOCIAL_AUTH_USER_MODEL = "posthog.User"
SOCIAL_AUTH_REDIRECT_IS_HTTPS: bool = get_from_env("SOCIAL_AUTH_REDIRECT_IS_HTTPS", not DEBUG, type_cast=str_to_bool)
# social-auth-core reads REQUESTS_TIMEOUT in BaseAuth.request(); without it a hung self-hosted
# GitLab/OIDC provider can block a web worker forever.
SOCIAL_AUTH_REQUESTS_TIMEOUT: float = get_from_env("SOCIAL_AUTH_REQUESTS_TIMEOUT", 10.0, type_cast=float)

SOCIAL_AUTH_PIPELINE = (
    "social_core.pipeline.social_auth.social_details",
    "social_core.pipeline.social_auth.social_uid",
    "social_core.pipeline.social_auth.auth_allowed",
    "posthog.api.sso.social_auth_allowed",
    "social_core.pipeline.social_auth.social_user",
    # Must stay ahead of association/provisioning so a mismatched authenticated identity is rejected first
    "posthog.api.authentication.social_identity_matches_session",
    "posthog.api.authentication.social_reauth",
    # Must stay ahead of associate_by_email, which links an existing account by email with no check of its own
    "posthog.api.authentication.social_email_verified_by_provider",
    "social_core.pipeline.social_auth.associate_by_email",
    # Must stay ahead of the end of the pipeline, where the session starts, and after the steps
    # that resolve the existing account
    "posthog.api.authentication.social_access_rules_allow",
    "posthog.api.signup.social_create_user",
    "social_core.pipeline.social_auth.associate_user",
    "social_core.pipeline.social_auth.load_extra_data",
    "social_core.pipeline.user.user_details",
    "posthog.api.authentication.social_grant_staff_to_google_workspace_members",
    "posthog.api.authentication.social_login_notification",
    # Must stay last: it grants the step-up window, so every step that can still refuse the re-auth
    # has to have run first
    "posthog.api.authentication.social_reauth_complete",
)

SOCIAL_AUTH_STRATEGY = "social_django.strategy.DjangoStrategy"
SOCIAL_AUTH_STORAGE = "social_django.models.DjangoStorage"
SOCIAL_AUTH_FIELDS_STORED_IN_SESSION = [
    "invite_id",
    "user_name",
    "email_opt_in",
    "organization_name",
    "reauth",
]
SOCIAL_AUTH_GITHUB_SCOPE = ["user:email"]
SOCIAL_AUTH_GITHUB_KEY: str | None = os.getenv("SOCIAL_AUTH_GITHUB_KEY")
SOCIAL_AUTH_GITHUB_SECRET: str | None = os.getenv("SOCIAL_AUTH_GITHUB_SECRET")

SOCIAL_AUTH_GITLAB_SCOPE = ["read_user"]
SOCIAL_AUTH_GITLAB_KEY: str | None = os.getenv("SOCIAL_AUTH_GITLAB_KEY")
SOCIAL_AUTH_GITLAB_SECRET: str | None = os.getenv("SOCIAL_AUTH_GITLAB_SECRET")
SOCIAL_AUTH_GITLAB_API_URL: str = os.getenv("SOCIAL_AUTH_GITLAB_API_URL", "https://gitlab.com")

SOCIAL_AUTH_CHATGPT_KEY: str | None = os.getenv("SOCIAL_AUTH_CHATGPT_KEY")
SOCIAL_AUTH_CHATGPT_SECRET: str | None = os.getenv("SOCIAL_AUTH_CHATGPT_SECRET")

LICENSE_SECRET_KEY = os.getenv("LICENSE_SECRET_KEY", "license-so-secret")

# Cookie age in seconds (default 2 weeks) - these are the standard defaults for Django but having it here to be explicit
SESSION_ENGINE = "posthog.session.backend"
# Rollout step 2 of hashed session keys. Turn it on only when every pod runs code that reads hashed
# rows, because older code cannot find them. Then run `manage.py hash_session_keys` once.
# Turning it off again is safe. A rollback to code from before hashed rows is not: sign everyone out first.
SESSION_STORE_HASHED_KEYS = get_from_env("SESSION_STORE_HASHED_KEYS", TEST, type_cast=str_to_bool)
SESSION_COOKIE_AGE = get_from_env("SESSION_COOKIE_AGE", 60 * 60 * 24 * 14, type_cast=int)

# For sensitive actions we have an additional permission (default 2 hour)
SESSION_SENSITIVE_ACTIONS_AGE = get_from_env("SESSION_SENSITIVE_ACTIONS_AGE", 60 * 60 * 2, type_cast=int)

# Changing the login email asks for a re-auth of its own, because the 2 hour window above is wide
# enough for a stolen session cookie to take the account over (default 5 minutes)
SESSION_FRESH_REAUTH_AGE = get_from_env("SESSION_FRESH_REAUTH_AGE", 60 * 5, type_cast=int)

SESSION_COOKIE_NAME = get_from_env("SESSION_COOKIE_NAME", "sessionid")
CSRF_COOKIE_NAME = "posthog_csrftoken"
CSRF_FAILURE_VIEW = "posthog.csrf_failure.csrf_failure"
CSRF_COOKIE_AGE = get_from_env("CSRF_COOKIE_AGE", SESSION_COOKIE_AGE, type_cast=int)

# The total time allowed for an impersonated session
IMPERSONATION_TIMEOUT_SECONDS = get_from_env("IMPERSONATION_TIMEOUT_SECONDS", 60 * 60 * 2, type_cast=int)
# The time allowed for an impersonated session to be idle before it expires
IMPERSONATION_IDLE_TIMEOUT_SECONDS = get_from_env("IMPERSONATION_IDLE_TIMEOUT_SECONDS", 30 * 60, type_cast=int)
# Impersonation cookie last activity key
IMPERSONATION_COOKIE_LAST_ACTIVITY_KEY = get_from_env(
    "IMPERSONATION_COOKIE_LAST_ACTIVITY_KEY", "impersonation_last_activity"
)
# Disallow impersonating other staff
CAN_LOGIN_AS = lambda request, target_user: (
    # user performing action must be a staff member
    request.user.is_staff
    # cannot impersonate other staff
    and not target_user.is_staff
    and target_user.is_human
    # target user must not have opted out of impersonation (None treated as allowed)
    and target_user.allow_impersonation is not False
)
# Require a reason when logging in as another user
LOGINAS_LOGIN_REASON_REQUIRED = True

SESSION_COOKIE_CREATED_AT_KEY = get_from_env("SESSION_COOKIE_CREATED_AT_KEY", "session_created_at")
# Master kill-switch for the session-risk middleware (posthog/session/middleware.py). On by default,
# off in the test suite (like AXES_ENABLED) so its per-request feature-flag check doesn't run during
# tests that assert posthoganalytics.feature_enabled call counts.
SESSION_RISK_ENABLED = get_from_env("SESSION_RISK_ENABLED", not TEST, type_cast=str_to_bool)
# GROWTH_SIGNUP_ENRICHMENT_ENABLED and GROWTH_ICP_REENRICH_DAILY_CAP are instance settings
# (dynamic_settings.py): the env var seeds the default, the DB row is the value every pod reads.
# The internal analytics project the enrichment pipeline reads/writes bridge and mirror data
# against (products/growth/backend/enrichment). Region-defaulted to the deployment's own internal
# project (the same team split the usage report uses), so enrichment lookups never touch another
# region's project.
GROWTH_ENRICHMENT_INTERNAL_TEAM_ID = get_from_env(
    "GROWTH_ENRICHMENT_INTERNAL_TEAM_ID", 1 if (CLOUD_DEPLOYMENT or "").upper() == "EU" else 2, type_cast=int
)
# Checked against the X-PostHog-Webhook-Secret header of the wizard-stamp ICP re-score webhook.
GROWTH_RESCORE_WEBHOOK_SECRET: str = get_from_env("GROWTH_RESCORE_WEBHOOK_SECRET", "")
# Session keys for risk-based step-up (posthog/session/risk.py). Named so every reader/writer shares
# one source of truth, like SESSION_COOKIE_CREATED_AT_KEY above.
SESSION_STEP_UP_REQUIRED_KEY = get_from_env("SESSION_STEP_UP_REQUIRED_KEY", "step_up_required")
SESSION_LAST_REAUTH_AT_KEY = get_from_env("SESSION_LAST_REAUTH_AT_KEY", "last_reauth_at")

# Impossible-travel risk thresholds (see posthog/session/risk.py). Tunable without a code change.
RISK_DISTANCE_FLOOR_KM = get_from_env("RISK_DISTANCE_FLOOR_KM", 500.0, type_cast=float)
RISK_ELAPSED_FLOOR_S = get_from_env("RISK_ELAPSED_FLOOR_S", 300.0, type_cast=float)
RISK_VELOCITY_MAX_KMH = get_from_env("RISK_VELOCITY_MAX_KMH", 1000.0, type_cast=float)
# How often a low-risk request refreshes the known-good baseline snapshot (geo/UA + baseline_at).
# Throttles the per-request write; the baseline geo lags by at most this interval, fine for scoring.
RISK_BASELINE_REFRESH_S = get_from_env("RISK_BASELINE_REFRESH_S", 300.0, type_cast=float)
# How long the same anomaly signature stays deduped before it re-emits telemetry / re-asserts step-up.
# Bounds a persistent anomaly to one detection per window instead of one per request, while still
# resurfacing a long-lived anomaly periodically.
RISK_REEMIT_COOLDOWN_S = get_from_env("RISK_REEMIT_COOLDOWN_S", 3600.0, type_cast=float)

PROJECT_SWITCHING_TOKEN_ALLOWLIST = get_list(os.getenv("PROJECT_SWITCHING_TOKEN_ALLOWLIST", "sTMFPsFhdP1Ssg"))

####
# 2FA

TWO_FACTOR_REMEMBER_COOKIE_AGE = 60 * 60 * 24 * 30

####
# Password validation
# https://docs.djangoproject.com/en/2.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "posthog.auth.ZxcvbnValidator"},
    {"NAME": "posthog.breached_password_validator.BreachedPasswordValidator"},
]

# The breached-password check calls api.pwnedpasswords.com, so an instance without outbound access turns it off.
PWNED_PASSWORDS_CHECK_ENABLED = get_from_env("PWNED_PASSWORDS_CHECK_ENABLED", not TEST, type_cast=str_to_bool)
# pwned-passwords-django reads this. A short timeout stops a slow API from holding up signup.
PWNED_PASSWORDS = {"API_TIMEOUT": 1.0}

if TEST:
    # PBKDF2 is deliberately slow (~150ms per hash), which adds up because every
    # per-test user creation hashes a password. MD5 keeps the same hasher API with
    # none of the cost. Never used outside tests.
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

PASSWORD_RESET_TIMEOUT = 86_400  # 1 day

####
# Internationalization
# https://docs.djangoproject.com/en/2.2/topics/i18n/

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

####
# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/2.2/howto/static-files/

STATIC_ROOT = os.path.join(BASE_DIR, "staticfiles")
STATIC_URL = "/static/"
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, "frontend/dist"),
]
if DEBUG:
    # Vite copies frontend/public into dist only on a production build, so in dev
    # nothing serves `/static/services/*`. Those paths aren't bundler imports — they
    # arrive as strings in API payloads (warehouse source `iconPath`, CDP destination
    # `icon_url`), so the bundler never sees them and can't rewrite them. The request
    # falls through to the SPA catch-all, the <img> is handed HTML, and every one of
    # those logos silently swaps to its error placeholder.
    #
    # DEBUG-only on purpose: in production dist already holds these files, and adding
    # a second source for 1300+ identical assets would make collectstatic warn about
    # duplicate destinations for no gain.
    STATICFILES_DIRS.append(os.path.join(BASE_DIR, "frontend/public"))
    # A warehouse source plugin keeps its icon in its own directory. The frontend build copies those
    # icons into dist, so this finder is DEBUG-only for the same reason as `frontend/public` above.
    STATICFILES_FINDERS = [
        "django.contrib.staticfiles.finders.FileSystemFinder",
        "django.contrib.staticfiles.finders.AppDirectoriesFinder",
        "products.warehouse_sources.backend.source_icons.SourceIconFinder",
    ]

# WhiteNoise serves precompressed files when present, so this only controls collectstatic output.
if TEST:
    _staticfiles_storage_backend = "django.contrib.staticfiles.storage.StaticFilesStorage"
elif get_from_env("STATIC_PRECOMPRESS", True, type_cast=str_to_bool):
    _staticfiles_storage_backend = "whitenoise.storage.CompressedManifestStaticFilesStorage"
else:
    _staticfiles_storage_backend = "whitenoise.storage.ManifestStaticFilesStorage"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": _staticfiles_storage_backend,
    },
}
# Never emit .map.gz/.map.br: the production image deletes *.map after the
# sourcemap upload, and compressed variants would survive that cleanup and
# leak the maps under /static. Also skips pointless build-time compression
# of files that get deleted anyway.
WHITENOISE_SKIP_COMPRESS_EXTENSIONS = [*Compressor.SKIP_COMPRESS_EXTENSIONS, "map"]


def static_varies_origin(headers, path, url):
    headers["Vary"] = "Accept-Encoding, Origin"


WHITENOISE_ADD_HEADERS_FUNCTION = static_varies_origin

# Non-hashed static files (notably the posthog-js SDK bundles served to
# end-user browsers) otherwise fall back to whitenoise's 60s default and
# generate constant 304 revalidation churn (~a third of /static traffic).
# Hashed manifest assets are unaffected — whitenoise already serves those
# with far-future caching. One hour bounds how long a client that does not
# cache-bust can hold a stale SDK bundle after a release.
WHITENOISE_MAX_AGE = get_from_env("WHITENOISE_MAX_AGE", 3600, type_cast=int)

# Per-IP signup throttle rates (see posthog.rate_limit). Overridable per-env so non-prod
# (e.g. dev deploy smoke-tests) can raise them without weakening the prod defaults.
SIGNUP_IP_THROTTLE_RATE = get_from_env("SIGNUP_IP_THROTTLE_RATE", "5/day")
SIGNUP_ATTEMPT_IP_THROTTLE_RATE = get_from_env("SIGNUP_ATTEMPT_IP_THROTTLE_RATE", "10/hour")

# Billing usage and spend exports stream a file from the billing service for as long as the
# browser reads it, so both limits are per user (see ee.api.billing): how often an export may
# start, and how many may be open at once.
BILLING_EXPORT_THROTTLE_RATE = get_from_env("BILLING_EXPORT_THROTTLE_RATE", "10/minute")
BILLING_EXPORT_CONCURRENT_STREAMS = get_from_env("BILLING_EXPORT_CONCURRENT_STREAMS", 4, type_cast=int)

WIZARD_RUN_CREATE_THROTTLE_RATE = get_from_env("WIZARD_RUN_CREATE_THROTTLE_RATE", "30/hour")
WIZARD_RUN_READ_THROTTLE_RATE = get_from_env("WIZARD_RUN_READ_THROTTLE_RATE", "120/minute")

# Email domains whose signups are created already-verified (skipping the email round-trip), so
# non-prod deploy smoke-tests can sign up and act immediately. Empty by default — prod verifies
# every signup.
EMAIL_VERIFICATION_SKIP_FOR_DOMAINS = [
    domain.lower() for domain in get_list(get_from_env("EMAIL_VERIFICATION_SKIP_FOR_DOMAINS", ""))
]

####
# REST framework

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["posthog.auth.SessionAuthentication"],
    "DEFAULT_PAGINATION_CLASS": "posthog.api.pagination.DefaultLimitOffsetPagination",
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
        "posthog.ip_restrictions.IPRestrictionsPermission",
    ],
    "DEFAULT_RENDERER_CLASSES": ["posthog.renderers.SafeJSONRenderer"],
    "PAGE_SIZE": 100,
    "EXCEPTION_HANDLER": "posthog.exceptions.exception_handler",
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
    "DEFAULT_SCHEMA_CLASS": "posthog.api.documentation.PostHogAutoSchema",
    # These rate limits are defined in `rate_limit.py`, and they're only
    # applied if env variable `RATE_LIMIT_ENABLED` is set to True
    "DEFAULT_THROTTLE_CLASSES": [
        "posthog.rate_limit.BurstRateThrottle",
        "posthog.rate_limit.SustainedRateThrottle",
    ],
    # The default STRICT_JSON fails the whole request if the data can't be strictly JSON-serialized
    "STRICT_JSON": False,
    # Keep the pre-3.18 list shape for `many=True` errors that API clients parse. DRF drops this setting in 3.20.
    "LIST_SERIALIZER_ERRORS_AS_DICT": False,
}

if DEBUG:
    REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"].append("rest_framework.renderers.BrowsableAPIRenderer")  # type: ignore

####
# DRF Spectacular

SPECTACULAR_SETTINGS = {
    "OAS_VERSION": "3.1.0",
    # drf-spectacular loads the Swagger and Redoc UIs from a public CDN by default. The app policy
    # refuses that CDN, which leaves both pages blank, and a third-party script on this origin
    # would run with the visitor's session. The sidecar package serves them from our static files.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "SERVERS": [
        {"url": "https://us.posthog.com", "description": "PostHog Cloud US"},
        {"url": "https://eu.posthog.com", "description": "PostHog Cloud EU"},
    ],
    "AUTHENTICATION_WHITELIST": ["posthog.auth.PersonalAPIKeyAuthentication"],
    "GET_MOCK_REQUEST": "posthog.api.documentation.build_openapi_mock_request",
    "PREPROCESSING_HOOKS": ["posthog.api.documentation.preprocess_exclude_path_format"],
    "SORT_OPERATIONS": "posthog.api.documentation.sort_operations",
    "POSTPROCESSING_HOOKS": [
        # The guard pair around postprocess_schema_enums fails the build when two
        # different choice sets resolve to one component name, which the enum hook
        # would otherwise resolve by silently dropping one schema.
        "posthog.openapi.enum_name_guard.record_enum_hashes",
        "drf_spectacular.hooks.postprocess_schema_enums",
        "posthog.openapi.enum_name_guard.check_enum_name_clashes",
        "products.dashboards.backend.presentation.pydantic_openapi.inject_widget_spec_pydantic_components",
        "posthog.api.documentation.custom_postprocessing_hook",
        # Runs last so it sees the final post-processed spec. Emits drf-spectacular warnings
        # for self-inconsistencies (default not in enum, required not in properties, $ref siblings)
        # so `--fail-on-warn` in `hogli build:openapi-schema` catches them in CI.
        "posthog.api.documentation.lint_spec_consistency_hook",
    ],
    "ENUM_NAME_OVERRIDES": ChoicesEnumNameOverrides(
        {
            # Most enum components are named automatically: ChoicesEnumNameOverrides walks
            # every django.db.models.Choices subclass and every posthog.enums labeled enum at
            # schema-build time and names the component after the class
            # (EarlyAccessFeature.Stage -> EarlyAccessFeatureStageEnum), so defining choices as
            # a TextChoices class, or a LabeledStrEnum in a facade contract file, is all a new
            # enum needs. See posthog/openapi/enum_names.py for the derivation and its safety
            # rules.
            #
            # An entry below is for a choice set no class can carry, and each group states
            # why. drf-spectacular matches an entry to fields by a hash of the exact
            # (value, label) pairs, so editing values or labels on either side silently
            # detaches the entry. posthog/openapi/enum_name_guard.py and --fail-on-warn in
            # `hogli build:openapi-schema` turn the fallout into a build failure.
            # `python manage.py find_enum_collisions` diagnoses a fresh collision and
            # suggests a fix.
            #
            # Two definitions share identical (value, label) pairs but mean different
            # things. The hash cannot tell them apart, so no class is derived and the
            # entry decides the name.
            # Matches ErrorTrackingIssue severity (low/medium/high/critical).
            "TicketPriorityEnum": "products.conversations.backend.models.constants.Priority",
            # ExperimentMetricsRecalculation and ExperimentTimeseriesRecalculation both define this Status.
            "MetricsRecalculationStatusEnum": "products.experiments.backend.models.experiment.ExperimentMetricsRecalculation.Status",
            # tasks' SpaceGoalPeriod measures a goal over day/week/month and alerts_platform's
            # recurrence unit repeats on one, so the pairs match and neither name fits both.
            "CalendarUnitEnum": "products.alerts_platform.backend.facade.enums.PlatformAlertConfigurationRecurrenceUnit.choices",
            # Matches tasks' LoopVisibility (personal/team).
            "MCPAgentGrantScopeEnum": "products.mcp_store.backend.models.AGENT_GRANT_SCOPE_CHOICES",
            # Matches Subscription frequency (daily/weekly/monthly).
            "RecurrenceIntervalEnum": "products.reminders.backend.models.reminder.Reminder.RecurrenceInterval",
            # Matches the messaging email channel setup provider list.
            "ScannerProviderEnum": "products.replay_vision.backend.facade.enums.ScannerProvider.choices",
            # Matches replay_vision's VisionAlertState.
            "LogsAlertConfigurationStateEnum": "products.logs.backend.models.LogsAlertConfiguration.State",
            # Matches the shared alerts skeleton's PlatformAlert.State.
            "BillingAlertConfigurationStateEnum": "products.billing_alerts.backend.models.BillingAlertConfiguration.State",
            # The ai_observability playground asks the same System One question kinds, so both share one name.
            "DecisionQuestionTypeEnum": "products.ml_inference.backend.facade.enums.DecisionQuestionType.choices",
            "LogsPatternsSourceEnum": ["stored_patterns", "body_mining"],
            # Dashboard filters and data catalog metric runs both take the query schema's IntervalType,
            # a plain enum no class can carry.
            "IntervalTypeEnum": ["second", "minute", "hour", "day", "week", "month", "quarter", "year"],
            # HogFunctionFilters and the workflows' HogFlowFilters subclass share this plain choice list.
            "HogFunctionFiltersSourceEnum": [
                "events",
                "internal-events",
                "person-updates",
                "data-warehouse-table",
                "data-warehouse-view",
            ],
            # The AEO prompt and keyword suggestion jobs share this status class, and another class has the same pairs.
            "AEOSuggestionJobStatusEnum": "products.aeo.backend.facade.contracts.SuggestionJobStatus.choices",
            # AutoresearchRun.Status and AutoresearchTrainingRun.Status share this set.
            "ZendeskImportJobStatusEnum": "products.conversations.backend.models.zendesk_import_job.ZendeskImportJob.Status",
            # Matches the workflows WorkflowImportSource (customerio), the source of an automation import.
            "ImportProviderKeyEnum": "products.messaging.backend.models.provider_import_run.ImportProviderKey.choices",
            # Matches signals' SignalScoutMessageDelivery.Status (pending/sent/failed). Keeps the published name.
            "AnnouncementDeliveryStatusEnum": "products.customer_analytics.backend.models.announcement_delivery.AnnouncementDelivery.Status",
            # The playlist model's PlaylistType and its facade contract mirror share this set. Keeps the published name.
            "SessionRecordingPlaylistPlaylistTypeEnum": "products.session_replay.backend.facade.contracts.PlaylistType.choices",
            "SessionRecordingPlaylistCreationMethodEnum": "products.session_replay.backend.presentation.views.playlists.PlaylistCreationMethod.choices",
            # Workflow steps and workflow template steps both take a field named `type` with this set.
            "HogFlowActionTypeEnum": "products.workflows.backend.models.hog_flow.hog_flow.SUPPORTED_ACTION_TYPES",
            #
            # The published name is already derived by a different choice set, so the
            # entry holds this one apart.
            "SlackSummaryCadenceEnum": ["daily", "weekly", "monthly"],
            # Keeps `EngineEnum` for the warehouse source engines. The saved-query run endpoint
            # also has an `engine` field, which would otherwise rename this one.
            "EngineEnum": [
                "duckdb",
                "postgres",
                "mysql",
                "snowflake",
                "redshift",
                "clickhouse",
                "motherduck",
                "trino",
                None,
            ],
            # signals' report-metric role; AutoresearchModel.Role also sits on a field named `role`.
            "RoleEnum": ["primary", "supporting"],
            # Keeps the name `CodeEnum` for the dataset conflict codes of ai_observability. A second field named
            # `code` with fixed values (the experiment health finding codes) would otherwise rename it, and the
            # frontend imports of `CodeEnumApi` would break.
            "CodeEnum": [
                "dataset_archived",
                "dataset_name_conflict",
                "dataset_item_archived",
                "dataset_item_active",
                "client_item_id_conflict",
                "limit_reached",
                "stale_version",
            ],
            # replay_vision alert destinations: the create body and the alert's listed destinations share this set.
            "VisionAlertDestinationTypeEnum": ["slack", "webhook"],
            "ExperimentStatusEnum": ["draft", "running", "paused", "exposure_frozen", "stopped"],
            "ErrorTrackingIssueStatusEnum": ["archived", "active", "resolved", "pending_release", "suppressed", "all"],
            # The subset a client may write. Shared by the single-issue and bulk write serializers,
            # and `status` is too generic a field name for drf-spectacular to name a third set on it.
            "ErrorTrackingIssueWritableStatusEnum": ["active", "resolved", "suppressed"],
            # ResolvedAccess types source and source_subject as literals on a dataclass, so no Choices
            # class carries them. The lists are derived from those literals.
            "ResolvedAccessSourceEnum": "products.access_control.backend.facade.enums.RESOLVED_ACCESS_SOURCE_CHOICES",
            "ResolvedAccessSourceSubjectEnum": "products.access_control.backend.facade.enums.RESOLVED_ACCESS_SOURCE_SUBJECT_CHOICES",
            "RuleResourceEnum": "products.access_control.backend.facade.user_access_control.RULE_RESOURCE_CHOICES",
            # Authentication classes declare their activity log credential type as a CredentialType
            # literal, so no Choices class carries the set. The list is derived from that literal.
            "ActivityLogCredentialTypeEnum": "posthog.models.activity_logging.utils.CREDENTIAL_TYPE_CHOICES",
            # Every grantable scope object, from posthog/scopes/exposure.py. The frontend's APIScopeObject type
            # derives from this enum, so the object list is never copied by hand.
            "ScopeObjectEnum": "products.access_control.backend.facade.enums.SCOPE_OBJECT_CHOICES",
            "AIEventPropertyEnum": "products.access_control.backend.facade.enums.AI_EVENT_PROPERTY_CHOICES",
            "TaskArtifactStatusEnum": ["active", "failed"],
            # signals maps a warehouse import's status down to these three. Same values as the
            # warehouse's own SyncStatus, but that class carries different labels, so the two are
            # distinct choice sets and this one needs its own name.
            "SignalSourceSyncStatusEnum": ["running", "completed", "failed"],
            "TaskBootstrapRunSourceEnum": ["manual", "signal_report"],
            # Completion providers are a subset of LLMProvider that excludes evaluation-only models.
            "LLMCompletionProviderEnum": "products.ai_observability.backend.models.provider_keys.llm_completion_provider_choices",
            #
            # The same choice set is declared in more than one product. A shared Choices
            # class would cross a product boundary, so the entry names the set centrally.
            "RunStatusEnum": ["not_started", "queued", "in_progress", "completed", "failed", "cancelled"],
            "RunEnvironmentEnum": ["local", "cloud"],
            # claude_model_access and codex_model_access carry the same pair.
            "ModelAccessEnum": ["posthog-gateway", "own-subscription"],
            "DiagnosticSeverityEnum": ["error", "warning"],
            "InitialPermissionModeEnum": ["default", "acceptEdits", "plan", "bypassPermissions", "auto"],
            "NotificationDestinationTypeEnum": ["slack", "webhook", "teams"],
            "LogsAlertDestinationTypeEnum": ["slack", "webhook", "teams", "pagerduty"],
            "WarehouseAlertDestinationTypeEnum": ["slack", "webhook", "teams", "discord", "pagerduty"],
            "WarehouseAlertGroupByEnum": ["schema", "source"],
            "PagerDutySeverityEnum": ["critical", "error", "warning", "info"],
            "PagerDutyRegionEnum": ["us", "eu"],
            # growth's identity-matching tier and the signals scout suggestion confidence.
            "ConfidenceTierEnum": ["low", "medium", "high"],
            #
            # The definition site is a Django-free module, and no field builds these choices from a
            # posthog.enums labeled enum, so no name derives. The signals entries need a member order,
            # or a name without the Enum suffix, that no class derives.
            "SignalSourceProductEnum": "products.signals.backend.enums.signal_source_product_choices",
            "TraceNodeKindEnum": "products.ai_observability.backend.facade.contracts.TRACE_NODE_KINDS",
            "SignalSourceProduct": "products.signals.backend.enums.SIGNAL_SOURCE_PRODUCT_VALUES",
            "SignalSourceType": "products.signals.backend.enums.SIGNAL_SOURCE_TYPE_VALUES",
            "DismissalReasonEnum": "products.signals.backend.views.SIGNAL_REPORT_DISMISSAL_REASON_CHOICES",
            "ErrorTrackingIssueSeverityRuleEnum": ["low", "medium", "high", "critical"],
            #
            # The choices come from a typing.Literal via get_args; there is no class.
            "BlockedByEnum": ["x_frame_options", "frame_ancestors"],
            # ai_observability's dataset and trace exports report the same states.
            "ExportStatusEnum": "products.ai_observability.backend.facade.contracts.TRACE_EXPORT_STATUSES",
            "FeatureFlagRequestTypeEnum": ["remote_evaluation", "local_evaluation"],
            "PropertyFilterTypeEnum": [
                "event",
                "event_metadata",
                "feature",
                "person",
                "person_metadata",
                "cohort",
                "element",
                "static-cohort",
                "dynamic-cohort",
                "precalculated-cohort",
                "group",
                "recording",
                "log_entry",
                "behavioral",
                "session",
                "hogql",
                "data_warehouse",
                "data_warehouse_person_property",
                "error_tracking_issue",
                "log",
                "log_attribute",
                "log_resource_attribute",
                "metric_attribute",
                "span",
                "span_attribute",
                "span_resource_attribute",
                "revenue_analytics",
                "account_custom_property",
                "flag",
                "workflow_variable",
            ],
            "PropertyGroupTypeEnum": ["cohort", "person", "group"],
            # ReportMetric and its snapshot-only list projection share this inline set.
            "ReportMetricKindEnum": [
                "affected_users",
                "affected_sessions",
                "occurrences",
                "conversion_rate",
                "error_rate",
                "duration",
                "revenue",
                "custom",
            ],
            "TaskRunBootstrapCreateRequestInitialPermissionModeEnum": [
                "default",
                "acceptEdits",
                "plan",
                "bypassPermissions",
                "auto",
                "read-only",
                "full-access",
                None,
            ],
            #
            # The choices are computed: a subset or union of another definition, a plain
            # Python enum's values, or a per-widget constant. Converting each producer to
            # a TextChoices class would delete its entry here.
            "ChannelTypeEnum": "products.error_tracking.backend.facade.alerts.ALERT_CHANNEL_TYPES",
            "TicketChannelFilterEnum": "products.conversations.backend.api.ticket_filters.TICKET_CHANNEL_FILTER_CHOICES",
            "TicketSlaFilterEnum": "products.conversations.backend.api.ticket_filters.TICKET_SLA_FILTER_CHOICES",
            "ConversionGoalKindEnum": "products.marketing_analytics.backend.hogql_queries.constants.CONVERSION_GOAL_KIND_CHOICES",
            "ReasoningEffortEnum": ["low", "medium", "high", "xhigh", "max", "ultracode", None],
            "TaskRunReasoningEffortEnum": [
                "off",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultracode",
                None,
            ],
            "DataQualityCheckSeverityEnum": ["error", "warn"],
            "CanvasGridColumnsEnum": [(4, 4), (6, 6), (8, 8), (10, 10), (12, 12)],
            "CanvasLayoutSchemaVersionEnum": [(1, 1)],
            "ExperimentWatchMultipleVariantHandlingEnum": ["exclude", "first_seen"],
            "ReviewIssuePriorityEnum": ["must_fix", "should_fix", "consider"],
            "OtelMetricTypeEnum": ["gauge", "sum", "histogram", "exponential_histogram", "summary"],
            "AIObservabilityInstrumentationCheckEnum": ["sessions", "tool_calls", "user_identity", "trace_structure"],
            "LoopTriggerTypeEnum": ["schedule", "github", "api"],
            "MaterializeSyncFrequencyEnum": [
                "15min",
                "30min",
                "1hour",
                "6hour",
                "12hour",
                "24hour",
                "7day",
                "30day",
            ],
            "ArtifactType2f0Enum": [
                "slack_message",
                "slack_canvas",
                "document",
                "spreadsheet",
                "dashboard",
                "file",
                "github_pr",
            ],
            "AdapterEnum": ["slack_message", "slack_canvas", "slack_file", "document_connector", "github_pr"],
            "ActionStepMatchingEnum": ["contains", "regex", "exact"],
            "DetailModeValueEnum": ["minimal", "detailed"],
            "ClaudeRuntimeAdapterEnum": ["claude"],
            "CodexRuntimeAdapterEnum": ["codex"],
            "TrialEvidenceSourceKindEnum": ["instructions", "context", "summary", "report", "memory", "trace"],
            #
            # One single-value discriminator enum per dashboard widget.
            # products/dashboards/scripts/build_widget_types.py checks these against WIDGET_SPECS.
            "ActivityEventsListWidgetTypeEnum": ["activity_events_list"],
            "ErrorTrackingListWidgetTypeEnum": ["error_tracking_list"],
            "SessionReplayListWidgetTypeEnum": ["session_replay_list"],
            "ExperimentsListWidgetTypeEnum": ["experiments_list"],
            "ExperimentResultsWidgetTypeEnum": ["experiment_results"],
            "SurveyResultsWidgetTypeEnum": ["survey_results"],
            "LogsListWidgetTypeEnum": ["logs_list"],
            "NotebookWidgetTypeEnum": ["notebook_widget"],
            "ConversationsRecentTicketsWidgetTypeEnum": ["conversations_recent_tickets"],
            "CanvasAppWidgetTypeEnum": ["canvas_app"],
            "MetricsTableWidgetTypeEnum": ["metrics_table"],
        }
    ),
}

EXCEPTIONS_HOG = {"EXCEPTION_REPORTING": "posthog.exceptions.exception_reporting"}

####
# Compression

# see posthog.gzip_middleware.ScopedGZipMiddleware
# for how adding paths here can add vulnerability to the "breach" attack
GZIP_POST_RESPONSE_ALLOW_LIST = get_list(
    os.getenv(
        "GZIP_POST_RESPONSE_ALLOW_LIST",
        ",".join(
            [
                "^/?api/(environments|projects)/\\d+/query/?$",
                "^/?api/(environments|projects)/\\d+/dashboard_v2/query_batch/?$",
            ]
        ),
    )
)

GZIP_RESPONSE_ALLOW_LIST = get_list(
    os.getenv(
        "GZIP_RESPONSE_ALLOW_LIST",
        ",".join(
            [
                "^/?external_surveys/[^/]+/?$",
                "^/?api/plugin_config/\\d+/frontend/?$",
                "^/?api/(environments|projects)/@current/property_definitions/?$",
                "^/?api/(environments|projects)/\\d+/event_definitions/?$",
                "^/?api/(environments|projects)/\\d+/insights/(trend|funnel)/?$",
                "^/?api/(environments|projects)/\\d+/insights/?$",
                "^/?api/(environments|projects)/\\d+/insights/\\d+/?$",
                "^/?api/(environments|projects)/\\d+/dashboards/\\d+/?$",
                "^/?api/(environments|projects)/\\d+/dashboards/?$",
                "^/?api/(environments|projects)/\\d+/actions/?$",
                "^/?api/(environments|projects)/\\d+/session_recordings/?$",
                "^/?api/(environments|projects)/\\d+/session_recordings/.*$",
                "^/?api/(environments|projects)/\\d+/session_recording_playlists/?$",
                "^/?api/(environments|projects)/\\d+/session_recording_playlists/.*$",
                "^/?api/(environments|projects)/\\d+/performance_events/?$",
                "^/?api/(environments|projects)/\\d+/performance_events/.*$",
                "^/?api/(environments|projects)/\\d+/exports/\\d+/content/?$",
                "^/?api/(environments|projects)/\\d+/my_notifications/?$",
                "^/?api/(environments|projects)/\\d+/uploaded_media/?$",
                "^/uploaded_media/.*$",
                "^/api/element/stats/?$",
                "^/api/(environments|projects)/\\d+/cohorts/?$",
                "^/api/(environments|projects)/\\d+/persons/?$",
                "^/api/organizations/@current/plugins/?$",
                "^api/(environments|projects)/@current/feature_flags/my_flags/?$",
                "^/?api/(environments|projects)/\\d+/query/?$",
                "^/?api/(environments|projects)/\\d+/tasks/[0-9a-fA-F-]+/runs/[^/]+/(logs|log_entries|session_logs)/?$",
                # Deploy-static source catalog (no user input or secrets reflected): several
                # hundred KB of JSON that compresses ~7x.
                "^/?api/(environments|projects)/(\\d+|@current)/external_data_sources/wizard/?$",
                # The wizard tool catalog: deploy-static public JSON that compresses ~5x.
                "^/?api/wizard/tool_catalog/?$",
                "^/?api/instance_status/?$",
                "^/array/.*$",
            ]
        ),
    )
)

####
# Prometheus Django metrics settings, see
# https://github.com/korfuri/django-prometheus for more details

# We keep the number of buckets low to reduce resource usage on the Prometheus
PROMETHEUS_LATENCY_BUCKETS = [0.1, 0.3, 0.9, 2.7, 8.1, float("inf")]

# Chrome origin trial tokens, comma-separated. Each token is bound to one origin, so each deployment sets its own.
# Tokens are base64, so they never contain a comma.
ORIGIN_TRIAL_TOKENS = get_list(os.getenv("ORIGIN_TRIAL_TOKENS", ""))

####
# Proxy and IP egress config

# Used only to display in the UI to inform users of allowlist options
PUBLIC_EGRESS_IP_ADDRESSES = get_list(os.getenv("PUBLIC_EGRESS_IP_ADDRESSES", ""))

PROXY_PROVISIONER_URL = get_from_env("PROXY_PROVISIONER_URL", "")  # legacy, from before gRPC
PROXY_PROVISIONER_ADDR = get_from_env("PROXY_PROVISIONER_ADDR", "")
PROXY_USE_GATEWAY_API = get_from_env("PROXY_USE_GATEWAY_API", False, type_cast=str_to_bool)
PROXY_TARGET_CNAME = get_from_env("PROXY_TARGET_CNAME", "")
PROXY_BASE_CNAME = get_from_env("PROXY_BASE_CNAME", "")

# PostHog's own (first-party) organizations, set per-region to PostHog's internal org id(s).
# A generic allowlist for gating internal-only behaviour; today it lets these orgs register
# reserved, PostHog-owned proxy domains (e.g. internal proxies on posthog.com). Empty by
# default, so every such gate stays closed for other orgs unless a deployment lists an id here.
POSTHOG_INTERNAL_ORG_IDS = get_list(get_from_env("POSTHOG_INTERNAL_ORG_IDS", ""))

# Cloudflare for SaaS proxy settings
CLOUDFLARE_PROXY_ENABLED = get_from_env("CLOUDFLARE_PROXY_ENABLED", False, type_cast=str_to_bool)
CLOUDFLARE_API_TOKEN = get_from_env("CLOUDFLARE_API_TOKEN", "")
CLOUDFLARE_ACCOUNT_ID = get_from_env("CLOUDFLARE_ACCOUNT_ID", "")
CLOUDFLARE_ZONE_ID = get_from_env("CLOUDFLARE_ZONE_ID", "")
CLOUDFLARE_PROXY_KV_NAMESPACE_ID = get_from_env("CLOUDFLARE_PROXY_KV_NAMESPACE_ID", "")
CLOUDFLARE_WORKER_NAME = get_from_env("CLOUDFLARE_WORKER_NAME", "")
CLOUDFLARE_PROXY_BASE_CNAME = get_from_env("CLOUDFLARE_PROXY_BASE_CNAME", "")

# Domain Connect (automated DNS configuration)
DOMAIN_CONNECT_PRIVATE_KEY: str | None = os.getenv("DOMAIN_CONNECT_PRIVATE_KEY", "").replace("\\n", "\n") or None
DOMAIN_CONNECT_KEY_ID: str = os.getenv("DOMAIN_CONNECT_KEY_ID", "_dcpubkeyv1")

####
# CDP

# Deprecated compatibility fallback for the image CDN. New deployments should configure the
# API-specific credentials below so a publishable key can never be reused for authenticated API calls.
LOGO_DEV_TOKEN = get_from_env("LOGO_DEV_TOKEN", "")
LOGO_DEV_PUBLISHABLE_KEY = get_from_env("LOGO_DEV_PUBLISHABLE_KEY", LOGO_DEV_TOKEN)
LOGO_DEV_SECRET_KEY = get_from_env("LOGO_DEV_SECRET_KEY", "")

####
# Docs library: the business knowledge library that holds the PostHog documentation. `docs-search`
# reads it over HTTP, so every region can reach the one project that holds it.
# The key is a project secret API key limited to that library. Docs search stays on Inkeep while it is empty.
DOCS_SEARCH_LIBRARY_API_KEY = get_from_env("DOCS_SEARCH_LIBRARY_API_KEY", "")
DOCS_SEARCH_LIBRARY_HOST = get_from_env("DOCS_SEARCH_LIBRARY_HOST", "").rstrip("/")
DOCS_SEARCH_LIBRARY_PROJECT_ID = get_from_env("DOCS_SEARCH_LIBRARY_PROJECT_ID", "")
DOCS_SEARCH_LIBRARY_ID = get_from_env("DOCS_SEARCH_LIBRARY_ID", "")

####
# Firecrawl (outbound page scraping, see posthog/egress/firecrawl/)
FIRECRAWL_API_KEY = get_from_env("FIRECRAWL_API_KEY", "")
# Operator ceilings on credit spend rather than Firecrawl's own limits, which the process can't see.
FIRECRAWL_EGRESS_PER_MINUTE_BUDGET = get_from_env("FIRECRAWL_EGRESS_PER_MINUTE_BUDGET", 60, type_cast=int)
FIRECRAWL_EGRESS_HOURLY_BUDGET = get_from_env("FIRECRAWL_EGRESS_HOURLY_BUDGET", 1000, type_cast=int)

####
# DataForSEO, on PostHog's own account (see posthog/egress/dataforseo/)
DATAFORSEO_LOGIN = get_from_env("DATAFORSEO_LOGIN", "")
DATAFORSEO_PASSWORD = get_from_env("DATAFORSEO_PASSWORD", "")
# Sized to DataForSEO's limit of 30 simultaneous requests per account, which binds long before its per-minute one.
DATAFORSEO_EGRESS_PER_MINUTE_BUDGET = get_from_env("DATAFORSEO_EGRESS_PER_MINUTE_BUDGET", 60, type_cast=int)
DATAFORSEO_EGRESS_HOURLY_BUDGET = get_from_env("DATAFORSEO_EGRESS_HOURLY_BUDGET", 2000, type_cast=int)
DATAFORSEO_EGRESS_DAILY_BUDGET = get_from_env("DATAFORSEO_EGRESS_DAILY_BUDGET", 10000, type_cast=int)
# One project's daily share of the account: two full runs of a 100-prompt set on five engines. 0 sends none.
DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET = get_from_env("DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET", 1000, type_cast=int)

####
# TypeSafe (System One judgments from the Jev model, see posthog/egress/typesafe/)
TYPESAFE_API_KEY = get_from_env("TYPESAFE_API_KEY", "")
# Half of TypeSafe's published per-minute request limit, which can change without notice.
TYPESAFE_EGRESS_PER_MINUTE_BUDGET = get_from_env("TYPESAFE_EGRESS_PER_MINUTE_BUDGET", 600, type_cast=int)
# An operator ceiling on spend, since TypeSafe bills every input token.
TYPESAFE_EGRESS_HOURLY_BUDGET = get_from_env("TYPESAFE_EGRESS_HOURLY_BUDGET", 20000, type_cast=int)

####
# Feature flag billing analytics
# Used to track feature flag requests for billing purposes.
# Named "decide" for historical reasons: the /decide endpoint was the original
# way clients fetched feature flags before the Rust feature flags service.
DECIDE_BILLING_SAMPLING_RATE = get_from_env("DECIDE_BILLING_SAMPLING_RATE", 0.1, type_cast=float)
DECIDE_BILLING_ANALYTICS_TOKEN = get_from_env("DECIDE_BILLING_ANALYTICS_TOKEN", None, type_cast=str, optional=True)
# Self-hosted installs turn this off: only the cloud billing task reads and deletes the request
# counters, so elsewhere they grow in Redis forever. The Rust feature flags service reads the same variable.
FLAGS_BILLING_COUNTERS_ENABLED = get_from_env("FLAGS_BILLING_COUNTERS_ENABLED", True, type_cast=str_to_bool)

####
# /remote_config
REMOTE_CONFIG_DECIDE_ROLLOUT_PERCENTAGE = get_from_env("REMOTE_CONFIG_DECIDE_ROLLOUT_PERCENTAGE", 0.0, type_cast=float)

if REMOTE_CONFIG_DECIDE_ROLLOUT_PERCENTAGE > 1:
    raise ValueError(
        f"REMOTE_CONFIG_DECIDE_ROLLOUT_PERCENTAGE must be between 0 and 1 but got {REMOTE_CONFIG_DECIDE_ROLLOUT_PERCENTAGE}"
    )
REMOTE_CONFIG_CDN_PURGE_ENDPOINT = get_from_env("REMOTE_CONFIG_CDN_PURGE_ENDPOINT", "")
REMOTE_CONFIG_CDN_PURGE_TOKEN = get_from_env("REMOTE_CONFIG_CDN_PURGE_TOKEN", "")
REMOTE_CONFIG_CDN_PURGE_DOMAINS = get_list(os.getenv("REMOTE_CONFIG_CDN_PURGE_DOMAINS", ""))

HEATMAP_URL_ALLOWLIST_ENFORCEMENT_ENABLED = get_from_env(
    "HEATMAP_URL_ALLOWLIST_ENFORCEMENT_ENABLED", False, type_cast=str_to_bool
)
HEATMAP_URL_ALLOWLIST_ENFORCEMENT_STARTED_AT: datetime | None = get_from_env(
    "HEATMAP_URL_ALLOWLIST_ENFORCEMENT_STARTED_AT", optional=True, type_cast=datetime.fromisoformat
)
if (
    HEATMAP_URL_ALLOWLIST_ENFORCEMENT_STARTED_AT is not None
    and HEATMAP_URL_ALLOWLIST_ENFORCEMENT_STARTED_AT.tzinfo is None
):
    raise ValueError(
        "HEATMAP_URL_ALLOWLIST_ENFORCEMENT_STARTED_AT must include a UTC offset, such as 2026-12-10T00:00:00+00:00"
    )

# Versioned posthog-js S3 bucket — enables versioned JS content serving when set
POSTHOG_JS_S3_BUCKET = get_from_env("POSTHOG_JS_S3_BUCKET", "")
# CDN cache control for array.js responses
POSTHOG_JS_CDN_MAX_AGE = int(os.getenv("POSTHOG_JS_CDN_MAX_AGE", "3600"))
POSTHOG_JS_CDN_STALE_WHILE_REVALIDATE = int(os.getenv("POSTHOG_JS_CDN_STALE_WHILE_REVALIDATE", "86400"))
POSTHOG_JS_CDN_STALE_IF_ERROR = int(os.getenv("POSTHOG_JS_CDN_STALE_IF_ERROR", "86400"))

####
# /capture

KAFKA_PRODUCE_ACK_TIMEOUT_SECONDS = int(os.getenv("KAFKA_PRODUCE_ACK_TIMEOUT_SECONDS", None) or 10)

####
# /query

# if `true` we highly increase the rate limit on /query endpoint and limit the number of concurrent queries
API_QUERIES_ENABLED = get_from_env("API_QUERIES_ENABLED", False, type_cast=str_to_bool)

API_QUERIES_BUDGET_FREE_BYTES_PER_HOUR: int = get_from_env(
    "API_QUERIES_BUDGET_FREE_BYTES_PER_HOUR", 20_000_000_000, type_cast=int
)
API_QUERIES_BUDGET_PAID_MULTIPLIER: float = get_from_env("API_QUERIES_BUDGET_PAID_MULTIPLIER", 100.0, type_cast=float)
API_QUERIES_BUDGET_CAPACITY_HOURS: float = get_from_env("API_QUERIES_BUDGET_CAPACITY_HOURS", 24.0, type_cast=float)
API_QUERIES_BUDGET_BYTES_PER_EVENT_PER_HOUR: float = get_from_env(
    "API_QUERIES_BUDGET_BYTES_PER_EVENT_PER_HOUR", 82_000.0, type_cast=float
)
API_QUERIES_BUDGET_MAX_BYTES_PER_HOUR: float = get_from_env(
    "API_QUERIES_BUDGET_MAX_BYTES_PER_HOUR", 5_000_000_000_000.0, type_cast=float
)

####
# /api/environments deprecation

# Requests to /api/environments/* are served through the equivalent /api/projects/*
# viewset via an in-process path rewrite — see posthog.middleware.EnvironmentsRewriteMiddleware.
# ISO date announced to integrators via the `Sunset` response header (RFC 8594) on
# /api/environments/* responses. Empty string omits the header.
API_ENVIRONMENTS_SUNSET_DATE = get_from_env("API_ENVIRONMENTS_SUNSET_DATE", "2026-07-31")

# Query service SLO sampling rate. Each QueryRunner.run() call emits two events
# (slo_operation_started + slo_operation_completed); unsampled, that's many millions of
# events per day. The chosen rate is stamped on each event as `properties.sample_rate`
# so dashboards can weight by 1/sample_rate to reconstruct true counts. Tunable via env
# var without redeploy. 1.0 = emit every operation, 0.01 = 1% sample.
# Defaults to 1.0 under TEST so assertions on emitted SLO events are deterministic.
QUERY_SERVICE_SLO_SAMPLE_RATE = get_from_env("QUERY_SERVICE_SLO_SAMPLE_RATE", 1.0 if TEST else 0.01, type_cast=float)

# Persons list SLO sampling rate. That endpoint runs its ActorsQuery through `calculate()`,
# not `run()`, so it emits no query-service SLO events at all. It is lower volume than the
# query service and its slow tail is the point of the measurement, so it samples ten times
# higher. Same weighting rule: divide counts by `properties.sample_rate`.
PERSONS_LIST_SLO_SAMPLE_RATE = get_from_env("PERSONS_LIST_SLO_SAMPLE_RATE", 1.0 if TEST else 0.1, type_cast=float)

####
# Livestream

# Passed to the frontend for the web app to know where to connect to
LIVESTREAM_HOST = get_from_env("LIVESTREAM_HOST", "")

####
# Graceful shutdown

# Marker file created by Kubernetes preStop hook to signal pod is shutting down.
# When this file exists, the /_readyz endpoint returns 503 to stop receiving new traffic.
PRESTOP_MARKER_FILE = get_from_env("PRESTOP_MARKER_FILE", "/tmp/posthog_prestop")

####
# Local dev

# disables frontend side navigation hooks to make hot-reload work seamlessly
DEV_DISABLE_NAVIGATION_HOOKS = get_from_env("DEV_DISABLE_NAVIGATION_HOOKS", False, type_cast=bool)

# one-click passwordless login on the login page (also requires DEBUG)
ALLOW_DEV_LOGIN = get_from_env("ALLOW_DEV_LOGIN", False, type_cast=str_to_bool)

# shows the full value of the seeded dev personal API key in the UI (also requires DEBUG)
ALLOW_DEV_API_KEY_REVEAL = get_from_env("ALLOW_DEV_API_KEY_REVEAL", False, type_cast=str_to_bool)

# admits the click-to-source server of frontend/vite.config.mts in the dev CSP (also requires DEBUG)
DEV_CODE_INSPECTOR = get_from_env("DEV_CODE_INSPECTOR", False, type_cast=str_to_bool)

####
# Random/temporary
# Everything that is supposed to be removed eventually

# temporary flag to control new UUID version setting in posthog-js
# is set to v7 to test new generation but can be set to "og" to revert
POSTHOG_JS_UUID_VERSION = os.getenv("POSTHOG_JS_UUID_VERSION", "v7")

# Feature flag to enable HogFunctions daily digest email for specific teams
# Comma-separated list of team IDs that should receive the digest
HOG_FUNCTIONS_DAILY_DIGEST_TEAM_IDS = get_list(get_from_env("HOG_FUNCTIONS_DAILY_DIGEST_TEAM_IDS", ""))

# Maximum audience size for HogFlow batch triggers. Default that applies to all teams unless they
# opt in to the elevated value below. Only used to inform the frontend UI; no backend enforcement.
HOGFLOW_BATCH_TRIGGER_LIMIT = int(get_from_env("HOGFLOW_BATCH_TRIGGER_LIMIT", 500000))
# Persons per page when the batch resolver reads a run's stored audience. The resolver inserts a page
# as one Postgres transaction, which is why this is not unbounded.
WORKFLOWS_PERSON_BATCH_SIZE = int(get_from_env("WORKFLOWS_PERSON_BATCH_SIZE", 5000))
if WORKFLOWS_PERSON_BATCH_SIZE < 1:
    # An empty page reports has_more, so the resolver would refetch it forever.
    raise ImproperlyConfigured("WORKFLOWS_PERSON_BATCH_SIZE must be at least 1")
# Elevated maximum audience size, returned for teams listed in HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS.
HOGFLOW_BATCH_TRIGGER_LIMIT_ELEVATED = int(get_from_env("HOGFLOW_BATCH_TRIGGER_LIMIT_ELEVATED", 1000000))
# Comma-separated list of team IDs that get the elevated batch trigger limit instead of the default.
# Empty by default — everyone gets the 500k tier. Opt-in via env override for teams needing 1M.
HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS: set[int] = {
    int(team_id) for team_id in get_list(get_from_env("HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS", ""))
}

# Trust-tiered per-team caps on workflow email ("team warming"). All workflow email shares one SES
# account, so the complaint rate that account is judged on pools every team's sends. A team starts
# at tier 0 and earns the next tier by sending cleanly over time, which bounds how much damage an
# unproven team can do and keeps its early volume small enough that complaint feedback (which lags
# by hours) arrives while total volume is still low.
# Both lists are indexed by tier and must be the same length. The top tier matches
# HOGFLOW_BATCH_TRIGGER_LIMIT_ELEVATED so a fully graduated team is no more limited than it was
# before tiers existed. Adjacent tiers stay roughly 3x apart: published warmup ramps (SendGrid,
# Mailgun, Oracle) grow 25-50% per step and warn against jumps above 2x, and a promotion is an
# overnight allowance jump, so a 3x step with the utilization bar below approximates that ramp
# while keeping the tier count small enough to reason about. Tier 0 is a 100/day probation tier
# for completely unproven domains (SendGrid trials start at 100/day, Customer.io at 200), so the
# 10x step off it is fine at that absolute volume.
WORKFLOWS_EMAIL_TIER_DAILY_CAPS: list[int] = [
    int(cap)
    for cap in get_list(
        get_from_env("WORKFLOWS_EMAIL_TIER_DAILY_CAPS", "100,1000,3000,10000,30000,100000,300000,1000000")
    )
]
WORKFLOWS_EMAIL_TIER_BATCH_AUDIENCE_CAPS: list[int] = [
    int(cap)
    for cap in get_list(
        get_from_env("WORKFLOWS_EMAIL_TIER_BATCH_AUDIENCE_CAPS", "100,1000,3000,10000,30000,100000,300000,1000000")
    )
]
# A batch email with a sending rate limit may go to more people than its tier's batch cap, because the
# rate limit spreads the send over several days. The rate may use at most this share of the daily cap,
# so the project's other workflows keep the rest of it, and the send may last at most this many days.
WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE = float(get_from_env("WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE", 0.5))
if not 0 <= WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE <= 1:
    raise ImproperlyConfigured("WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE must be between 0 and 1")
WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAYS = int(get_from_env("WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAYS", 7))

# Promotion bar. A team must sit at its tier for this long, actually use the tier, and keep its
# rates under the thresholds below before it moves up one step. Indexed by the tier the team is
# promoted from, clamped to the last entry, so the dwell grows with the volume at stake and a full
# climb takes the 4-6 weeks the industry treats as a complete warmup.
WORKFLOWS_EMAIL_TIER_MIN_DAYS_AT_TIER: list[int] = [
    int(days) for days in get_list(get_from_env("WORKFLOWS_EMAIL_TIER_MIN_DAYS_AT_TIER", "3,3,3,5,5,7,7,7"))
]
# Trailing window the complaint and bounce rates are measured over for promotion. 30 days is how
# the industry quotes these thresholds, and it matches the reputation surface in the workflows UI.
WORKFLOWS_EMAIL_TIER_RATE_WINDOW_DAYS = int(get_from_env("WORKFLOWS_EMAIL_TIER_RATE_WINDOW_DAYS", 30))
# Demotion reads a shorter window than promotion, so one incident stops demoting once it ages out
# of the short window instead of holding the team down for the full promotion window.
WORKFLOWS_EMAIL_TIER_DEMOTION_WINDOW_DAYS = int(get_from_env("WORKFLOWS_EMAIL_TIER_DEMOTION_WINDOW_DAYS", 7))
# After a rate-based demotion, further rate-based demotions wait this long. Without it the daily
# sweep re-reads the same dirty window every run and one incident cascades a team to the bottom.
# Keep this at least as long as the demotion window: at that length the incident that caused the
# last demotion has aged out of the window by the time demotions resume, so a second demotion can
# only come from new evidence.
WORKFLOWS_EMAIL_TIER_DEMOTION_COOLDOWN_DAYS = int(get_from_env("WORKFLOWS_EMAIL_TIER_DEMOTION_COOLDOWN_DAYS", 7))
# A team above the lowest tier that sends nothing for this long drops one tier per period. Mailbox
# providers keep about 30 days of reputation history, so a long-dormant allowance is unearned and a
# comeback blast from a stale list is exactly what the caps exist to prevent. 0 disables decay.
# The sweep tests inactivity as zero sends over WORKFLOWS_EMAIL_TIER_RATE_WINDOW_DAYS, not over this
# value, so keep the two equal. A larger value decays teams that still sent inside the rate window,
# and a smaller one waits for the rate window to clear before it decays.
WORKFLOWS_EMAIL_TIER_INACTIVITY_DECAY_DAYS = int(get_from_env("WORKFLOWS_EMAIL_TIER_INACTIVITY_DECAY_DAYS", 30))
WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE = float(get_from_env("WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE", 0.001))
WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE = float(get_from_env("WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE", 0.02))
# Rates are meaningless on tiny denominators: at the 0.1% complaint threshold one complaint per
# 1,000 sends IS the line, so judging a window with fewer sends turns a single complaint into a
# demotion. Below the floor a metric only counts through the absolute backstop next to it.
WORKFLOWS_EMAIL_TIER_COMPLAINT_RATE_MIN_SENDS = int(get_from_env("WORKFLOWS_EMAIL_TIER_COMPLAINT_RATE_MIN_SENDS", 1000))
WORKFLOWS_EMAIL_TIER_COMPLAINT_COUNT_BACKSTOP = int(get_from_env("WORKFLOWS_EMAIL_TIER_COMPLAINT_COUNT_BACKSTOP", 3))
WORKFLOWS_EMAIL_TIER_BOUNCE_RATE_MIN_SENDS = int(get_from_env("WORKFLOWS_EMAIL_TIER_BOUNCE_RATE_MIN_SENDS", 200))
# A team that has sent nothing has proven nothing, so promotion also needs real use of the current
# tier: this many separate days on which the team sent at least this fraction of its daily cap.
WORKFLOWS_EMAIL_TIER_MIN_ACTIVE_DAYS = int(get_from_env("WORKFLOWS_EMAIL_TIER_MIN_ACTIVE_DAYS", 2))
WORKFLOWS_EMAIL_TIER_MIN_DAILY_USE_RATIO = float(get_from_env("WORKFLOWS_EMAIL_TIER_MIN_DAILY_USE_RATIO", 0.5))
# An established paying customer starts from a floor instead of tier 0, so its first real send is not
# capped at the probation allowance. A floor tier of 0 disables the floor. Billing scores an organization
# 7 or more once it has paid an invoice, and an active trial reads as a subscription, so the bar is the score.
WORKFLOWS_EMAIL_TIER_TRUSTED_FLOOR_TIER = int(get_from_env("WORKFLOWS_EMAIL_TIER_TRUSTED_FLOOR_TIER", 3))
WORKFLOWS_EMAIL_TIER_TRUSTED_MIN_SCORE = int(get_from_env("WORKFLOWS_EMAIL_TIER_TRUSTED_MIN_SCORE", 7))
# app_metrics2 metric names that count as a per-workflow auto-pause for the tier decision. Empty
# means the signal contributes nothing, so the decision rests on rates and staff suspensions.
WORKFLOWS_EMAIL_TIER_AUTO_PAUSE_METRIC_NAMES: list[str] = get_list(
    get_from_env("WORKFLOWS_EMAIL_TIER_AUTO_PAUSE_METRIC_NAMES", "")
)

# Rollout mode, shared by the batch audience cap and the send-time cap:
#   "off"     - tiers are computed and stored, nothing reads them. Pre-tier behavior everywhere.
#   "shadow"  - tiers are computed and stored, and every send that a cap would have delayed is
#               logged, but no send is delayed and no audience is rejected.
#   "enforce" - caps apply.
# The email worker has its own copy, EMAIL_TEAM_SENDING_CAP_MODE in nodejs/src/cdp/config.ts,
# because it never reads Django settings. Set both sides together: this one drives the batch
# audience cap and what the workflows UI shows, and the worker's drives the send-time cap.
WORKFLOWS_EMAIL_TIER_MODE = get_from_env("WORKFLOWS_EMAIL_TIER_MODE", "off")

# Comma-separated list of org ids allowed to receive the Error Tracking weekly digest
# "*" for all, empty to disable feature
ERROR_TRACKING_WEEKLY_DIGEST_ORG_IDS = get_list(get_from_env("ERROR_TRACKING_WEEKLY_DIGEST_ORG_IDS", ""))

# Comma-separated list of email addresses allowed to receive the Error Tracking weekly digest
# "*" for all
ERROR_TRACKING_WEEKLY_DIGEST_ALLOWED_EMAILS = get_list(get_from_env("ERROR_TRACKING_WEEKLY_DIGEST_ALLOWED_EMAILS", ""))

# webhook secret used initially for ET weekly digest workflow webhook but feel free to adopt it
WORKFLOWS_WEBHOOK_SECRET = get_from_env("WORKFLOWS_WEBHOOK_SECRET", "")

####
# Inbound webhook ingress (see posthog/ingress/)
# Wall-clock seconds one request's consumers share. Providers give a delivery a short window
# and mostly never retry it, so this sits under the tightest of those (GitHub's ten seconds)
# and leaves room for verification and the response itself.
INGRESS_DELIVERY_BUDGET_SECONDS = get_from_env("INGRESS_DELIVERY_BUDGET_SECONDS", 8.0, type_cast=float)

####
# OAuth

OIDC_RSA_PRIVATE_KEY = os.getenv("OIDC_RSA_PRIVATE_KEY", "").replace("\\n", "\n")

# Saving an RS256 OAuthApplication validates that this key is set, so a test run without one
# (fork PRs, bare local environments) fails in every test that creates an OAuth app. Generate
# an ephemeral key so tests never depend on an env-provided key.
if TEST and not OIDC_RSA_PRIVATE_KEY:
    OIDC_RSA_PRIVATE_KEY = generate_rsa_private_key_pem()

OIDC_RSA_PRIVATE_KEY_INACTIVE_1 = os.getenv("OIDC_RSA_PRIVATE_KEY_INACTIVE_1", "").replace("\\n", "\n")
OIDC_RSA_PRIVATE_KEY_INACTIVE_2 = os.getenv("OIDC_RSA_PRIVATE_KEY_INACTIVE_2", "").replace("\\n", "\n")
OIDC_RSA_PRIVATE_KEYS_INACTIVE = [
    key for key in (OIDC_RSA_PRIVATE_KEY_INACTIVE_1, OIDC_RSA_PRIVATE_KEY_INACTIVE_2) if key
]

OAUTH_EXPIRED_TOKEN_RETENTION_PERIOD = 60 * 60 * 24 * 30  # 30 days
# The origin of the PostHog instance that issues CIMD verification tokens, for example https://us.posthog.com.
# Leave it empty on the instance that issues them. One metadata document serves every region and carries one token,
# so every other instance refuses to create tokens and checks published tokens with this one.
CIMD_VERIFICATION_TOKEN_ISSUER_URL: str = get_from_env("CIMD_VERIFICATION_TOKEN_ISSUER_URL", "").rstrip("/")
# Provisioning partner reviews post a thread per review to this channel in PostHog's own Slack workspace, with the
# token of PostHog's staff bot for reviews. Leave either empty to post nothing.
PROVISIONING_REVIEW_SLACK_BOT_TOKEN: str = get_from_env("PROVISIONING_REVIEW_SLACK_BOT_TOKEN", "")
PROVISIONING_REVIEW_SLACK_CHANNEL: str = get_from_env("PROVISIONING_REVIEW_SLACK_CHANNEL", "")
# Verifies the button clicks Slack sends that bot's interactivity endpoint.
PROVISIONING_REVIEW_SLACK_SIGNING_SECRET: str = get_from_env("PROVISIONING_REVIEW_SLACK_SIGNING_SECRET", "")
OAUTH_STALE_APPLICATION_GRACE_PERIOD = 60 * 60 * 24 * 30  # 30 days

OAUTH2_PROVIDER = {
    "OIDC_ENABLED": True,
    "PKCE_REQUIRED": True,  # We require PKCE for all OAuth flows - including confidential clients
    "OIDC_RSA_PRIVATE_KEY": OIDC_RSA_PRIVATE_KEY,
    "OIDC_RSA_PRIVATE_KEYS_INACTIVE": OIDC_RSA_PRIVATE_KEYS_INACTIVE,
    "SCOPES": {
        "openid": "OpenID Connect scope",
        "profile": "Access to user's profile",
        "email": "Access to user's email address",
        "introspection": "Access to introspect tokens",
        "*": "Full access to all scopes",
        # Strict-excludes INTERNAL_API_SCOPE_OBJECTS (e.g. `signal_scout_internal`) so they
        # can never be granted via the OAuth consent flow. The Signals scout harness token
        # is minted by direct DB insert (posthog/temporal/oauth.py) and never hits /authorize,
        # so it does not need to appear here.
        **get_scope_descriptions(),
    },
    # Block dangerous URI schemes that could be used for attacks
    # Since we use DCR with pre-registration, clients can use any scheme not in this blocklist
    # Security validation in OAuthApplication.clean() ensures http is only allowed for loopback addresses
    "BLOCKED_REDIRECT_URI_SCHEMES": [
        "javascript",  # XSS attacks
        "data",  # Data exfiltration / XSS
        "file",  # Local file access
        "blob",  # Similar to data URIs
        "vbscript",  # Legacy script injection
    ],
    "AUTHORIZATION_CODE_EXPIRE_SECONDS": 60 * 5,
    # client has 5 minutes to complete the OAuth flow before the authorization code expires
    "DEFAULT_SCOPES": ["openid"],
    "ACCESS_TOKEN_GENERATOR": "posthog.models.utils.generate_random_oauth_access_token",
    "REFRESH_TOKEN_GENERATOR": "posthog.models.utils.generate_random_oauth_refresh_token",
    "OAUTH2_VALIDATOR_CLASS": "posthog.api.oauth.views.OAuthValidator",
    "OAUTH2_BACKEND_CLASS": "posthog.api.oauth.oauthlib_core.CanonicalScopeOAuthLibCore",
    "ACCESS_TOKEN_EXPIRE_SECONDS": 60 * 60,  # 1 hour
    "ROTATE_REFRESH_TOKEN": True,  # Rotate the refresh token whenever a new access token is issued
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    # The default grace period where a client can attempt to use the same refresh token
    # Using a refresh token after this will revoke all refresh and access tokens
    "REFRESH_TOKEN_GRACE_PERIOD_SECONDS": 60 * 2,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 60 * 60 * 24 * 30,
    "CLEAR_EXPIRED_TOKENS_BATCH_SIZE": 1000,
    "CLEAR_EXPIRED_TOKENS_BATCH_INTERVAL": 1,
}

OAUTH2_PROVIDER_APPLICATION_MODEL = "posthog.OAuthApplication"
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = "posthog.OAuthAccessToken"
OAUTH2_PROVIDER_REFRESH_TOKEN_MODEL = "posthog.OAuthRefreshToken"
OAUTH2_PROVIDER_ID_TOKEN_MODEL = "posthog.OAuthIDToken"
OAUTH2_PROVIDER_GRANT_MODEL = "posthog.OAuthGrant"
OAUTH2_PROVIDER_DEVICE_GRANT_MODEL = "posthog.OAuthDeviceGrant"

ID_JAG_ACCESS_TOKEN_TTL_SECONDS: int = get_from_env("ID_JAG_ACCESS_TOKEN_TTL_SECONDS", 60 * 60 * 2, type_cast=int)
ID_JAG_CLOCK_SKEW_SECONDS: int = get_from_env("ID_JAG_CLOCK_SKEW_SECONDS", 30, type_cast=int)
# IdPs issue ID-JAGs for immediate use (5 minutes is typical); the cap leaves headroom above that.
ID_JAG_MAX_ASSERTION_LIFETIME_SECONDS: int = get_from_env(
    "ID_JAG_MAX_ASSERTION_LIFETIME_SECONDS", 60 * 10, type_cast=int
)
ID_JAG_JWKS_CACHE_TTL_SECONDS: int = get_from_env("ID_JAG_JWKS_CACHE_TTL_SECONDS", 60 * 60, type_cast=int)

# Extra accepted ID-JAG `aud` values (the advertised authorization-server issuer) beyond SITE_URL —
# e.g. the OAuth proxy "https://oauth.posthog.com" on Cloud. SITE_URL is always accepted.
# private_key_jwt client assertions accept these issuers and their token endpoints too.
ID_JAG_ALLOWED_AUDIENCES: list[str] = get_list(get_from_env("ID_JAG_ALLOWED_AUDIENCES", ""))
# Extra accepted ID-JAG `resource` values (the advertised resource-server identifier) beyond SITE_URL —
# e.g. "https://mcp.posthog.com,https://mcp.us.posthog.com" on Cloud. SITE_URL is always accepted.
ID_JAG_ALLOWED_RESOURCES: list[str] = get_list(get_from_env("ID_JAG_ALLOWED_RESOURCES", ""))

# Callback URLs of services/oauth-proxy. See OAuthApplication.redirect_uri_allowed for the paths under them.
# Each ends in "/" because a client's own path is the callback followed by "<client_id>/".
OAUTH_PROXY_CALLBACK_URLS: list[str] = [
    url if url.endswith("/") else f"{url}/"
    for url in get_list(get_from_env("OAUTH_PROXY_CALLBACK_URLS", "https://oauth.posthog.com/oauth/callback/"))
    if url
]

TOOLBAR_OAUTH_STATE_TTL_SECONDS = 60 * 5
TOOLBAR_OAUTH_EXCHANGE_TIMEOUT_SECONDS = 10
TOOLBAR_OAUTH_APPLICATION_NAME = "PostHog Toolbar"
TOOLBAR_OAUTH_SCOPES = [
    "openid",
    "user:read",
    "action:read",
    "action:write",
    "feature_flag:read",
    "experiment:read",
    "experiment:write",
    "query:read",
    "heatmap:read",
    "heatmap:write",
    "element:read",
    "event_definition:read",
    "event_definition:write",
    "uploaded_media:write",
    "field_note:read",
    "field_note:write",
]

ELEMENT_STATS_DEFAULT_LIMIT = get_from_env("ELEMENT_STATS_DEFAULT_LIMIT", 50_000, type_cast=int)

# AI gateway internal admin API (wallet read + credit top-up from Django admin).
# Server-side shared secret; never expose the token to the browser.
AI_GATEWAY_INTERNAL_URL = get_from_env("AI_GATEWAY_INTERNAL_URL", "")
AI_GATEWAY_INTERNAL_TOKEN = get_from_env("AI_GATEWAY_INTERNAL_TOKEN", "")

# AI gateway inference endpoint: OpenAI-compatible URL (include /v1) + phs_ project
# secret. Unset, every gateway client builder raises. Local dev defaults to the sibling
# Go gateway and the key `bin/setup-gateway-e2e` registers.
_LOCAL_AI_GATEWAY = DEBUG and not TEST
AI_GATEWAY_URL = get_from_env("AI_GATEWAY_URL", "http://localhost:8080/v1" if _LOCAL_AI_GATEWAY else "")
AI_GATEWAY_API_KEY = get_from_env(
    "AI_GATEWAY_API_KEY", "phs_localgatewaye2elocalgatewaye2e0001" if _LOCAL_AI_GATEWAY else ""
)

# Decision model behind the HogQL `jev` function. Per environment, so a
# different model can be measured without a code change.
HOGQL_PROMPT_JEV_MODEL = get_from_env("HOGQL_PROMPT_JEV_MODEL", "posthog/hogference/jeeves-0.1")
# Limits for one `jev`/`decide` query: rows read per SELECT, and model decisions across the whole query.
# Each decision is a billed gateway call, so these bound the cost of one query.
HOGQL_JEV_MAX_ROWS = get_from_env("HOGQL_JEV_MAX_ROWS", 1000, type_cast=int)
HOGQL_JEV_MAX_DECISIONS = get_from_env("HOGQL_JEV_MAX_DECISIONS", 1000, type_cast=int)
# Gateway requests one `jev` column keeps in flight. The model servers refuse prompt tokens past a
# per-pod limit, so raise this only together with model capacity.
HOGQL_JEV_CONCURRENCY = get_from_env("HOGQL_JEV_CONCURRENCY", 4, type_cast=int)

# Projected into gateway_credential.json: a JSON team_id -> tier map
# ("free"/"pro"/"enterprise") for the gateway's rate-limit bucket.
# Parsed defensively rather than with type_cast=json.loads: that runs at settings
# import, so a malformed value takes every process down at boot, while the
# consumer is written to degrade to no overrides.
try:
    AI_GATEWAY_TEAM_TIER_OVERRIDES = json.loads(get_from_env("AI_GATEWAY_TEAM_TIER_OVERRIDES", "{}"))
except ValueError:
    AI_GATEWAY_TEAM_TIER_OVERRIDES = {}

# Wizard gateway-token mint. Any of the four unset refuses every mint as
# `unconfigured`, which ends the wizard run: there is no other gateway.
WIZARD_GATEWAY_URL = get_from_env("WIZARD_GATEWAY_URL", "")
WIZARD_GATEWAY_MINT_URL = get_from_env("WIZARD_GATEWAY_MINT_URL", "")
WIZARD_GATEWAY_MINT_KEY = get_from_env("WIZARD_GATEWAY_MINT_KEY", "")
# OAuth application client ids allowed to mint: llm_gateway:read is an internal
# scope on every sandbox and agent token, so the scope alone does not identify the
# wizard. Empty refuses every mint, and blanks are filtered because a list of
# empty strings is truthy and would read as configured.
WIZARD_GATEWAY_CLIENT_IDS = [
    client_id for client_id in get_list(get_from_env("WIZARD_GATEWAY_CLIENT_IDS", "")) if client_id
]
WIZARD_GATEWAY_TOKEN_CAP_USD = get_from_env("WIZARD_GATEWAY_TOKEN_CAP_USD", "20")
WIZARD_GATEWAY_TOKEN_TTL_SECONDS = get_from_env("WIZARD_GATEWAY_TOKEN_TTL_SECONDS", 86400, type_cast=int)
# How much of a run's cap its token may spend on the gateway's decision route. 0 sends the smallest cap the
# gateway takes, which refuses the token's decisions. An empty value reads as the default, like every setting here.
WIZARD_GATEWAY_DECISION_CAP_USD = get_from_env("WIZARD_GATEWAY_DECISION_CAP_USD", "0.25")
# Per-posture limits, JSON {"new"|"active"|"paid": {"cap_usd", "max_cap_usd",
# "mints_per_week", "ttl_seconds"}}, each field optional and falling back to that
# posture's floor in wizard_gateway_token, not to the flat settings above, whose
# cap is wider than every tier. Per-program caps, JSON {program id: cap}, replace a
# posture's cap_usd for that program up to its max_cap_usd. Both parsed
# defensively like AI_GATEWAY_TEAM_TIER_OVERRIDES: a malformed value must not
# take boot down.
# The _INVALID flags separate "operator configured nothing" from "operator
# configured something unreadable", which the empty dict cannot express. Each
# mint counts the second case so a malformed value is alertable, not just logged.
WIZARD_GATEWAY_TIERS_INVALID = False
WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM_INVALID = False
try:
    WIZARD_GATEWAY_TIERS = json.loads(get_from_env("WIZARD_GATEWAY_TIERS", "{}"))
except ValueError:
    # Empty means every posture keeps its in-code floor, which is the tighter
    # reading. Logged because the operator meant to configure something.
    logger.warning("WIZARD_GATEWAY_TIERS is not JSON, falling back to the in-code tier floors")
    WIZARD_GATEWAY_TIERS = {}
    WIZARD_GATEWAY_TIERS_INVALID = True
try:
    WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM = json.loads(get_from_env("WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM", "{}"))
except ValueError:
    logger.warning("WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM is not JSON, falling back to no per-program caps")
    WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM = {}
    WIZARD_GATEWAY_TOKEN_CAP_USD_BY_PROGRAM_INVALID = True

# PostHog Desktop on the Go ai-gateway. A dedicated relay-team phs_ keeps the mint ceiling to desktop
# tokens. Unset refuses mints as `unconfigured`.
DESKTOP_GATEWAY_URL = get_from_env("DESKTOP_GATEWAY_URL", "")
DESKTOP_GATEWAY_MINT_KEY = get_from_env("DESKTOP_GATEWAY_MINT_KEY", "")
DESKTOP_GATEWAY_TOKEN_CAP_USD = get_from_env("DESKTOP_GATEWAY_TOKEN_CAP_USD", "200")
# Per-team cap overrides as a JSON object of team id to dollars, e.g. {"2": "500"}.
DESKTOP_GATEWAY_TOKEN_CAP_USD_OVERRIDES = get_from_env("DESKTOP_GATEWAY_TOKEN_CAP_USD_OVERRIDES", "")
# A plan, access or membership change outlives a token by at most this long. All mints share the
# gateway's relay-key mint ceiling, so a shorter TTL supports fewer concurrent sessions; past it the
# gateway answers 429 and the mint fails.
DESKTOP_GATEWAY_TOKEN_TTL_SECONDS = get_from_env("DESKTOP_GATEWAY_TOKEN_TTL_SECONDS", 300, type_cast=int)
# Per-user mint ceiling because OAuth callers skip DRF's default throttles. At the default TTL each
# open project on each device mints about 13 times an hour.
DESKTOP_GATEWAY_MINTS_PER_HOUR = get_from_env("DESKTOP_GATEWAY_MINTS_PER_HOUR", 120, type_cast=int)

# AI gateway developer mode. DEV_GATEWAY_MINT_KEY is a phs_ key with llm_gateway:read on
# DEV_GATEWAY_TEAM_ID, whose wallet pays.
DEV_GATEWAY_URL = get_from_env("DEV_GATEWAY_URL", "")
DEV_GATEWAY_MINT_KEY = get_from_env("DEV_GATEWAY_MINT_KEY", "")
DEV_GATEWAY_TEAM_ID = get_from_env("DEV_GATEWAY_TEAM_ID", 0, type_cast=int)
# Defaults for a mint that names no cap or lifetime, such as an older hogli.
DEV_GATEWAY_TOKEN_CAP_USD = get_from_env("DEV_GATEWAY_TOKEN_CAP_USD", "25")
DEV_GATEWAY_TOKEN_TTL_SECONDS = get_from_env("DEV_GATEWAY_TOKEN_TTL_SECONDS", 8 * 60 * 60, type_cast=int)
# Upper bounds on what staff can pick per token. The gateway refuses a TTL past 7 days.
DEV_GATEWAY_TOKEN_MAX_CAP_USD = get_from_env("DEV_GATEWAY_TOKEN_MAX_CAP_USD", "1000")
DEV_GATEWAY_TOKEN_MAX_TTL_SECONDS = get_from_env("DEV_GATEWAY_TOKEN_MAX_TTL_SECONDS", 7 * 24 * 60 * 60, type_cast=int)
# Counts the cap of each token minted in the last 24 hours or not yet expired, or what it spent once revoked.
# Approximate: cost that settles after a revoke is not counted.
DEV_GATEWAY_DAILY_CAP_USD = get_from_env("DEV_GATEWAY_DAILY_CAP_USD", "1000")
DEV_GATEWAY_MINTS_PER_HOUR = get_from_env("DEV_GATEWAY_MINTS_PER_HOUR", 20, type_cast=int)

# Users who joined PostHog at or after this ISO 8601 instant cannot use Desktop while the
# posthog-desktop-signup-gate flag is on for them, unless posthog-desktop-access-override matches
# them. An empty value turns the signup gate off.
DESKTOP_SIGNUP_CUTOFF = get_from_env("DESKTOP_SIGNUP_CUTOFF", "" if TEST else "2026-10-01T00:00:00+00:00")

# Exact MCP endpoints that operators explicitly allow the MCP Store to reach even
# when normal SSRF validation rejects their private/internal address. This is an
# internal dogfooding escape hatch, not a hostname or CIDR allowlist: callers must
# match one of these complete URLs byte-for-byte. Internal endpoints also bypass
# the process HTTP proxy so cluster-local traffic is not sent to Smokescreen.
# Parsed defensively like AI_GATEWAY_TEAM_TIER_OVERRIDES above: a malformed value
# must not take every process down at settings import; the URL policy degrades to
# an empty allowlist (everything internal stays blocked).
try:
    MCP_STORE_INTERNAL_ALLOWED_URLS_BY_TEAM: dict[str, list[str]] = json.loads(
        get_from_env("MCP_STORE_INTERNAL_ALLOWED_URLS_BY_TEAM", "{}")
    )
except ValueError:
    MCP_STORE_INTERNAL_ALLOWED_URLS_BY_TEAM = {}

MCP_STORE_ENFORCE_OAUTH_RESPONSE_ISSUER = get_from_env(
    "MCP_STORE_ENFORCE_OAUTH_RESPONSE_ISSUER", "true"
).strip().lower() not in ("0", "f", "false", "n", "no", "off")

# The catalog sync probes every catalog server over the network, so CI jobs that start a
# Celery worker turn it off to keep test runs from reaching third-party hosts.
MCP_CATALOG_SYNC_ON_WORKER_READY: bool = get_from_env("MCP_CATALOG_SYNC_ON_WORKER_READY", True, type_cast=str_to_bool)

AEO_ANTHROPIC_MODEL = get_from_env("AEO_ANTHROPIC_MODEL", "claude-sonnet-5")
# Setup's site research and prompt writing. A faster model than the Claude engine's, since a person waits on it.
AEO_SETUP_MODEL = get_from_env("AEO_SETUP_MODEL", "claude-haiku-5-5")
AEO_OPENAI_MODEL = get_from_env("AEO_OPENAI_MODEL", "gpt-6-luna")
AEO_GEMINI_MODEL = get_from_env("AEO_GEMINI_MODEL", "gemini-4-neon")
# One fixed market for every project, so nothing about a project reaches the provider. 2840 is the United States.
AEO_DATAFORSEO_LOCATION_CODE = get_from_env("AEO_DATAFORSEO_LOCATION_CODE", 2840, type_cast=int)
AEO_DATAFORSEO_LANGUAGE_CODE = get_from_env("AEO_DATAFORSEO_LANGUAGE_CODE", "en")
AEO_DATAFORSEO_COUNTRY_ISO_CODE = get_from_env("AEO_DATAFORSEO_COUNTRY_ISO_CODE", "US")
# A full daily run covers the whole prompt set, so the cap only guards against a runaway import.
AEO_MAX_PROMPTS_PER_RUN = get_from_env("AEO_MAX_PROMPTS_PER_RUN", 2000, type_cast=int)
AEO_RUN_CONCURRENCY = get_from_env("AEO_RUN_CONCURRENCY", 16, type_cast=int)
# The run day starts here, just before the first beat dispatch at 07:30 UTC. A prompt checked
# since the boundary is not due until the next one, so the catch-up dispatches that follow a
# killed run only pick up the prompts it missed, however late the previous day's run finished.
AEO_RUN_DAY_START_UTC_HOUR = get_from_env("AEO_RUN_DAY_START_UTC_HOUR", 7, type_cast=int)
CONTENT_AUTOPILOT_MODEL = get_from_env("CONTENT_AUTOPILOT_MODEL", "claude-sonnet-5")
CONTENT_AUTOPILOT_SAFETY_MODEL = get_from_env("CONTENT_AUTOPILOT_SAFETY_MODEL", "claude-haiku-4-5")

# Sharing configuration settings
SHARING_TOKEN_GRACE_PERIOD_SECONDS = 60 * 5  # 5 minutes

# Teams force-enrolled in web analytics lazy precompute: the eligibility gate
# bypasses the org rollout flag for these, and the eager warmer uses the same
# list as its audience — one source of truth so warmer and reader cannot drift.
# The default enrolls the Cloud dogfooding team (project 2) ONLY on Cloud —
# never self-hosted, where lazy precompute is Cloud-only and project id 2 is an
# arbitrary customer project. A comma-separated env var overrides it on any
# deployment; changing enrollment is a deploy-time env-var change (Django +
# Dagster), not runtime-overridable.
_LAZY_PRECOMPUTE_DEFAULT_TEAM_IDS = (
    "2" if (CLOUD_DEPLOYMENT or "").upper() in ("EU", "US", "DEV", "E2E") and not TEST else ""
)
WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS: list[int] = [
    int(team_id)
    for team_id in get_list(get_from_env("WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS", _LAZY_PRECOMPUTE_DEFAULT_TEAM_IDS))
]

# Weekly (7-day) event-volume floor below which a team gets neither precompute
# reads nor warming — their live path is sub-second and always fresh, while
# bucket builds cost more than they save. 0 disables the floor. Enforced
# fail-open: reads fall back to precompute when the volume set is unpublished.
WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS: int = get_from_env(
    "WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS", 100_000, type_cast=int
)

# Dogfooding list for the precompute-backed web analytics trends path — teams
# here take it regardless of the `web-analytics-trends-precompute` rollout flag.
# The shared precompute enrollment gate still applies underneath.
WEB_ANALYTICS_TRENDS_PRECOMPUTE_TEAM_IDS: list[int] = [
    int(team_id) for team_id in get_list(get_from_env("WEB_ANALYTICS_TRENDS_PRECOMPUTE_TEAM_IDS", ""))
]

# Upper bound on the number of distinct precompute shapes (query cache keys) a single
# team may have live at once. Any filter combination becomes its own shape, so a
# pathological team could otherwise mint unbounded namespaces. This is a coarse backstop,
# not a quota: a team builds shapes freely until it reaches this many, after which only
# *new* shapes fall back to the live query — existing shapes keep serving and refreshing.
# Sized well above any realistic team; 0 disables the cap.
WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM: int = get_from_env(
    "WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM", 1000, type_cast=int
)

# Stale-while-revalidate grace for user-facing web analytics precompute reads:
# windows that expired within this many seconds are served from their
# complete-but-stale rows instantly (with a background revalidation enqueued)
# instead of recomputing inline. Lowering it bounds the staleness a user can
# see at the cost of more reads falling through to the live query. Must stay
# well under the precompute framework's 48h ClickHouse expiry buffer.
WEB_ANALYTICS_PRECOMPUTE_STALE_GRACE_SECONDS: int = get_from_env(
    "WEB_ANALYTICS_PRECOMPUTE_STALE_GRACE_SECONDS", 4 * 60 * 60, type_cast=int
)

# Cohort the weekly AI path-cleaning-suggestion job runs for. Defaults to the precompute enrollment
# list (the teams "selected to test out precomputed analytics tables") so the two cohorts track each
# other unless explicitly overridden. Comma-separated env-var override, like the lists above.
WEB_ANALYTICS_PATH_CLEANING_SUGGESTIONS_TEAM_IDS: list[int] = [
    int(team_id)
    for team_id in get_list(
        get_from_env(
            "WEB_ANALYTICS_PATH_CLEANING_SUGGESTIONS_TEAM_IDS",
            ",".join(str(t) for t in WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS),
        )
    )
]

# Model the path-cleaning-suggestion job sends to the AI gateway.
WEB_ANALYTICS_PATH_CLEANING_SUGGESTIONS_MODEL: str = get_from_env(
    "WEB_ANALYTICS_PATH_CLEANING_SUGGESTIONS_MODEL", "claude-haiku-4-5"
)

# Teams whose web analytics queries (overview, paths tile) skip the events↔sessions join
# when nothing in the query (property filters, conversion goal, test-account filters,
# sampling) constrains which sessions qualify. In that shape the join only multiplies
# cost: the sessions-side subquery is re-executed per shard of the events cluster. Trial
# rollout is per-team via comma-separated env var; defaults to the Cloud dogfooding team
# (project 2, same default as the lazy precompute lists) so the fast paths activate there
# on deploy, and to empty on self-hosted where project id 2 is an arbitrary customer.
WEB_ANALYTICS_NO_JOIN_TEAM_IDS: list[int] = [
    int(team_id)
    for team_id in get_list(get_from_env("WEB_ANALYTICS_NO_JOIN_TEAM_IDS", _LAZY_PRECOMPUTE_DEFAULT_TEAM_IDS))
]

# Percentage-of-teams rollout for the no-join fast paths, on top of the explicit
# allowlist above. Bucketing is deterministic per team (team_id % 100) so everyone
# on a team sees numbers from the same code path. 0 disables (allowlist only),
# 100 enrolls every team. Defaults to 100 on US and EU Cloud; self-hosted stays 0.
# Env var overrides in either direction and is the kill switch.
_NO_JOIN_DEFAULT_ROLLOUT_PERCENT = 100 if (CLOUD_DEPLOYMENT or "").upper() in ("US", "EU") and not TEST else 0
WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT: int = get_from_env(
    "WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT", _NO_JOIN_DEFAULT_ROLLOUT_PERCENT, type_cast=int
)

WEB_ANALYTICS_PREDICTIVE_WARMING_ROLLOUT_PERCENT: int = get_from_env(
    "WEB_ANALYTICS_PREDICTIVE_WARMING_ROLLOUT_PERCENT", 0, type_cast=int
)


# Teams whose *filtered* web overview queries (event-property filters only) run as two
# independent scans linked by a session-id set: the events side evaluates the filters and
# collects the matching session ids, then the sessions side aggregates only over that id
# set (pushed below the per-session GROUP BY, executed once via GLOBAL IN instead of per
# shard). Allowlist only — no percent rollout yet. Defaults to the Cloud dogfooding team
# (project 2) on US Cloud, where the pattern was validated against prod; empty on EU
# (pending its ClickHouse upgrade + verification) and on self-hosted, where project id 2
# is an arbitrary customer.
_SESSION_ID_SET_DEFAULT_TEAM_IDS = "2" if (CLOUD_DEPLOYMENT or "").upper() == "US" and not TEST else ""
WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS: list[int] = [
    int(team_id)
    for team_id in get_list(get_from_env("WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS", _SESSION_ID_SET_DEFAULT_TEAM_IDS))
]
# Admission control for long-lived SSE streams: the maximum number of streams
# one worker process serves concurrently. Above the cap, sse_streaming_response()
# returns 503 with a jittered Retry-After instead of opening the stream, keeping
# processes unpinned and health probes responsive. Recovery depends on the
# client: HTTP-level retriers honor Retry-After, but a native EventSource treats
# any non-200 as fatal (readyState CLOSED, no auto-reconnect) and ignores the
# header, so those consumers must reconnect from their onerror handler.
# 0 rejects every stream (emergency lever).
SSE_MAX_CONCURRENT_STREAMS_PER_PROCESS = get_from_env("SSE_MAX_CONCURRENT_STREAMS_PER_PROCESS", 500, type_cast=int)
# The maximum number of AI blob downloads one worker process streams concurrently, and how many
# of them one project may hold. Above either limit, the endpoint returns 503 with a Retry-After.
AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS = get_from_env(
    "AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS", 64, type_cast=int
)
AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROJECT = get_from_env(
    "AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROJECT", 16, type_cast=int
)
# Threads that read and close AI blob streams. They are separate from the event loop's default
# executor, so slow blob reads cannot starve other sync_to_async work in the process.
AI_BLOB_STREAM_THREADS = get_from_env("AI_BLOB_STREAM_THREADS", 16, type_cast=int)

CONTEXT_SELECTION_TIMEOUT_SECONDS = 8.0
