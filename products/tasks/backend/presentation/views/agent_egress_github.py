import hashlib
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from threading import Lock
from typing import cast
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError

from drf_spectacular.utils import extend_schema
from pydantic import ValidationError
from rest_framework.exceptions import Throttled
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from posthog.auth import ScopedServiceJWTAuthentication
from posthog.jwt import PosthogJwtAudience
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose
from posthog.token_bucket import BucketUnavailable, Budget, consume

from products.tasks.backend.facade.egress import (
    GitHubGrantUnavailable,
    GitHubReadError,
    GitHubReadRequest,
    GitHubReadResult,
    execute_github_read,
)

logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 4096
GITHUB_READ_BUDGET = Budget(burst=60, per_hour=7200)
_inflight_teams: set[int] = set()
_inflight_lock = Lock()


@contextmanager
def _team_slot(team_id: int) -> Iterator[bool]:
    with _inflight_lock:
        acquired = team_id not in _inflight_teams
        if acquired:
            _inflight_teams.add(team_id)
    try:
        yield acquired
    finally:
        if acquired:
            with _inflight_lock:
                _inflight_teams.remove(team_id)


AGENT_EGRESS_GITHUB_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.AGENT_EGRESS_GITHUB,
    settings_name="AGENT_EGRESS_GITHUB_JWT_SECRETS",
    default_ttl=timedelta(seconds=30),
)


class AgentEgressGitHubAuthentication(ScopedServiceJWTAuthentication):
    purpose = AGENT_EGRESS_GITHUB_PURPOSE


class AgentEgressGitHubViewSet(ViewSet):
    authentication_classes = [AgentEgressGitHubAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["post"]

    def finalize_response(self, request: Request, response: Response, *args: object, **kwargs: object) -> Response:
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    @extend_schema(exclude=True, request=GitHubReadRequest, responses={200: GitHubReadResult})
    def create(self, request: Request, parent_lookup_team_id: str, run_id: str, execution_id: str) -> Response:
        if request.META.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"}:
            return Response({"detail": "github_access_denied"}, status=403)
        if not request.is_secure() or not settings.AGENT_EGRESS_REGION:
            return Response({"detail": "github_unavailable"}, status=503)
        raw = request.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            return Response({"detail": "github_request_too_large"}, status=413)
        if request.query_params or request.content_type != "application/json":
            return Response({"detail": "github_invalid_request"}, status=400)
        try:
            operation = GitHubReadRequest.model_validate_json(raw)
        except ValidationError:
            return Response({"detail": "github_invalid_request"}, status=400)
        claims = cast(Mapping[str, object], request.auth)
        issued_at, expires_at = claims.get("iat"), claims.get("exp")
        if (
            type(issued_at) is not int
            or type(expires_at) is not int
            or not 0 < expires_at - issued_at <= 30
            or claims.get("aud") != AGENT_EGRESS_GITHUB_PURPOSE.audience.value
            or claims.get("sub") != run_id
            or claims.get("execution_id") != execution_id
            or claims.get("region") != settings.AGENT_EGRESS_REGION
            or claims.get("operation") != operation.operation.value
            or claims.get("repository") != operation.repository
            or claims.get("body_sha256") != hashlib.sha256(raw).hexdigest()
        ):
            return Response({"detail": "github_access_denied"}, status=403)
        return self._execute(operation, int(parent_lookup_team_id), UUID(run_id), UUID(execution_id))

    def _execute(self, operation: GitHubReadRequest, team_id: int, run_id: UUID, execution_id: UUID) -> Response:
        decision = consume(f"agent_egress_github:{team_id}:{execution_id}", GITHUB_READ_BUDGET)
        if isinstance(decision, BucketUnavailable):
            logger.warning("agent_egress_github_budget_unavailable", extra={"team_id": team_id})
            return Response({"detail": "github_unavailable"}, status=503)
        if not decision.allowed:
            raise Throttled(wait=decision.retry_after)
        try:
            with _team_slot(team_id) as acquired:
                if not acquired:
                    return Response(
                        {"detail": "github_concurrency_exhausted"}, status=429, headers={"Retry-After": "1"}
                    )
                result = execute_github_read(
                    team_id=team_id,
                    run_id=run_id,
                    execution_id=execution_id,
                    region=settings.AGENT_EGRESS_REGION,
                    request=operation,
                )
        except GitHubReadError as error:
            response = Response({"detail": error.code}, status=error.status)
            if error.retry_after is not None:
                response["Retry-After"] = str(error.retry_after)
            return response
        except (ImproperlyConfigured, DatabaseError, GitHubGrantUnavailable) as error:
            logger.warning(
                "agent_egress_github_unavailable",
                extra={"error_type": type(error).__name__, "team_id": team_id},
            )
            return Response({"detail": "github_unavailable"}, status=503)
        return Response(result.model_dump(mode="json"))
