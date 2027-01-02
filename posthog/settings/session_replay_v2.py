import os
from typing import Optional

from posthog.settings import get_from_env
from posthog.settings.base_variables import DEBUG, TEST
from posthog.settings.utils import str_to_bool

if TEST or DEBUG:
    SESSION_RECORDING_V2_S3_ENDPOINT = os.getenv("SESSION_RECORDING_V2_S3_ENDPOINT", "http://objectstorage:19000")
    SESSION_RECORDING_V2_S3_ACCESS_KEY_ID: Optional[str] = os.getenv(
        "SESSION_RECORDING_V2_S3_ACCESS_KEY_ID", "object_storage_root_user"
    )
    SESSION_RECORDING_V2_S3_SECRET_ACCESS_KEY: Optional[str] = os.getenv(
        "SESSION_RECORDING_V2_S3_SECRET_ACCESS_KEY", "object_storage_root_password"
    )
else:
    SESSION_RECORDING_V2_S3_ENDPOINT = os.getenv("SESSION_RECORDING_V2_S3_ENDPOINT", "")
    # To enable us to specify that the AWS provided credentials for e.g. the EC2
    # or Fargate task, we default to `None` rather than "" as this will, when
    # passed to boto, result in the correct credentials being used.
    SESSION_RECORDING_V2_S3_ACCESS_KEY_ID = os.getenv("SESSION_RECORDING_V2_S3_ACCESS_KEY_ID", "") or None
    SESSION_RECORDING_V2_S3_SECRET_ACCESS_KEY = os.getenv("SESSION_RECORDING_V2_S3_SECRET_ACCESS_KEY", "") or None

SESSION_RECORDING_V2_S3_ENABLED = get_from_env(
    "SESSION_RECORDING_V2_S3_ENABLED", True if DEBUG else False, type_cast=str_to_bool
)
SESSION_RECORDING_V2_S3_REGION = os.getenv("SESSION_RECORDING_V2_S3_REGION", "us-east-1")
SESSION_RECORDING_V2_S3_BUCKET = os.getenv("SESSION_RECORDING_V2_S3_BUCKET", "posthog")
SESSION_RECORDING_V2_S3_PREFIX = os.getenv("SESSION_RECORDING_V2_S3_PREFIX", "session_recordings")

if TEST or DEBUG:
    RECORDING_API_URL = os.getenv("RECORDING_API_URL", "http://localhost:6741")
else:
    RECORDING_API_URL = os.getenv("RECORDING_API_URL", "")

# A recording-api pool only recording exports call, so an export never queues behind playback.
RECORDING_API_EXPORT_URL = os.getenv("RECORDING_API_EXPORT_URL", RECORDING_API_URL if TEST or DEBUG else "")
# A headless Service over that pool, whose DNS answer lists its ready pods. Without it, a run starts without waiting.
RECORDING_API_EXPORT_PODS_HOST = os.getenv("RECORDING_API_EXPORT_PODS_HOST", "")

# Dedicated signing secret for the team-scoped JWTs that authorize recording-api calls.
# Kept off SECRET_KEY/JWT_SIGNING_KEY (which are fleet-wide) so only the designated minters
# — Django web and the Python Temporal workers — can mint recording-api tokens. Comma-separated
# `new_key,old_key` for rotation: callers sign with the first key, recording-api verifies against
# all. Dev/test default matches the recording-api Node default so local end-to-end calls validate.
RECORDING_API_JWT_SECRET = os.getenv(
    "RECORDING_API_JWT_SECRET", "dev-recording-api-jwt-secret" if (TEST or DEBUG) else ""
)

# Signs the tokens the replay player sends to recording-api's public block route. Kept apart from
# RECORDING_API_JWT_SECRET because the internet-facing recording-api pods hold this key, and an HMAC key that verifies
# can also sign. The dev/test default matches the recording-api Node default. Comma-separated `new,old` for rotation.
RECORDING_API_BLOCKS_JWT_SECRET = os.getenv(
    "RECORDING_API_BLOCKS_JWT_SECRET", "dev-recording-api-blocks-jwt-secret" if (TEST or DEBUG) else ""
)

# Signs the staff read tokens `recording_api_token` mints on toolbox pods, apart from RECORDING_API_JWT_SECRET so the toolbox holds no key that can delete or write.
RECORDING_API_STAFF_JWT_SECRET = os.getenv(
    "RECORDING_API_STAFF_JWT_SECRET", "dev-recording-api-staff-jwt-secret" if (TEST or DEBUG) else ""
)

# Signs the replay player's tokens for replay.ph-proxy.com, which holds the same comma-separated `new,old` keys.
# Never reuse SECRET_KEY or JWT_SIGNING_KEY. No dev default, because a key in public source lets anyone mint tokens.
# Empty means no token, so self-hosted installs never use the proxy.
REPLAY_PROXY_JWT_SECRET = os.getenv("REPLAY_PROXY_JWT_SECRET", "")

# The external-access role that recording exports assume before a customer's role. Customers trust it.
RECORDING_EXPORT_S3_EXTERNAL_ROLE_ARN = os.getenv("RECORDING_EXPORT_S3_EXTERNAL_ROLE_ARN", "")
