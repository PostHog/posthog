from typing import Any
from uuid import UUID

from rest_framework.exceptions import ValidationError

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.github_integration_base import GitHubIntegrationError, ReauthorizationRequired
from posthog.models.user_integration import UserGitHubIntegration, UserIntegration

from products.hogs.backend.models import BoardRun, Topic
from products.hogs.backend.topic_domain.context import build_repository_keys
from products.hogs.backend.topic_domain.rules import REPOSITORY_SCOPE, permission_overrides, valid_repository


def selected_repositories(state: dict[str, Any]) -> list[str]:
    names = [
        watch["key"]
        for watch in state.get("topic", {}).get("context_sources", [])
        if watch["connection"] == "github" and watch["kind"] == "repository"
    ]
    if any(not valid_repository(name) for name in names):
        raise ValidationError("Choose a valid GitHub repository.")
    return names


def repository_catalog(owner_id: int) -> dict[str, Any]:
    names: set[str] = set()
    connected = False
    unavailable = False
    for row in UserIntegration.objects.filter(user_id=owner_id, kind="github"):
        github = UserGitHubIntegration(row, source="hogs_topic_context", priority=Priority.NORMAL)
        if (
            github.needs_reauthorization
            or github.installation_unavailable()
            or github.user_refresh_token_expired()
            or not github.user_access_token
        ):
            continue
        try:
            repositories = github.list_all_cached_repositories()
        except ReauthorizationRequired:
            continue
        except (GitHubIntegrationError, GitHubRateLimitError):
            unavailable = True
            continue
        connected = True
        names.update(repo["full_name"] for repo in repositories if repo.get("full_name"))
    return {"connected": connected or unavailable, "unavailable": unavailable, "repositories": sorted(names)}


def repository_suggestion(candidate: object, state: dict) -> str | dict:
    if not isinstance(candidate, str) or not valid_repository(candidate):
        return "Handled"
    asking = permission_overrides(state).get(REPOSITORY_SCOPE, {}).get("value") == "Ask"
    linked = any(name.lower() == candidate.lower() for name in selected_repositories(state))
    if linked and (not asking or any(name.lower() == candidate.lower() for name in build_repository_keys(state))):
        return "Handled"
    return {
        "NeedsYou": {
            "reason": f"Allow me to work in {candidate}?"
            if linked
            else f"Link {candidate} so I can open pull requests there?",
            "suggestions": [{"LinkRepository": {"repository": candidate, "previous": None}}, "Leave"],
        }
    }


def linked_repositories(task_id: UUID) -> list[str]:
    topic = Topic.objects.unscoped().filter(conversation_id=task_id, deleted=False).first()
    if topic is None:
        run = BoardRun.objects.unscoped().select_related("topic").filter(task_id=task_id).order_by("-id").first()
        topic = run.topic if run is not None and not run.topic.deleted else None
    return selected_repositories(topic.state) if topic is not None else []


def proposal_repository(task_id: UUID) -> list[str]:
    run = BoardRun.objects.unscoped().select_related("topic").filter(task_id=task_id).order_by("-id").first()
    if run is None or run.topic.deleted or run.topic.archived:
        return []
    proposal = run.topic.state.get("goal_proposals", {}).get(str(run.item_id), {})
    repository = (proposal.get("where") or "").removeprefix("repository:")
    return [repository] if repository in build_repository_keys(run.topic.state) else []
