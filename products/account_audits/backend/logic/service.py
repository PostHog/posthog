import base64
import logging
import secrets
from datetime import timedelta
from uuid import UUID

from django.db import connection, transaction
from django.db.models import Count, F, FilteredRelation, Q
from django.utils import timezone

from posthog.event_usage import groups
from posthog.models import Organization, Team
from posthog.ph_client import ph_scoped_capture
from posthog.utils import get_instance_region

from products.account_audits.backend.facade.contracts import AccountAuditRequest, AccountAuditResult, CreatedCredential
from products.account_audits.backend.logic.execution import create_audit_task
from products.account_audits.backend.models import AccountAuditAdmission, AccountAuditCredential
from products.notebooks.backend.facade import api as notebooks_facade
from products.signals.backend.facade.api import resolve_audit_actor_for_team
from products.skills.backend.facade.api import get_skill_prompt_for_audit

PROJECT_ACTIVITY_WINDOW = timedelta(days=30)
logger = logging.getLogger(__name__)


class AccountAuditService:
    @staticmethod
    def create_credential(created_by_id: int) -> CreatedCredential:
        credential = AccountAuditCredential.objects.create(
            created_by_id=created_by_id,
            signing_secret=f"whsec_{base64.b64encode(secrets.token_bytes(32)).decode()}",
        )
        return CreatedCredential(public_key_id=credential.public_key_id, signing_secret=credential.signing_secret)

    @staticmethod
    def signing_secret_for(public_key_id: UUID) -> str | None:
        return (
            AccountAuditCredential.objects.filter(public_key_id=public_key_id, is_active=True)
            .values_list("signing_secret", flat=True)
            .first()
        )

    @classmethod
    def start(cls, payload: AccountAuditRequest, public_key_id: UUID, webhook_id: str) -> AccountAuditResult:
        credential = AccountAuditCredential.objects.filter(public_key_id=public_key_id, is_active=True).first()
        if credential is None:
            return AccountAuditResult(status="unauthorized")
        if (get_instance_region() or "US") not in ("US", "EU"):
            return AccountAuditResult(status="unavailable")
        organization = Organization.objects.filter(id=payload.organization_id).first()
        if organization is None:
            return AccountAuditResult(status="forbidden")
        try:
            if not organization.is_ai_data_processing_approved:
                team_id = cls._resolve_team_id(payload)
                if team_id is None:
                    return AccountAuditResult(status="invalid")
                with ph_scoped_capture(
                    region="US", event_region=get_instance_region() or "US", raise_on_error=True
                ) as capture:
                    capture(
                        distinct_id=str(organization.id),
                        event="audit_not_run",
                        properties={
                            "organization_id": str(organization.id),
                            "team_id": team_id,
                            "reason": "no ai opt in",
                            "audit_reason": payload.reason,
                            "skill_project": payload.skill_project,
                            "skill_name": payload.skill_name,
                            "$insert_id": f"audit-not-run-{credential.public_key_id}-{webhook_id}",
                        },
                        groups=groups(organization, Team.objects.get(id=team_id)),
                    )
                return AccountAuditResult(status="skipped")
            return cls._admit(payload, credential, webhook_id)
        except Exception:
            logger.exception("account_audit_creation_failed")
            return AccountAuditResult(status="unavailable")

    @classmethod
    def _admit(
        cls, payload: AccountAuditRequest, credential: AccountAuditCredential, webhook_id: str
    ) -> AccountAuditResult:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"account-audit-delivery:{credential.id}:{webhook_id}"],
                )
            existing = (
                AccountAuditAdmission.objects.unscoped().filter(credential=credential, webhook_id=webhook_id).first()
            )
            if existing is not None:
                if (
                    existing.organization_id != payload.organization_id
                    or (payload.team_id is not None and existing.team_id != payload.team_id)
                    or existing.reason != payload.reason
                    or existing.skill_project != payload.skill_project
                    or existing.skill_name != payload.skill_name
                ):
                    return AccountAuditResult(status="conflict")
                return AccountAuditResult(status="accepted", task_run_id=existing.task_run_id, team_id=existing.team_id)
            team_id = cls._resolve_team_id(payload)
            if team_id is None:
                return AccountAuditResult(status="invalid")
            actor_id = resolve_audit_actor_for_team(team_id)
            if actor_id is None:
                return AccountAuditResult(status="forbidden")
            skill = get_skill_prompt_for_audit(team_id=payload.skill_project, skill_name=payload.skill_name)
            if skill is None or not skill.body.strip():
                return AccountAuditResult(status="skill_unavailable")
            notebook = notebooks_facade.create_notebook(
                team_id,
                title="Account audit",
                content={"type": "doc", "content": []},
                text_content="",
                created_by_id=actor_id,
                last_modified_by_id=actor_id,
                visibility="unlisted",
                creation_source="server",
            )
            run_id = create_audit_task(
                team_id=team_id,
                user_id=actor_id,
                skill=skill,
                notebook_short_id=notebook.short_id,
                reason=payload.reason,
            )
            AccountAuditAdmission.objects.for_team(team_id).create(
                credential=credential,
                webhook_id=webhook_id,
                organization_id=payload.organization_id,
                team_id=team_id,
                reason=payload.reason,
                skill_project=payload.skill_project,
                skill_name=payload.skill_name,
                task_run_id=run_id,
                notebook_short_id=notebook.short_id,
            )
        return AccountAuditResult(status="accepted", task_run_id=run_id, team_id=team_id)

    @staticmethod
    def _resolve_team_id(request: AccountAuditRequest) -> int | None:
        teams = Team.objects.filter(organization_id=request.organization_id).exclude(project__is_pending_deletion=True)
        team_id = request.team_id
        if team_id is not None:
            # Admission reads canonicalize a child environment ID to its parent, so a child ID could never finalize.
            return teams.filter(id=team_id, parent_team__isnull=True).values_list("id", flat=True).first()
        return (
            teams.filter(id=F("project_id"), parent_team__isnull=True, is_demo=False)
            .alias(
                recent_views=FilteredRelation(
                    "filesystemviewlog",
                    condition=Q(filesystemviewlog__viewed_at__gte=timezone.now() - PROJECT_ACTIVITY_WINDOW),
                )
            )
            .values("id", "project__created_at")
            .annotate(recent_active_users=Count("recent_views__user_id", distinct=True))
            .order_by("-recent_active_users", "project__created_at", "id")
            .values_list("id", flat=True)
            .first()
        )
