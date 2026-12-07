import os

from posthog.settings.base_variables import BASE_DIR
from posthog.settings.utils import get_from_env, get_list, str_to_bool

# Credentials service. Both unset (the default) means credential reads fall back to the
# local environment; see posthog/credentials_service/client.py for the contract.
CREDENTIALS_SERVICE_URL = get_from_env("CREDENTIALS_SERVICE_URL", "")
# Comma-separated `new,old`, newest first. Per deployment, not fleet-wide.
CREDENTIALS_SERVICE_JWT_SECRET = get_from_env("CREDENTIALS_SERVICE_JWT_SECRET", "")
# Path of a mounted file with the Ed25519 private key (PEM) that signs integrations tokens. Per deployment.
# The key is never an environment variable value. Read once per process.
CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH = get_from_env(
    "CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH", ""
)
# Where the integrations SDK keeps integration rows: "django" (the `Integration` model) or "service"
# (the credentials service, with the URL and the signing key path above). See posthog/integrations/backend/.
INTEGRATIONS_STORAGE_BACKEND = get_from_env("INTEGRATIONS_STORAGE_BACKEND", "django")

HUBSPOT_APP_CLIENT_ID = get_from_env("HUBSPOT_APP_CLIENT_ID", "")
HUBSPOT_APP_CLIENT_SECRET = get_from_env("HUBSPOT_APP_CLIENT_SECRET", "")

SNAPCHAT_APP_CLIENT_ID = get_from_env("SNAPCHAT_APP_CLIENT_ID", "")
SNAPCHAT_APP_CLIENT_SECRET = get_from_env("SNAPCHAT_APP_CLIENT_SECRET", "")

INTERCOM_APP_CLIENT_ID = get_from_env("INTERCOM_APP_CLIENT_ID", "")
INTERCOM_APP_CLIENT_SECRET = get_from_env("INTERCOM_APP_CLIENT_SECRET", "")

# Resend registers a confidential OAuth client (token_endpoint_auth_method=client_secret_post) via
# its dynamic client registration API (POST https://api.resend.com/oauth/register). Empty defaults
# keep the app importable and the OAuth auth method dormant until the client is provisioned.
RESEND_APP_CLIENT_ID = get_from_env("RESEND_APP_CLIENT_ID", "")
RESEND_APP_CLIENT_SECRET = get_from_env("RESEND_APP_CLIENT_SECRET", "")
MESSAGING_RESEND_API_URL = get_from_env("MESSAGING_RESEND_API_URL", "https://api.resend.com")
MESSAGING_POSTMARK_API_URL = get_from_env("MESSAGING_POSTMARK_API_URL", "https://api.postmarkapp.com")
MESSAGING_SENDGRID_API_URL = get_from_env("MESSAGING_SENDGRID_API_URL", "https://api.sendgrid.com")
MESSAGING_SENDGRID_EU_API_URL = get_from_env("MESSAGING_SENDGRID_EU_API_URL", "https://api.eu.sendgrid.com")
MESSAGING_MAILGUN_US_API_URL = get_from_env("MESSAGING_MAILGUN_US_API_URL", "https://api.mailgun.net")
MESSAGING_MAILGUN_EU_API_URL = get_from_env("MESSAGING_MAILGUN_EU_API_URL", "https://api.eu.mailgun.net")
# `{dc}` is the data center from the end of the customer's key, such as us21.
MESSAGING_MAILCHIMP_API_URL = get_from_env("MESSAGING_MAILCHIMP_API_URL", "https://{dc}.api.mailchimp.com")

# Apple Ads service provider OAuth. Apple issues no static client secret: the client secret is an
# ES256 JWT this app signs per token request with the private key whose public half was registered
# in Apple Ads (see posthog/models/integration/apple_ads.py). Empty defaults keep the app importable
# and the OAuth auth method dormant until the service provider registration is provisioned.
APPLE_ADS_APP_CLIENT_ID = get_from_env("APPLE_ADS_APP_CLIENT_ID", "")
APPLE_ADS_APP_TEAM_ID = get_from_env("APPLE_ADS_APP_TEAM_ID", "")
APPLE_ADS_APP_KEY_ID = get_from_env("APPLE_ADS_APP_KEY_ID", "")
# PEM body of the EC P-256 private key. Newlines may be escaped as literal \n.
APPLE_ADS_APP_PRIVATE_KEY = get_from_env("APPLE_ADS_APP_PRIVATE_KEY", "")

SALESFORCE_CONSUMER_KEY = get_from_env("SALESFORCE_CONSUMER_KEY", "")
SALESFORCE_CONSUMER_SECRET = get_from_env("SALESFORCE_CONSUMER_SECRET", "")

LINKEDIN_APP_CLIENT_ID = get_from_env("LINKEDIN_APP_CLIENT_ID", "")
LINKEDIN_APP_CLIENT_SECRET = get_from_env("LINKEDIN_APP_CLIENT_SECRET", "")

GOOGLE_ADS_APP_CLIENT_ID = get_from_env("GOOGLE_ADS_APP_CLIENT_ID", "")
GOOGLE_ADS_APP_CLIENT_SECRET = get_from_env("GOOGLE_ADS_APP_CLIENT_SECRET", "")
GOOGLE_ADS_DEVELOPER_TOKEN = get_from_env("GOOGLE_ADS_DEVELOPER_TOKEN", "")

GOOGLE_SEARCH_CONSOLE_APP_CLIENT_ID = get_from_env("GOOGLE_SEARCH_CONSOLE_APP_CLIENT_ID", "")
GOOGLE_SEARCH_CONSOLE_APP_CLIENT_SECRET = get_from_env("GOOGLE_SEARCH_CONSOLE_APP_CLIENT_SECRET", "")

GOOGLE_ANALYTICS_APP_CLIENT_ID = get_from_env("GOOGLE_ANALYTICS_APP_CLIENT_ID", "")
GOOGLE_ANALYTICS_APP_CLIENT_SECRET = get_from_env("GOOGLE_ANALYTICS_APP_CLIENT_SECRET", "")

GOOGLE_CALENDAR_APP_CLIENT_ID = get_from_env("GOOGLE_CALENDAR_APP_CLIENT_ID", "")
GOOGLE_CALENDAR_APP_CLIENT_SECRET = get_from_env("GOOGLE_CALENDAR_APP_CLIENT_SECRET", "")

# Registered in the Google Cloud console with the AdMob API enabled. Empty defaults keep the
# connector dormant until the client exists.
GOOGLE_ADMOB_APP_CLIENT_ID = get_from_env("GOOGLE_ADMOB_APP_CLIENT_ID", "")
GOOGLE_ADMOB_APP_CLIENT_SECRET = get_from_env("GOOGLE_ADMOB_APP_CLIENT_SECRET", "")

# Registered in the Google Cloud console with the YouTube Analytics API and the YouTube Data API
# enabled. Empty defaults keep the app importable and the connector dormant until the client exists.
YOUTUBE_ANALYTICS_APP_CLIENT_ID = get_from_env("YOUTUBE_ANALYTICS_APP_CLIENT_ID", "")
YOUTUBE_ANALYTICS_APP_CLIENT_SECRET = get_from_env("YOUTUBE_ANALYTICS_APP_CLIENT_SECRET", "")

SOCIAL_AUTH_GOOGLE_OAUTH2_KEY = get_from_env("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY", "")
SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET = get_from_env("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET", "")

LINEAR_APP_CLIENT_ID = get_from_env("LINEAR_APP_CLIENT_ID", "")
LINEAR_APP_CLIENT_SECRET = get_from_env("LINEAR_APP_CLIENT_SECRET", "")
# The signing secret from the Linear App's webhook settings. Empty leaves `webhooks/linear` unconfigured.
LINEAR_APP_WEBHOOK_SECRET = get_from_env("LINEAR_APP_WEBHOOK_SECRET", "")

# The base64 keys, newest first and comma-separated so the key can rotate, that the docs feedback CDP destination signs its pings with. Empty leaves `webhooks/knowledge_writer/docs-reports` unconfigured.
DOCS_REPORT_WEBHOOK_SECRET = get_from_env("DOCS_REPORT_WEBHOOK_SECRET", "")

HELPSCOUT_APP_CLIENT_ID = get_from_env("HELPSCOUT_APP_CLIENT_ID", "")
HELPSCOUT_APP_CLIENT_SECRET = get_from_env("HELPSCOUT_APP_CLIENT_SECRET", "")

GITHUB_APP_CLIENT_ID = get_from_env("GITHUB_APP_CLIENT_ID", "")
GITHUB_APP_PRIVATE_KEY = get_from_env("GITHUB_APP_PRIVATE_KEY", "")
# OAuth *secret* for the same GitHub App as above - generated in the App's settings
# when "Request user authorization during installation" is enabled.
# Used with GITHUB_APP_CLIENT_ID to exchange an authorization code for a user access token,
# which is separate from the private key used for App-as-App JWT signing.
GITHUB_APP_CLIENT_SECRET = get_from_env("GITHUB_APP_CLIENT_SECRET", "")
GITHUB_APP_SLUG = get_from_env("GITHUB_APP_SLUG", "")
GITHUB_WEBHOOK_SECRET = get_from_env("GITHUB_WEBHOOK_SECRET", "")

SLACK_APP_CLIENT_ID = get_from_env("SLACK_APP_CLIENT_ID", "")
SLACK_APP_CLIENT_SECRET = get_from_env("SLACK_APP_CLIENT_SECRET", "")
SLACK_APP_SIGNING_SECRET = get_from_env("SLACK_APP_SIGNING_SECRET", "")
SUPPORT_SLACK_APP_CLIENT_ID = get_from_env("SUPPORT_SLACK_APP_CLIENT_ID", "")
SUPPORT_SLACK_APP_CLIENT_SECRET = get_from_env("SUPPORT_SLACK_APP_CLIENT_SECRET", "")
SUPPORT_SLACK_SIGNING_SECRET = get_from_env("SUPPORT_SLACK_SIGNING_SECRET", "")

SUPPORT_TEAMS_APP_ID = get_from_env("SUPPORT_TEAMS_APP_ID", "")
SUPPORT_TEAMS_APP_SECRET = get_from_env("SUPPORT_TEAMS_APP_SECRET", "")
# Set only for a SingleTenant Azure Bot; leave empty for MultiTenant.
SUPPORT_TEAMS_APP_TENANT_ID = get_from_env("SUPPORT_TEAMS_APP_TENANT_ID", "")
# Teams Store catalog id, not the bot's Azure AD id; needed for Graph installedApps.
SUPPORT_TEAMS_CATALOG_APP_ID = get_from_env("SUPPORT_TEAMS_CATALOG_APP_ID", "")

CONVERSATIONS_EMAIL_INBOUND_DOMAIN = get_from_env("CONVERSATIONS_EMAIL_INBOUND_DOMAIN", "")
CONVERSATIONS_EMAIL_WEBHOOK_SIGNING_KEY = get_from_env("CONVERSATIONS_EMAIL_WEBHOOK_SIGNING_KEY", "")
CONVERSATIONS_EMAIL_MAILGUN_API_KEY = get_from_env("CONVERSATIONS_EMAIL_MAILGUN_API_KEY", "")
CONVERSATIONS_HMAC_SIGNING_SECRET = get_from_env("CONVERSATIONS_HMAC_SIGNING_SECRET", "")

# Stamphog runs as its own dedicated GitHub App (separate identity from the core
# GITHUB_APP_* above), so it carries its own App id, JWT-signing private key, and
# webhook secret. Empty defaults keep the app importable when Stamphog is unconfigured.
STAMPHOG_GITHUB_APP_ID = get_from_env("STAMPHOG_GITHUB_APP_ID", "")
STAMPHOG_GITHUB_APP_PRIVATE_KEY = get_from_env("STAMPHOG_GITHUB_APP_PRIVATE_KEY", "")
STAMPHOG_GITHUB_APP_WEBHOOK_SECRET = get_from_env("STAMPHOG_GITHUB_APP_WEBHOOK_SECRET", "")
# OAuth client id/secret for the Stamphog App's user-to-server authorization flow (enabled via
# "Request user authorization during installation"). Used to exchange the post-install `code` for a
# user access token and prove the caller actually owns the installation before its repos are bound to
# their team. Separate from the JWT-signing private key above. Empty until the App is provisioned, in
# which case installation binding fails closed.
STAMPHOG_GITHUB_APP_CLIENT_ID = get_from_env("STAMPHOG_GITHUB_APP_CLIENT_ID", "")
STAMPHOG_GITHUB_APP_CLIENT_SECRET = get_from_env("STAMPHOG_GITHUB_APP_CLIENT_SECRET", "")
# URL-friendly App name in github.com/apps/<slug>; the install URL is built from it. Empty until
# the App is provisioned, in which case the install-info endpoint returns a blank install URL.
STAMPHOG_GITHUB_APP_SLUG = get_from_env("STAMPHOG_GITHUB_APP_SLUG", "")
# Extra outbound domains the review sandbox may reach, on top of the built-in allowlist (GitHub,
# PyPI, the LLM gateway host, the PostHog capture host). Comma-separated; an ops escape hatch for
# when a legitimate dependency host is missing — never a way to open the sandbox wide.
STAMPHOG_SANDBOX_EXTRA_EGRESS_DOMAINS = get_list(get_from_env("STAMPHOG_SANDBOX_EXTRA_EGRESS_DOMAINS", ""))
# The review engine's entrypoint, whose PEP 723 header lists the engine's pinned deps. A settings
# constant rather than an import, so the tasks product can bake those deps into the
# STAMPHOG_REVIEW sandbox image without a tasks -> stamphog dependency.
STAMPHOG_REVIEW_ENGINE_SCRIPT = os.path.join(
    BASE_DIR, "products", "stamphog", "packages", "pr-approval-agent", "review_local.py"
)
# Models the reviewer's per-run gateway token may call, comma-separated; empty leaves the token
# unpinned. Set per region in charts (temporal-worker-stamphog); pin every model the Agent SDK
# uses in a review, including its small utility model.
STAMPHOG_REVIEWER_TOKEN_ALLOWED_MODELS = get_list(get_from_env("STAMPHOG_REVIEWER_TOKEN_ALLOWED_MODELS", ""))
# The in-product "Publish to community" flow runs as its own dedicated GitHub App, installed on the
# PostHog/community-skills repo alone. It does not fall back to the core GITHUB_APP_* App above,
# which is installed across the whole PostHog org: a dedicated App cannot reach another repository
# whatever the publish path asks it for. One App serves every region, so the client id and the
# installation id below hold the same value everywhere, and only the private key is per-region.
COMMUNITY_SKILLS_GITHUB_APP_CLIENT_ID = get_from_env("COMMUNITY_SKILLS_GITHUB_APP_CLIENT_ID", "")
COMMUNITY_SKILLS_GITHUB_APP_PRIVATE_KEY = get_from_env("COMMUNITY_SKILLS_GITHUB_APP_PRIVATE_KEY", "")
# Installation id of that App on the PostHog/community-skills repo. Empty (the default) disables
# publishing → the endpoint returns 503 and the UI falls back to the manual-PR path.
COMMUNITY_SKILLS_GITHUB_INSTALLATION_ID = get_from_env("COMMUNITY_SKILLS_GITHUB_INSTALLATION_ID", "")
# Bare repo name (no owner prefix) — the owner is the App installation's account. Defaults to the
# PostHog/community-skills repo. Publish-only: the hourly catalog sync reads its registry from the
# repo pinned in community_skill_sync.py, so pointing this elsewhere sends pull requests to a repo the
# sync does not read back.
COMMUNITY_SKILLS_GITHUB_REPO = get_from_env("COMMUNITY_SKILLS_GITHUB_REPO", "community-skills")
# Secrets that derive the opaque `publisher_key` a publish writes into its public SKILL.md, so a later
# publish onto a listed skill can be matched to the team that published it. Comma-separated, newest
# first: the first derives the key a publish writes, and every one is tried when a listed key is
# compared, so a retired secret stays in the list while skills published under it are listed. Set a
# different value per region. Empty (the default) disables publishing, the same as an unset installation.
COMMUNITY_SKILLS_PUBLISHER_KEY_SECRETS = get_from_env("COMMUNITY_SKILLS_PUBLISHER_KEY_SECRETS", "")

META_ADS_APP_CLIENT_ID = get_from_env("META_ADS_APP_CLIENT_ID", "")
META_ADS_APP_CLIENT_SECRET = get_from_env("META_ADS_APP_CLIENT_SECRET", "")

# Instagram professional accounts authorize through Facebook Login, so these may point at the
# same Meta app as META_ADS_APP_* — the two grants differ only in the scopes they request.
INSTAGRAM_APP_CLIENT_ID = get_from_env("INSTAGRAM_APP_CLIENT_ID", "")
INSTAGRAM_APP_CLIENT_SECRET = get_from_env("INSTAGRAM_APP_CLIENT_SECRET", "")

BING_ADS_CLIENT_ID = get_from_env("BING_ADS_CLIENT_ID", "")
BING_ADS_CLIENT_SECRET = get_from_env("BING_ADS_CLIENT_SECRET", "")
BING_ADS_CLIENT_ID_FALLBACK = get_from_env("BING_ADS_CLIENT_ID_FALLBACK", "")
BING_ADS_CLIENT_SECRET_FALLBACK = get_from_env("BING_ADS_CLIENT_SECRET_FALLBACK", "")
BING_ADS_DEVELOPER_TOKEN = get_from_env("BING_ADS_DEVELOPER_TOKEN", "")

TWITTER_ADS_CONSUMER_KEY = get_from_env("TWITTER_ADS_CONSUMER_KEY", "")
TWITTER_ADS_CONSUMER_SECRET = get_from_env("TWITTER_ADS_CONSUMER_SECRET", "")

REDDIT_ADS_CLIENT_ID = get_from_env("REDDIT_ADS_CLIENT_ID", "")
REDDIT_ADS_CLIENT_SECRET = get_from_env("REDDIT_ADS_CLIENT_SECRET", "")

PINTEREST_ADS_CLIENT_ID = get_from_env("PINTEREST_ADS_CLIENT_ID", "")
PINTEREST_ADS_CLIENT_SECRET = get_from_env("PINTEREST_ADS_CLIENT_SECRET", "")

TIKTOK_ADS_CLIENT_ID = get_from_env("TIKTOK_ADS_CLIENT_ID", "")
TIKTOK_ADS_CLIENT_SECRET = get_from_env("TIKTOK_ADS_CLIENT_SECRET", "")

CLICKUP_APP_CLIENT_ID = get_from_env("CLICKUP_APP_CLIENT_ID", "")
CLICKUP_APP_CLIENT_SECRET = get_from_env("CLICKUP_APP_CLIENT_SECRET", "")

ATLASSIAN_APP_CLIENT_ID = get_from_env("ATLASSIAN_APP_CLIENT_ID", "")
ATLASSIAN_APP_CLIENT_SECRET = get_from_env("ATLASSIAN_APP_CLIENT_SECRET", "")

# Stripe requires a more complex OAuth setup: we authenticate with Stripe, then exchange tokens
# with our internal OAuth system to allow the Stripe app to make API calls to users' PostHog instances.
# We also support their agentic provisioning protocol which requires us to check even more stuff
# - STRIPE_APP_CLIENT_ID: The app's public client ID, used in the OAuth authorize redirect URL
# - STRIPE_APP_OVERRIDE_AUTHORIZE_URL: Optional override for testing (e.g., with a channel link URL)
# - STRIPE_APP_SECRET_KEY: API secret key used for HTTP Basic auth during live token exchange/refresh
# - STRIPE_POSTHOG_OAUTH_CLIENT_ID: Client ID of the PostHog OAuthApplication the provisioning
#   orchestrator authenticates as. Tokens on this application may mint deep-link login sessions.
# - STRIPE_MARKETPLACE_OAUTH_CLIENT_ID: Client ID of a separate PostHog OAuthApplication for the
#   marketplace app's own token. That token is written into the customer's Stripe Secret Store at
#   account scope, so every member of their Stripe account can read it. It must not share an
#   application with the orchestrator, because the provisioning namespace authorizes on application
#   identity alone. Left unset, a new install gets no PostHog credential.
# - STRIPE_SIGNING_SECRET: Used to verify the authenticity of incoming webhook/agentic provisioning requests from Stripe
STRIPE_APP_CLIENT_ID = get_from_env("STRIPE_APP_CLIENT_ID", "")
STRIPE_APP_OVERRIDE_AUTHORIZE_URL = get_from_env("STRIPE_APP_OVERRIDE_AUTHORIZE_URL", "")
STRIPE_APP_SECRET_KEY = get_from_env("STRIPE_APP_SECRET_KEY", "")
STRIPE_POSTHOG_OAUTH_CLIENT_ID = get_from_env("STRIPE_POSTHOG_OAUTH_CLIENT_ID", "")
STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = get_from_env("STRIPE_MARKETPLACE_OAUTH_CLIENT_ID", "")
STRIPE_SIGNING_SECRET = get_from_env("STRIPE_SIGNING_SECRET", "")

# WorkOS Radar (bot/fraud detection for auth flows)
WORKOS_RADAR_API_KEY = get_from_env("WORKOS_RADAR_API_KEY", "")
WORKOS_RADAR_ENABLED = get_from_env("WORKOS_RADAR_ENABLED", False, type_cast=str_to_bool)
# Public WorkOS client ID. The login page loads the Radar browser script with it, and the
# script's token lets Radar link device signals to the attempt.
WORKOS_RADAR_CLIENT_ID = get_from_env("WORKOS_RADAR_CLIENT_ID", "")
# Success reports per minute. WorkOS allows each API key 1,000 /radar/* requests per minute, and the checks use the rest.
WORKOS_RADAR_REPORT_EGRESS_PER_MINUTE_BUDGET = get_from_env(
    "WORKOS_RADAR_REPORT_EGRESS_PER_MINUTE_BUDGET", 300, type_cast=int
)

# Cloudflare Turnstile (challenge verification for Radar "challenge" verdict)
CLOUDFLARE_TURNSTILE_SECRET_KEY = get_from_env("CLOUDFLARE_TURNSTILE_SECRET_KEY", "")
CLOUDFLARE_TURNSTILE_SITE_KEY = get_from_env("CLOUDFLARE_TURNSTILE_SITE_KEY", "")

# PandaDoc (for legal documents: BAA/DPA). One template per document variant.
# Each call needs the matching template id, so we keep them as separate env vars —
# rotating one (e.g., when Legal updates the DPA copy) doesn't touch the others.
PANDADOC_API_BASE_URL = get_from_env("PANDADOC_API_BASE_URL", "https://api.pandadoc.com")
PANDADOC_API_KEY = get_from_env("PANDADOC_API_KEY", "")
PANDADOC_WEBHOOK_SECRET = get_from_env("PANDADOC_WEBHOOK_SECRET", "")
PANDADOC_BAA_TEMPLATE_ID = get_from_env("PANDADOC_BAA_TEMPLATE_ID", "")
PANDADOC_DPA_TEMPLATE_ID = get_from_env("PANDADOC_DPA_TEMPLATE_ID", "")

# Unlayer (server-side email design → HTML rendering for message templates)
UNLAYER_API_KEY = get_from_env("UNLAYER_API_KEY", "")
UNLAYER_API_BASE_URL = get_from_env("UNLAYER_API_BASE_URL", "https://api.unlayer.com")

# Outbound budget for one Browserless fleet, shared by every caller pointed at it. Browserless
# meters concurrent sessions, and a session is held for the whole page load, so these count
# browser loads rather than API calls. Sized above normal draw: the budget is there to stop one
# consumer exhausting the fleet, not to pace healthy traffic.
BROWSERLESS_EGRESS_PER_MINUTE_BUDGET = get_from_env("BROWSERLESS_EGRESS_PER_MINUTE_BUDGET", 120, type_cast=int)
BROWSERLESS_EGRESS_HOURLY_BUDGET = get_from_env("BROWSERLESS_EGRESS_HOURLY_BUDGET", 2000, type_cast=int)

HEATMAP_BROWSERLESS_URL = get_from_env("HEATMAP_BROWSERLESS_URL", "")
HEATMAP_BROWSERLESS_TOKEN = get_from_env("HEATMAP_BROWSERLESS_TOKEN", "")
# Enable only after verifying that the renderer and its proxies do not log cookie values.
HEATMAP_BROWSERLESS_SCREENSHOT_COOKIES_ENABLED = get_from_env(
    "HEATMAP_BROWSERLESS_SCREENSHOT_COOKIES_ENABLED", False, type_cast=str_to_bool
)
# Browserless /screenshot session cap (ms); must stay under the plan's max-timeout.
HEATMAP_BROWSERLESS_TIMEOUT_MS = get_from_env("HEATMAP_BROWSERLESS_TIMEOUT_MS", 180000, type_cast=int)
HEATMAP_BROWSERLESS_CONNECT_TIMEOUT_MS = get_from_env("HEATMAP_BROWSERLESS_CONNECT_TIMEOUT_MS", 30000, type_cast=int)
HEATMAP_BROWSERLESS_BLOCK_ADS = get_from_env("HEATMAP_BROWSERLESS_BLOCK_ADS", False, type_cast=str_to_bool)

# Lighthouse audits run on the same Browserless fleet as the heatmap screenshots above, over the
# `/performance` REST API rather than `/screenshot`. They get their own settings so one can be
# repointed or switched off without touching the other, and default to the heatmap fleet because
# that is the only Browserless we provision today. Which pages may be audited, and by whom, is
# policy rather than connection config and lives in `posthog/settings/signals.py`.
LIGHTHOUSE_BROWSERLESS_URL = get_from_env("LIGHTHOUSE_BROWSERLESS_URL", HEATMAP_BROWSERLESS_URL)
LIGHTHOUSE_BROWSERLESS_TOKEN = get_from_env("LIGHTHOUSE_BROWSERLESS_TOKEN", HEATMAP_BROWSERLESS_TOKEN)
# Unlike the heatmap render, this one is awaited inside a request handler, so the cap has to fit
# inside the app server's own request timeout rather than the Browserless plan's max — a longer
# budget just means the proxy hangs up first, leaving the run charged for a report it never sees
# and a browser session still running. A throttled desktop load of a heavy marketing page measures
# ~17s, so 60s is generous; raise it only alongside the ingress timeout.
LIGHTHOUSE_BROWSERLESS_TIMEOUT_MS = get_from_env("LIGHTHOUSE_BROWSERLESS_TIMEOUT_MS", 60000, type_cast=int)
LIGHTHOUSE_BROWSERLESS_CONNECT_TIMEOUT_MS = get_from_env(
    "LIGHTHOUSE_BROWSERLESS_CONNECT_TIMEOUT_MS", 10000, type_cast=int
)
# A Lighthouse report carries base64 screenshot and filmstrip blobs; the one measured against
# posthog.com was 1.8 MB. Reject an implausibly large body before it is parsed into worker memory,
# mirroring `HEATMAP_SCREENSHOT_MAX_BYTES`.
LIGHTHOUSE_REPORT_MAX_BYTES = get_from_env("LIGHTHOUSE_REPORT_MAX_BYTES", 32 * 1024 * 1024, type_cast=int)

# PostHog connect — lets a user connect (via the target's OAuth consent flow) to another PostHog
# project to drive its APIs, e.g. dispatching a Task that must run in that project (including one in
# another region, to reach region-resident data). The target may be in a different region OR the
# same one as the connecting project — same-region is just "target region == your region". The
# connecting side is the OAuth *client*: it redirects to the target region's /oauth/authorize and
# exchanges the code against its /oauth/token, so it needs that region's registered app credentials
# plus its public base URL. One entry per region a user may connect TO (your own included). Empty
# defaults keep the app importable until the OAuthApplications are provisioned in each region, in
# which case the connect flow fails closed for the unconfigured region.
POSTHOG_CONNECT_OAUTH_CLIENT_ID_US = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_ID_US", "")
POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_US = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_US", "")
POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU", "")
POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU", "")
POSTHOG_CONNECT_OAUTH_CLIENT_ID_DEV = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_ID_DEV", "")
POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_DEV = get_from_env("POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_DEV", "")
# Public base URL of each target cell's OAuth server. DEV points at the local instance so the flow
# is exercisable end to end against a single dev stack; override via env for a custom dev host.
POSTHOG_CONNECT_BASE_URL_US = get_from_env("POSTHOG_CONNECT_BASE_URL_US", "https://us.posthog.com")
POSTHOG_CONNECT_BASE_URL_EU = get_from_env("POSTHOG_CONNECT_BASE_URL_EU", "https://eu.posthog.com")
POSTHOG_CONNECT_BASE_URL_DEV = get_from_env("POSTHOG_CONNECT_BASE_URL_DEV", "http://localhost:8000")
