import os
from typing import Optional

from posthog.settings.base_variables import DEBUG, TEST
from posthog.settings.object_storage import OBJECT_STORAGE_REGION
from posthog.settings.utils import get_from_env
from posthog.utils import str_to_bool

# S3-compatible store holding managed-migration trial run output (browsable
# JSONL pages + summary), written by the batch-import worker (its TRIAL_BUCKET_*
# config must point at the same bucket/prefix) and read back by the API. Retention
# is enforced by an S3 lifecycle rule on the prefix, not by the application.
if TEST or DEBUG:
    MANAGED_MIGRATIONS_TRIAL_S3_ENDPOINT = os.getenv(
        "MANAGED_MIGRATIONS_TRIAL_S3_ENDPOINT", "http://objectstorage:19000"
    )
    MANAGED_MIGRATIONS_TRIAL_S3_ACCESS_KEY_ID: Optional[str] = os.getenv(
        "MANAGED_MIGRATIONS_TRIAL_S3_ACCESS_KEY_ID", "object_storage_root_user"
    )
    MANAGED_MIGRATIONS_TRIAL_S3_SECRET_ACCESS_KEY: Optional[str] = os.getenv(
        "MANAGED_MIGRATIONS_TRIAL_S3_SECRET_ACCESS_KEY", "object_storage_root_password"
    )
else:
    MANAGED_MIGRATIONS_TRIAL_S3_ENDPOINT = os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_ENDPOINT", "")
    # Default to None (not "") so boto falls back to the ambient AWS credentials
    # (IRSA / instance role) in production.
    MANAGED_MIGRATIONS_TRIAL_S3_ACCESS_KEY_ID = os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_ACCESS_KEY_ID", "") or None
    MANAGED_MIGRATIONS_TRIAL_S3_SECRET_ACCESS_KEY = (
        os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_SECRET_ACCESS_KEY", "") or None
    )

MANAGED_MIGRATIONS_TRIAL_S3_REGION = os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_REGION") or OBJECT_STORAGE_REGION
# Empty bucket outside DEBUG/TEST means trial results are unavailable (the API
# responds accordingly); set it wherever the worker fleet has a trial bucket.
MANAGED_MIGRATIONS_TRIAL_S3_BUCKET = os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_BUCKET", "posthog" if TEST or DEBUG else "")
MANAGED_MIGRATIONS_TRIAL_S3_PREFIX = os.getenv("MANAGED_MIGRATIONS_TRIAL_S3_PREFIX", "trial_runs")

# ARN of the PostHog-owned IAM role the batch import worker runs as. Customers grant this
# role access to their S3 buckets via a cross-account trust policy, so it must stay stable.
MANAGED_MIGRATIONS_IMPORT_ROLE_ARN: str = os.getenv("MANAGED_MIGRATIONS_IMPORT_ROLE_ARN", "")

# Requires the Django pods to be allowed to assume MANAGED_MIGRATIONS_IMPORT_ROLE_ARN,
# so it stays off until that grant exists in the deployment.
MANAGED_MIGRATIONS_VALIDATE_ROLE_ON_CREATE: bool = get_from_env(
    "MANAGED_MIGRATIONS_VALIDATE_ROLE_ON_CREATE", False, type_cast=str_to_bool
)
