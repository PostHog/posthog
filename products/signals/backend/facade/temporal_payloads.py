import re
import asyncio
import hashlib
from collections.abc import Sequence

from django.conf import settings

from temporalio.api.common.v1 import Payload
from temporalio.converter import (
    ExternalStorage,
    StorageDriver,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverSelectContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)

from posthog.storage import object_storage

_INLINE_THRESHOLD_BYTES = 128 * 1024
_PREFIX = "signals/temporal_payloads/v1/"
_WORKFLOW_TYPES = {"signal-emitter", "buffer-signals", "team-signal-grouping-v2"}
# Clients can signal these two long-lived workflows through an untyped handle.
_SIGNAL_TARGET_ID = re.compile(r"(?:buffer-signals|team-signal-grouping-v2)-[0-9]+")


class _SignalPayloadStorageDriver(StorageDriver):
    def name(self) -> str:
        return "posthog-signals-v1"

    async def store(self, context: StorageDriverStoreContext, payloads: Sequence[Payload]) -> list[StorageDriverClaim]:
        if not settings.OBJECT_STORAGE_ENABLED:
            raise object_storage.ObjectStorageError("Signal payload storage is disabled")
        claims = []
        for payload in payloads:
            if payload.metadata.get("encoding") != b"binary/encrypted":
                raise ValueError("Signal payload storage requires encrypted payloads")
            digest = hashlib.sha256(payload.data).hexdigest()
            await asyncio.to_thread(object_storage.write, _PREFIX + digest, payload.data)
            claims.append(StorageDriverClaim({"sha256": digest}))
        return claims

    async def retrieve(
        self, context: StorageDriverRetrieveContext, claims: Sequence[StorageDriverClaim]
    ) -> list[Payload]:
        payloads = []
        for claim in claims:
            digest = claim.claim_data.get("sha256", "")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid signal payload reference")
            data = await asyncio.to_thread(object_storage.read_bytes, _PREFIX + digest)
            if data is None or hashlib.sha256(data).hexdigest() != digest:
                raise object_storage.ObjectStorageError("Missing or corrupt signal payload")
            payloads.append(Payload(metadata={"encoding": b"binary/encrypted"}, data=data))
        return payloads


def signal_payload_storage(*, write_enabled: bool = False) -> ExternalStorage:
    driver = _SignalPayloadStorageDriver()

    def select(context: StorageDriverSelectContext, payload: Payload) -> StorageDriver | None:
        target = context.target
        if not write_enabled or not isinstance(target, StorageDriverWorkflowInfo):
            return None
        if target.type is not None:
            return driver if target.type in _WORKFLOW_TYPES else None
        return driver if _SIGNAL_TARGET_ID.fullmatch(target.id or "") else None

    return ExternalStorage(drivers=[driver], driver_selector=select, payload_size_threshold=_INLINE_THRESHOLD_BYTES)
