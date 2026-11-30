import re
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from rest_framework.exceptions import ValidationError

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.github_integration_base import GitHubIntegrationError, ReauthorizationRequired
from posthog.models.user_integration import UserGitHubIntegration, UserIntegration

REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
URL = re.compile(r"https?://[^\s<>\[\]()]+", re.IGNORECASE)


def mission_repository(text: str) -> str | None:
    repositories = set()
    for match in URL.finditer(text):
        try:
            url = urlsplit(match[0].rstrip(".,;:!?"))
        except ValueError:
            continue
        if url.netloc.lower() != "github.com":
            continue
        parts = url.path.strip("/").split("/")
        if len(parts) == 2 or (len(parts) == 4 and parts[2] in {"issues", "pull"} and parts[3].isdigit()):
            name = "/".join(parts[:2]).removesuffix(".git").lower()
            if REPOSITORY.fullmatch(name) and name.split("/")[1] not in {".", ".."}:
                repositories.add(name)
    return repositories.pop() if len(repositories) == 1 else None


def selected_repositories(state: dict[str, Any]) -> list[str]:
    names = [
        watch["key"]
        for watch in state.get("topic", {}).get("context_sources", [])
        if watch["connection"] == "github" and watch["kind"] == "repository"
    ]
    if any(not REPOSITORY.fullmatch(name) or name.split("/")[1] in {".", ".."} for name in names):
        raise ValidationError("Choose a valid GitHub repository.")
    return names


def repository_catalog(owner_id: int) -> dict[str, Any]:
    names: set[str] = set()
    connected = False
    unavailable = False
    for row in UserIntegration.objects.filter(user_id=owner_id, kind="github"):
        github = UserGitHubIntegration(row, source="meep_topic_context", priority=Priority.NORMAL)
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


GITHUB_INSTRUCTIONS = (
    "The topic's linked GitHub repositories are its context_sources with connection github; read them with "
    "meep-topic-get. Your sandbox can read GitHub as the person, so gh and git clone work. Nothing is cloned "
    "yet. Clone a linked repository only when the answer needs its code, with git clone --depth 1 "
    "https://github.com/owner/repo. git commit and git push are blocked: to change code, stage with git add, "
    "commit and push with the git_signed_commit tool, and open a pull request with gh pr create. Push to a "
    "default branch only when the person asks. Work only in linked repositories. When the work needs another "
    "repository the person's GitHub account can reach, do not clone it: explain why in reply and return its "
    "full name in suggested_repository. Meep asks the person, and the repository is linked when they approve. "
    "Otherwise return null. When you start a board task that needs code, list the linked repositories it "
    "needs in clone, so the task starts with them; the task can clone the other linked ones itself."
)


def repository_suggestion(candidate: object, state: dict) -> str | dict:
    if not isinstance(candidate, str) or not REPOSITORY.fullmatch(candidate) or candidate.split("/")[1] in {".", ".."}:
        return "Handled"
    if any(name.lower() == candidate.lower() for name in selected_repositories(state)):
        return "Handled"
    return {
        "NeedsYou": {
            "reason": f"Link {candidate} to this topic?",
            "suggestions": [{"LinkRepository": {"repository": candidate, "previous": None}}, "Leave"],
        }
    }


def linked_repositories(task_id: UUID) -> list[str]:
    from products.meep.backend.models import BoardRun, Topic  # noqa: PLC0415

    topic = Topic.objects.unscoped().filter(conversation_id=task_id, deleted=False).first()
    if topic is None:
        run = BoardRun.objects.select_related("topic").filter(task_id=task_id).order_by("-id").first()
        topic = run.topic if run is not None and not run.topic.deleted else None
    return selected_repositories(topic.state) if topic is not None else []
