"""Reads salted content digests of mirrored rows from `POST /v1/integrations/mirror/digests`.

The route is cross-team and holds the `reconcile` op, which only the worker deployment
(`posthog-worker-django`) may sign. The answer carries digests and row metadata, never config or secrets.
"""

import base64
import secrets
from collections.abc import Sequence
from typing import Any

from posthog.dataclasses import frozen
from posthog.integrations.backend.service_transport import IntegrationServiceError, ServiceTransport

DIGESTS_PATH = "/mirror/digests"
# The page and `legacy_ids` limit of the route.
MAX_DIGEST_ROWS = 1000
DIGEST_SALT_BYTES = 32
UNREADABLE_SECRET = "unreadable_secret"


@frozen
class DigestResult:
    legacy_id: int
    team_id: int
    kind: str
    deleted: bool
    source_version: int
    created_by_id: int | None
    # Lowercase hex. None for a deleted row and for a secret the service cannot read.
    digest: str | None
    digest_error: str | None


@frozen
class DigestPage:
    results: list[DigestResult]
    # The `after_legacy_id` of the next page. None on the last page and for a `legacy_ids` read.
    next_after_legacy_id: int | None


def new_salt() -> bytes:
    return secrets.token_bytes(DIGEST_SALT_BYTES)


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _parse_result(body: Any) -> DigestResult:
    digest = body.get("digest")
    digest_error = body.get("digest_error")
    deleted = body["deleted"]
    if not isinstance(deleted, bool) or not isinstance(digest, str | None) or not isinstance(digest_error, str | None):
        raise TypeError("unexpected field type")
    return DigestResult(
        legacy_id=int(body["legacy_id"]),
        team_id=int(body["team_id"]),
        kind=str(body["kind"]),
        deleted=deleted,
        source_version=int(body["source_version"]),
        created_by_id=_optional_int(body.get("created_by_id")),
        digest=digest,
        digest_error=digest_error,
    )


def _parse_page(answer: Any) -> DigestPage:
    try:
        return DigestPage(
            results=[_parse_result(result) for result in answer["results"]],
            next_after_legacy_id=_optional_int(answer.get("next_after_legacy_id")),
        )
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise IntegrationServiceError(
            "bad_response", "the digests route answered a page it does not document"
        ) from error


class DigestClient:
    def __init__(self, transport: ServiceTransport | None = None) -> None:
        self._transport = transport or ServiceTransport()

    def digests(
        self,
        kind: str,
        *,
        salt: bytes,
        after_legacy_id: int | None = None,
        limit: int = MAX_DIGEST_ROWS,
        legacy_ids: Sequence[int] | None = None,
    ) -> DigestPage:
        """One page of the mirrored rows of `kind` in every team, live and deleted, ordered by legacy id.

        With `legacy_ids`, only those rows; the paging arguments do not apply then.
        Raises `IntegrationServiceUnavailable` when the service fails or is unreachable.
        """
        if len(salt) != DIGEST_SALT_BYTES:
            raise ValueError(f"the digest salt must be {DIGEST_SALT_BYTES} bytes")
        body: dict[str, Any] = {"kind": kind, "salt": base64.b64encode(salt).decode("ascii")}
        if legacy_ids is None:
            body |= {"after_legacy_id": after_legacy_id, "limit": limit}
        else:
            if not 0 < len(legacy_ids) <= MAX_DIGEST_ROWS:
                raise ValueError(f"legacy_ids must hold 1 to {MAX_DIGEST_ROWS} ids")
            body["legacy_ids"] = list(legacy_ids)
        token = self._transport.token("reconcile", team_id=None, kinds=[kind])
        return _parse_page(self._transport.json("POST", DIGESTS_PATH, token, body=body))
