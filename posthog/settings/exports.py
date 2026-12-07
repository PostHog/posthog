from django.core.exceptions import ImproperlyConfigured

from posthog.settings.utils import get_from_env

BROWSERLESS_CDP_URL: str = get_from_env("BROWSERLESS_CDP_URL", "")
BROWSERLESS_TOKEN: str = get_from_env("BROWSERLESS_TOKEN", "")
BROWSERLESS_SESSION_TIMEOUT_MS: int = get_from_env("BROWSERLESS_SESSION_TIMEOUT_MS", 180000, type_cast=int)
BROWSERLESS_CONNECT_TIMEOUT_MS: int = get_from_env("BROWSERLESS_CONNECT_TIMEOUT_MS", 30000, type_cast=int)
SUBSCRIPTION_BATCH_RENDER_CHUNK_SIZE: int = get_from_env("SUBSCRIPTION_BATCH_RENDER_CHUNK_SIZE", 10, type_cast=int)
# Subscription exports that one worker runs at once. Each export runs its insight queries one at a time, so this
# also limits the insight queries that subscriptions send to ClickHouse from one worker.
SUBSCRIPTION_EXPORT_MAX_CONCURRENCY_PER_WORKER: int = get_from_env(
    "SUBSCRIPTION_EXPORT_MAX_CONCURRENCY_PER_WORKER", 6, type_cast=int
)
if SUBSCRIPTION_EXPORT_MAX_CONCURRENCY_PER_WORKER <= 0:
    raise ImproperlyConfigured(
        "SUBSCRIPTION_EXPORT_MAX_CONCURRENCY_PER_WORKER must be a positive integer, or no subscription export can run"
    )
