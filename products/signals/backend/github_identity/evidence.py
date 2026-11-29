from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from uuid import UUID

import structlog

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.models import OrganizationMembership, Team
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.models.scoping import team_scope
from posthog.ownership.github_files import AuthenticatedRepoFiles, GitHubFilesFetcher

from products.access_control.backend.facade.contracts import OrganizationRole
from products.signals.backend.models import SignalRepositoryAreaActivity, UserActivitySummary
from products.signals.backend.report_generation.repo_activity import (
    REPO_WIDE_AREA,
    rebuild_repository_activity,
    repository_activity_needs_rebuild,
)

logger = structlog.get_logger(__name__)

CODEOWNERS_LOCATIONS: tuple[str, ...] = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
MAX_EVIDENCE_REPOSITORIES = 3
MAX_PROFILE_LOOKUPS_PER_RUN = 40
MAX_AREAS_PER_ACTOR = 6
MAX_OWNED_PATHS_PER_TEAM = 12
_GITHUB_TEAM_TOKEN_RE = re.compile(r"^@([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9][A-Za-z0-9._-]*)$")
_BOT_LOGIN_SUFFIXES = ("[bot]", "-bot")


@frozen
class GitHubTeamSnapshot:
    provider_organization_id: str
    provider_role_id: str
    slug: str
    name: str
    description: str
    member_logins: tuple[str, ...]


@frozen
class GitHubUserDossier:
    github_login: str
    github_user_id: int | None
    display_name: str | None
    public_email: str | None
    bio: str | None
    company: str | None
    team_slugs: tuple[str, ...]
    commit_count: int
    top_areas: tuple[str, ...]


@frozen
class OrganizationMemberDossier:
    organization_member_id: UUID
    user_id: int
    email: str
    first_name: str
    last_name: str
    role_names: tuple[str, ...]
    activity_headline: str | None
    activity_themes: tuple[str, ...]


@frozen
class GitHubTeamDossier:
    provider_organization_id: str
    provider_role_id: str
    slug: str
    name: str
    description: str
    owned_paths: tuple[str, ...]
    member_logins: tuple[str, ...]
    top_commit_areas: tuple[str, ...]
    matched_member_ids: tuple[UUID, ...]


@frozen
class PostHogRoleDossier:
    role_id: UUID
    name: str
    member_ids: tuple[UUID, ...]
    member_names: tuple[str, ...]


@frozen
class RepositoryDossierSignals:
    areas_by_login: Mapping[str, Counter[str]]
    commits_by_login: Mapping[str, int]
    names_by_login: Mapping[str, str]
    owned_paths_by_team: Mapping[str, Sequence[str]]


def is_bot_github_login(login: str) -> bool:
    normalized = login.strip().lower()
    return not normalized or normalized.endswith(_BOT_LOGIN_SUFFIXES)


def parse_clean_team_logins(raw_logins: object) -> tuple[str, ...]:
    if not isinstance(raw_logins, Sequence) or isinstance(raw_logins, str | bytes):
        return ()
    cleaned = {
        login.strip().lower()
        for login in raw_logins
        if isinstance(login, str) and login.strip() and not is_bot_github_login(login)
    }
    return tuple(sorted(cleaned))


def _bounded_text(raw: object, max_chars: int = 200) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.split()).strip()
    return cleaned[:max_chars] if cleaned else None


def fetch_github_user_profiles(
    github: GitHubIntegration,
    logins: Sequence[str],
    *,
    max_lookups: int = MAX_PROFILE_LOOKUPS_PER_RUN,
) -> dict[str, dict[str, object]]:
    profiles: dict[str, dict[str, object]] = {}
    for raw_login in list(dict.fromkeys(login.strip().lower() for login in logins))[:max_lookups]:
        if is_bot_github_login(raw_login):
            continue
        try:
            response = github.api_request("GET", f"/users/{raw_login}", endpoint="/users/{username}", timeout=10)
        except (GitHubRateLimitError, GitHubEgressBudgetExhausted):
            logger.info("signals.github_identity.profile_lookup_budget_reached", login=raw_login)
            break
        except GitHubIntegrationError:
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("type") != "Bot":
            profiles[raw_login] = payload
    return profiles


def _parse_codeowners_paths_by_team(content: str, github_org: str) -> dict[str, list[str]]:
    org_lower = github_org.strip().lower()
    paths_by_slug: dict[str, list[str]] = defaultdict(list)
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("["):
            continue
        tokens = stripped.split()
        if len(tokens) < 2 or tokens[0].startswith("!"):
            continue
        pattern = tokens[0][:120]
        for owner in tokens[1:]:
            if owner.startswith("#"):
                break
            match = _GITHUB_TEAM_TOKEN_RE.match(owner)
            if match is None or match.group(1).lower() != org_lower:
                continue
            slug = match.group(2).lower()
            bucket = paths_by_slug[slug]
            if pattern not in bucket and len(bucket) < MAX_OWNED_PATHS_PER_TEAM:
                bucket.append(pattern)
    return paths_by_slug


@frozen
class _ContributorStat:
    login: str
    commit_count: int
    display_name: str | None


@frozen
class _MemberActivityDigest:
    headline: str | None
    themes: tuple[str, ...]


def _select_active_evidence_repos(team_id: int, github: GitHubIntegration) -> list[str]:
    try:
        cached_repos = github.list_all_cached_repositories()
    except Exception:
        logger.warning("signals.github_identity.list_repos_failed", team_id=team_id, exc_info=True)
        return []
    eligible = [
        entry
        for entry in cached_repos
        if not entry.get("archived") and isinstance(entry.get("full_name"), str) and "/" in str(entry["full_name"])
    ]
    eligible.sort(key=lambda r: str(r.get("pushed_at") or ""), reverse=True)
    return [str(entry["full_name"]).strip() for entry in eligible[:MAX_EVIDENCE_REPOSITORIES]]


def _maybe_rebuild_repo_activity(team_id: int, normalized_repo: str) -> None:
    try:
        if repository_activity_needs_rebuild(team_id, normalized_repo):
            rebuild_repository_activity(team_id, normalized_repo)
    except Exception:
        logger.info(
            "signals.github_identity.sandbox_activity_rebuild_skipped",
            team_id=team_id,
            repository=normalized_repo,
            exc_info=True,
        )


def _extract_contributor_stat(entry: object) -> _ContributorStat | None:
    if not isinstance(entry, dict):
        return None
    login = str(entry.get("login") or "").strip().lower()
    if not login or is_bot_github_login(login):
        return None
    count = int(entry.get("commit_count") or 0)
    if count <= 0:
        return None
    raw_name = entry.get("name")
    display_name = raw_name.strip()[:120] if isinstance(raw_name, str) and raw_name.strip() else None
    return _ContributorStat(login=login, commit_count=count, display_name=display_name)


def _accumulate_repo_area_activity(
    *,
    team_id: int,
    normalized_repo: str,
    areas_by_login: dict[str, Counter[str]],
    commits_by_login: Counter[str],
    names_by_login: dict[str, str],
) -> None:
    try:
        with team_scope(team_id):
            activity_rows = list(
                SignalRepositoryAreaActivity.objects.filter(
                    team_id=team_id,
                    repository=normalized_repo,
                    refreshed_at__isnull=False,
                )
            )
    except Exception:
        return

    for row in activity_rows:
        contributors = row.contributors if isinstance(row.contributors, list) else ()
        for entry in contributors:
            stat = _extract_contributor_stat(entry)
            if stat is None:
                continue
            if stat.display_name is not None:
                names_by_login.setdefault(stat.login, stat.display_name)
            if row.area == REPO_WIDE_AREA:
                commits_by_login[stat.login] += stat.commit_count
            elif row.area:
                areas_by_login[stat.login][row.area] += stat.commit_count


def _accumulate_repo_codeowners(
    *,
    repo_name: str,
    github: GitHubIntegration,
    github_org: str,
    owned_paths_by_team: dict[str, list[str]],
) -> None:
    try:
        files = AuthenticatedRepoFiles(
            repo_name,
            GitHubFilesFetcher.from_integration(github, priority=github.priority),
        )
        files.read_all(list(CODEOWNERS_LOCATIONS))
        content = next(
            (text for location in CODEOWNERS_LOCATIONS if (text := files.read(location)) is not None),
            None,
        )
        if not content:
            return
        for slug, patterns in _parse_codeowners_paths_by_team(content, github_org).items():
            bucket = owned_paths_by_team[slug]
            for pattern in patterns:
                if pattern not in bucket and len(bucket) < MAX_OWNED_PATHS_PER_TEAM:
                    bucket.append(pattern)
    except Exception:
        logger.info("signals.github_identity.codeowners_read_skipped", repository=repo_name, exc_info=True)


def collect_repository_dossier_signals(
    *,
    team_id: int,
    github: GitHubIntegration,
    github_org: str,
    allow_sandbox_rebuild: bool,
) -> RepositoryDossierSignals:
    """Collect commit area activity per login and CODEOWNERS path patterns per team.

    When ``allow_sandbox_rebuild`` is True and a connected repository has no fresh cached
    activity map, ``rebuild_repository_activity`` runs a shallow history-only clone in a
    short-lived ``SLIM_BASE`` sandbox and joins it against GitHub commit attributions.
    """
    areas_by_login: dict[str, Counter[str]] = defaultdict(Counter)
    commits_by_login: Counter[str] = Counter()
    names_by_login: dict[str, str] = {}
    owned_paths_by_team: dict[str, list[str]] = defaultdict(list)

    for repo_name in _select_active_evidence_repos(team_id, github):
        normalized_repo = repo_name.lower()
        if allow_sandbox_rebuild:
            _maybe_rebuild_repo_activity(team_id, normalized_repo)
        _accumulate_repo_area_activity(
            team_id=team_id,
            normalized_repo=normalized_repo,
            areas_by_login=areas_by_login,
            commits_by_login=commits_by_login,
            names_by_login=names_by_login,
        )
        _accumulate_repo_codeowners(
            repo_name=repo_name,
            github=github,
            github_org=github_org,
            owned_paths_by_team=owned_paths_by_team,
        )

    return RepositoryDossierSignals(
        areas_by_login=areas_by_login,
        commits_by_login=commits_by_login,
        names_by_login=names_by_login,
        owned_paths_by_team=owned_paths_by_team,
    )


def _parse_summary_themes(raw_themes: object) -> tuple[str, ...]:
    if not isinstance(raw_themes, list):
        return ()
    labels: list[str] = []
    for item in raw_themes[:6]:
        if isinstance(item, dict) and (label := _bounded_text(item.get("label"), 80)):
            labels.append(label)
    return tuple(labels)


def _latest_activity_summaries_by_user(
    organization_id: UUID,
    user_ids: Sequence[int],
) -> dict[int, _MemberActivityDigest]:
    org_team_ids = list(Team.objects.filter(organization_id=organization_id).values_list("id", flat=True))
    if not org_team_ids or not user_ids:
        return {}
    summaries_by_user: dict[int, _MemberActivityDigest] = {}
    summary_rows = (
        UserActivitySummary.objects.unscoped()
        .filter(team_id__in=org_team_ids, user_id__in=list(user_ids), generated_at__isnull=False)
        .order_by("-generated_at")
    )
    for srow in summary_rows:
        if srow.user_id in summaries_by_user or not isinstance(srow.summary, dict):
            continue
        headline = _bounded_text(srow.summary.get("headline") or srow.summary.get("summary"), 200)
        summaries_by_user[srow.user_id] = _MemberActivityDigest(
            headline=headline,
            themes=_parse_summary_themes(srow.summary.get("themes")),
        )
    return summaries_by_user


def build_organization_member_dossiers(
    *,
    organization_id: UUID,
    roles: Sequence[OrganizationRole],
) -> list[OrganizationMemberDossier]:
    memberships = list(
        OrganizationMembership.objects.filter(organization_id=organization_id, user__is_active=True)
        .select_related("user")
        .order_by("user_id")
    )
    if not memberships:
        return []

    role_names_by_user: dict[int, list[str]] = defaultdict(list)
    for role in roles:
        for user_id in role.member_user_ids:
            role_names_by_user[user_id].append(role.name)

    summaries_by_user = _latest_activity_summaries_by_user(organization_id, [m.user_id for m in memberships])
    default_digest = _MemberActivityDigest(headline=None, themes=())
    dossiers: list[OrganizationMemberDossier] = []
    for membership in memberships:
        user = membership.user
        digest = summaries_by_user.get(user.id, default_digest)
        dossiers.append(
            OrganizationMemberDossier(
                organization_member_id=membership.id,
                user_id=user.id,
                email=user.email,
                first_name=user.first_name,
                last_name=user.last_name,
                role_names=tuple(sorted(role_names_by_user.get(user.id, ()))),
                activity_headline=digest.headline,
                activity_themes=digest.themes,
            )
        )
    return dossiers


def build_github_user_dossiers(
    *,
    candidate_logins: Sequence[str],
    teams: Sequence[GitHubTeamSnapshot],
    profiles_by_login: Mapping[str, Mapping[str, object]],
    areas_by_login: Mapping[str, Counter[str]],
    commits_by_login: Mapping[str, int],
    commit_names_by_login: Mapping[str, str],
) -> list[GitHubUserDossier]:
    teams_by_login: dict[str, list[str]] = defaultdict(list)
    for team in teams:
        for login in team.member_logins:
            teams_by_login[login].append(team.slug)

    dossiers: list[GitHubUserDossier] = []
    for login in sorted(dict.fromkeys(login.strip().lower() for login in candidate_logins)):
        if is_bot_github_login(login):
            continue
        profile = profiles_by_login.get(login, {})
        raw_id = profile.get("id")
        github_user_id = int(raw_id) if isinstance(raw_id, int) else None
        display_name = _bounded_text(profile.get("name"), 120) or commit_names_by_login.get(login)
        area_counter = areas_by_login.get(login, Counter())
        top_areas = tuple(area for area, _ in area_counter.most_common(MAX_AREAS_PER_ACTOR))
        dossiers.append(
            GitHubUserDossier(
                github_login=login,
                github_user_id=github_user_id,
                display_name=display_name,
                public_email=_bounded_text(profile.get("email"), 160),
                bio=_bounded_text(profile.get("bio"), 160),
                company=_bounded_text(profile.get("company"), 100),
                team_slugs=tuple(sorted(set(teams_by_login.get(login, ())))),
                commit_count=int(commits_by_login.get(login, 0)),
                top_areas=top_areas,
            )
        )
    return dossiers


def build_github_team_dossiers(
    *,
    teams: Sequence[GitHubTeamSnapshot],
    owned_paths_by_team: Mapping[str, Sequence[str]],
    areas_by_login: Mapping[str, Counter[str]],
    member_id_by_login: Mapping[str, UUID],
) -> list[GitHubTeamDossier]:
    dossiers: list[GitHubTeamDossier] = []
    for team in teams:
        combined_areas: Counter[str] = Counter()
        matched_ids: list[UUID] = []
        for login in team.member_logins:
            combined_areas.update(areas_by_login.get(login, Counter()))
            if (member_id := member_id_by_login.get(login)) is not None and member_id not in matched_ids:
                matched_ids.append(member_id)
        dossiers.append(
            GitHubTeamDossier(
                provider_organization_id=team.provider_organization_id,
                provider_role_id=team.provider_role_id,
                slug=team.slug,
                name=team.name,
                description=team.description,
                owned_paths=tuple(owned_paths_by_team.get(team.slug, ())[:MAX_OWNED_PATHS_PER_TEAM]),
                member_logins=team.member_logins,
                top_commit_areas=tuple(area for area, _ in combined_areas.most_common(MAX_AREAS_PER_ACTOR)),
                matched_member_ids=tuple(matched_ids),
            )
        )
    return dossiers
