"""Repo CRUD."""

from __future__ import annotations

from uuid import UUID

from django.db import connections, transaction
from django.db.models import QuerySet

from posthog.egress.limiter.policies import Priority
from posthog.models.scoping.manager import resolve_effective_team_id

from ..db import WRITER_DB
from ..facade.contracts import UpdateRepoInput
from ..models import Repo
from . import baselines, errors, github_api


def get_repo(repo_id: UUID, team_id: int) -> Repo:
    try:
        return Repo.objects.get(id=repo_id, team_id=team_id)
    except Repo.DoesNotExist as e:
        raise errors.RepoNotFoundError(f"Repo {repo_id} not found") from e


def list_repos_for_team(team_id: int) -> QuerySet[Repo]:
    return Repo.objects.filter(team_id=team_id).order_by("-created_at")


def create_repo(team_id: int, repo_external_id: int, repo_full_name: str) -> Repo:
    return Repo.objects.create(
        team_id=team_id,
        repo_external_id=repo_external_id,
        repo_full_name=repo_full_name,
    )


def add_repo_from_github(team_id: int, repo_external_id: int, repo_full_name: str) -> Repo:
    """Create a repo that the team's GitHub installation covers and no other team has.

    Every team posts its commit statuses to the same contexts, so a second team on one repo could
    post statuses over the first team's verdicts.
    """
    github = github_api.get_github_integration_for_team(team_id, Priority.NORMAL)
    is_installed = any(repository["id"] == repo_external_id for repository in github.list_all_cached_repositories())
    if not is_installed:
        raise errors.RepoNotInstalledError(f"The GitHub installation does not cover {repo_full_name}")
    # The cached list can be an hour old, and commit statuses address the repo by name, so the name
    # comes from GitHub at this moment. If the repo was renamed and another repo took the old name,
    # the stale name in the cache would point the statuses at that other repo.
    current_name = github_api.resolve_repo_by_id(github, repo_external_id)
    if current_name is None or current_name.lower() != repo_full_name.lower():
        raise errors.RepoNotInstalledError(f"The GitHub installation does not cover {repo_full_name}")

    with transaction.atomic(using=WRITER_DB):
        # The unique constraint is per team, so only this lock stops two teams that add the same repo
        # at the same time from both passing the check below.
        with connections[WRITER_DB].cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"visual-review-repo:{repo_external_id}"])
        taken = (
            Repo.objects.unscoped()
            .using(WRITER_DB)
            .filter(repo_external_id=repo_external_id)
            .exclude(team_id=resolve_effective_team_id(team_id))
            .exists()
        )
        if taken:
            raise errors.RepoTakenError(f"{repo_full_name} is already set up in another project")
        return create_repo(team_id=team_id, repo_external_id=repo_external_id, repo_full_name=current_name)


def update_repo(input: UpdateRepoInput, team_id: int) -> Repo:
    repo = get_repo(input.repo_id, team_id)
    if input.baseline_file_paths is not None:
        invalid = [
            path for path in input.baseline_file_paths.values() if not baselines.is_valid_baseline_file_path(path)
        ]
        if invalid:
            raise errors.InvalidBaselineFilePathError(
                f"Baseline file paths must be relative paths to a .yml or .yaml file in the repo, outside .github/: {invalid[0]}"
            )
        repo.baseline_file_paths = input.baseline_file_paths
    if input.enable_pr_comments is not None:
        repo.enable_pr_comments = input.enable_pr_comments
    if input.debt_digest_enabled is not None:
        repo.debt_digest_enabled = input.debt_digest_enabled
    if input.auto_quarantine_mode is not None:
        repo.auto_quarantine_mode = input.auto_quarantine_mode
    repo.save()
    return repo
