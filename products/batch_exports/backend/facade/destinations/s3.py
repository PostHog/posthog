"""
S3 destination wiring for batch_exports.

Re-exports the upload consumer and the integration lookup that the warehouse_sources
S3 writer reuses. The S3 client and the credential helpers live in posthog.storage.customer_s3.

Importing this module loads the destination's vendor SDK, so keep it off the
``django.setup()`` path. See ``posthog/test/repo_invariants/test_startup_import_budget.py``.
"""

from products.batch_exports.backend.facade.enums import S3_SUPPORTED_COMPRESSIONS
from products.batch_exports.backend.temporal.destinations.s3_batch_export import (
    ConcurrentS3Consumer,
    IntermittentUploadPartTimeoutError,
    S3IntegrationNotFoundError,
    _get_s3_integration as get_s3_integration,
)
from products.batch_exports.backend.temporal.destinations.utils import render_key_prefix

__all__ = [
    "ConcurrentS3Consumer",
    "IntermittentUploadPartTimeoutError",
    "S3IntegrationNotFoundError",
    "S3_SUPPORTED_COMPRESSIONS",
    "get_s3_integration",
    "render_key_prefix",
]
