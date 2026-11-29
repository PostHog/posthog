from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from django.db.models import Expression, Prefetch, Q, QuerySet, Subquery, Value
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, Concat, Lower
from django.utils import timezone

from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models.integration import GitHubIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration

from products.signals.backend.contracts import RelevantCommit
from products.signals.backend.report_generation.author_activity import without_inactive_authors
from products.signals.backend.report_generation.repo_activity import (
    ACTIVITY_WINDOW_DAYS,
    REPO_WIDE_AREA,
    ContributorActivity,
    area_fallback_chain,
    areas_for_paths,
    days_since,
    get_area_activity,
    repository_activity_needs_rebuild,
)
from products.signals.backend.report_generation.team_membership import (
    MembershipRoster,
    MemberTeam,
    resolve_membership_roster,
    resolve_role_team,
    resolve_user_mapped_teams,
)
from products.signals.backend.scout_harness.scout_naming import prettify_scout_skill_name

from ..models import GitHubMemberMapping, SignalActorKind, SignalReportArtefact, SignalScoutConfig

logger = logging.getLogger(__name__)

MAX_SUGGESTED_REVIEWERS = 3
MAX_COMMIT_LOOKUPS = 15
MAX_REVIEWER_REASON_LENGTH = 500

RECENCY_FULL_WEIGHT_DAYS = 30
RECENCY_DECAY_FLOOR = 0.3
STALE_BLAME_MULTIPLIER = 0.15
# Caps activity-only fallbacks below blame candidates: they only win when every blame author is stale.
ACTIVITY_ONLY_SCORE_CAP = 0.25
ACTIVITY_BONUS_SATURATION_COMMITS = 10
# Above this many recent contributors, an area is a crowd rather than an ownership signal.
# Sized above a product-sized area and below a repo-sized one; a small team's whole repository
# stays under it, which is intended. Must stay under MAX_CONTRIBUTORS_PER_AREA, which truncates
# the list this counts.
MAX_CONTRIBUTORS_FOR_OWNERSHIP = 30
GitHubLoginFieldLookup = Literal[
    "extra_data__login",
    "config__github_user__login",
    "config__connecting_user_github_login",
]

# Why a resolution ended with no reviewers. `no_repository` / `no_commit_hashes` are set by
# callers that bail before calling into GitHub; the rest are decided here. Two caveats worth
# knowing when reading the event:
#   - `no_github_integration` means "no integration whose access probe said yes", which also
#     covers a probe that failed transiently: `installation_can_access_repository` returns False
#     for a GitHub 5xx or a token/transport failure just as it does for a repo the installation
#     genuinely can't see. Distinguishing them needs probe-failure information that
#     `first_for_team_repository` doesn't return today.
#   - `no_repository` is unreachable from the research pipeline (the summary workflow bails to
#     `repo_selection_required` before running research); it exists for the other callers of
#     `resolve_suggested_reviewers`, which discard diagnostics.
ReviewerResolutionOutcome = Literal[
    "resolved",
    "no_repository",
    "no_commit_hashes",
    "no_github_integration",
    "github_rate_limited",
    "no_commit_authors",
    "only_bot_authors",
    "only_inactive_authors",
    "no_candidates",
]


@frozen
class ReviewerResolutionDiagnostics:
    """Counters explaining a resolution, so an empty suggestion list is attributable to a cause."""

    outcome: ReviewerResolutionOutcome
    commit_hash_count: int = 0
    lookups_attempted: int = 0
    # A lookup "resolves" when GitHub attributes the commit to an account (bot or human);
    # "missing" covers non-200 responses, unattributed commits, and lookups lost to a rate limit.
    lookups_resolved: int = 0
    lookups_missing: int = 0
    lookups_rate_limited: int = 0
    bot_author_count: int = 0
    blame_login_count: int = 0
    # Blame authors dropped because their last commit in the repository is older than
    # AUTHOR_ACTIVITY_WINDOW_DAYS. Counted before the fallbacks that may replace them.
    inactive_author_count: int = 0
    touched_path_count: int = 0
    activity_login_count: int = 0


@frozen
class ReviewerResolution:
    reviewers: list[_ResolvedReviewer]
    diagnostics: ReviewerResolutionDiagnostics


def enrich_reviewer_dicts_with_org_members(
    team_id: int,
    reviewer_dicts: list[dict],
    *,
    login_to_user: Mapping[str, User] | None = None,
    uuid_to_user: Mapping[str, User] | None = None,
    scout_display_names: Mapping[str, str] | None = None,
    manual_adders: Sequence[User | None] | None = None,
    user_authored: bool = False,
) -> list[dict]:
    """Enrich reviewer dicts (from artefact content) with fresh PostHog user info.

    Called at read time so that users who connect their GitHub account after the
    artefact was created show up properly.

    An entry's `user_uuid` is tried first and its `github_login` second: the uuid is the reviewer's
    stable identity, while a login can move to another GitHub account. Entries written before
    reviewers carried a uuid have only the login, so they keep resolving through it.
    """
    if not reviewer_dicts:
        return reviewer_dicts

    skill_names = {r.get("source_skill") for r in reviewer_dicts if isinstance(r.get("source_skill"), str)}
    if scout_display_names is None:
        scout_display_names = (
            dict(
                SignalScoutConfig.objects.for_team(team_id)
                .filter(skill_name__in=skill_names)
                .values_list("skill_name", "display_name")
            )
            if skill_names
            else {}
        )

    resolved_map: Mapping[str, User]
    if login_to_user is not None:
        resolved_map = login_to_user
    else:
        wanted = normalized_github_logins_from_reviewer_payloads(reviewer_dicts)
        resolved_map = resolve_org_github_login_to_users(team_id, wanted) if wanted else {}

    resolved_by_uuid: Mapping[str, User]
    if uuid_to_user is not None:
        resolved_by_uuid = uuid_to_user
    else:
        wanted_uuids = normalized_user_uuids_from_reviewer_payloads(reviewer_dicts)
        resolved_by_uuid = resolve_org_users_by_uuid(team_id, wanted_uuids) if wanted_uuids else {}

    enriched: list[dict] = []
    for index, r in enumerate(reviewer_dicts):
        login = r.get("github_login") or ""
        user_uuid = _normalized_reviewer_user_uuid(r.get("user_uuid"))
        user = resolved_by_uuid.get(user_uuid) if user_uuid else None
        if user_uuid is None and login:
            # strip + lower matches the resolver's key normalization, so a legacy padded login
            # (stored before the schema stripped on write) still resolves.
            user = resolved_map.get(login.strip().lower())
        enriched.append(
            _with_reviewer_presentation(
                r,
                user,
                scout_display_names,
                manual_adders[index] if manual_adders is not None else None,
                user_authored=user_authored,
            )
        )

    return enriched


def bounded_reviewer_reason(reason: object) -> str | None:
    return reason if isinstance(reason, str) and len(reason) <= MAX_REVIEWER_REASON_LENGTH else None


def trusted_manual_reviewer_adders(
    artefact: SignalReportArtefact,
    reviewers: list[dict],
    history: Sequence[SignalReportArtefact] | None = None,
) -> list[User | None]:
    if not any(
        isinstance(reviewer.get("reason"), str) and reviewer["reason"].startswith("Added as a reviewer by ")
        for reviewer in reviewers
    ):
        return [None] * len(reviewers)

    if history is None:
        history = list(
            SignalReportArtefact.objects.filter(
                team_id=artefact.team_id,
                report_id=artefact.report_id,
                type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
                created_at__lte=artefact.created_at,
            )
            .only("id", "content", "created_by_id", "actor_kind", "created_at")
            .order_by("created_at", "id")
        )

    previous = ReviewerPayloadIndex.build([])
    previous_adders: dict[int, int] = {}
    current = previous
    current_adders: dict[int, int] = {}
    for row in sorted(history, key=lambda item: (item.created_at, item.id)):
        if row.created_at > artefact.created_at:
            break
        try:
            entries = json.loads(row.content)
        except (TypeError, ValueError):
            return [None] * len(reviewers)
        if not isinstance(entries, list):
            return [None] * len(reviewers)
        current = ReviewerPayloadIndex.build(entries)
        current_adders = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            user_uuid = _normalized_reviewer_user_uuid(entry.get("user_uuid"))
            github_login = str(entry.get("github_login") or "").strip().lower() or None
            prior = previous.get(user_uuid=user_uuid, github_login=github_login)
            prior_uuid = _normalized_reviewer_user_uuid(prior.get("user_uuid")) if prior else None
            if user_uuid and prior_uuid and user_uuid != prior_uuid:
                prior = None
            if prior is not None:
                adder_id = previous_adders.get(id(prior))
            elif row.actor_kind == SignalActorKind.USER:
                adder_id = row.created_by_id
            else:
                adder_id = None
            if adder_id is not None:
                current_adders[id(entry)] = adder_id
        if row.id == artefact.id:
            break
        previous, previous_adders = current, current_adders
    else:
        return [None] * len(reviewers)

    adder_ids: list[int | None] = []
    for reviewer in reviewers:
        reason = reviewer.get("reason")
        if not isinstance(reason, str) or not reason.startswith("Added as a reviewer by "):
            adder_ids.append(None)
            continue
        entry = current.get(
            user_uuid=_normalized_reviewer_user_uuid(reviewer.get("user_uuid")),
            github_login=str(reviewer.get("github_login") or "").strip().lower() or None,
        )
        adder_ids.append(current_adders.get(id(entry)) if entry is not None else None)
    users = User.objects.in_bulk({adder_id for adder_id in adder_ids if adder_id is not None})
    return [users.get(adder_id) if adder_id is not None else None for adder_id in adder_ids]


def _commit_explanation(commits: list[object]) -> str:
    if len(commits) == 1 and isinstance(commits[0], dict):
        reason = commits[0].get("reason")
        if isinstance(reason, str) and 0 < len(reason.split(maxsplit=12)) <= 12:
            return reason.strip()
    if len(commits) == 1:
        return "Authored a relevant change to the affected code."
    return f"Authored {len(commits)} relevant changes to the affected code."


def _with_reviewer_presentation(
    reviewer: dict,
    user: User | None,
    scout_display_names: Mapping[str, str],
    manual_adder: User | None,
    *,
    user_authored: bool = False,
) -> dict:
    commits = reviewer.get("relevant_commits")
    commit_list: list[object] = commits if isinstance(commits, list) else []
    safe_commits = [
        {**commit, "reason": bounded_reviewer_reason(commit.get("reason")) or ""}
        if isinstance(commit, dict)
        else commit
        for commit in commit_list
    ]
    source_skill = reviewer.get("source_skill")
    reason = reviewer.get("reason")
    safe_reason = bounded_reviewer_reason(reason)
    explanation: str | None

    if reviewer.get("is_default_owner"):
        source_label = "Default owner"
        explanation = safe_reason
    elif safe_commits:
        source_label = "Code history"
        explanation = _commit_explanation(safe_commits)
    elif isinstance(source_skill, str) and source_skill:
        source_label = (
            scout_display_names.get(source_skill, "").strip() or f"{prettify_scout_skill_name(source_skill)} scout"
        )
        explanation = safe_reason
    elif isinstance(safe_reason, str) and safe_reason.startswith("Added as a reviewer by "):
        source_label = "Added by teammate"
        name = manual_adder.get_full_name().strip() or manual_adder.email if manual_adder else None
        explanation = f"Added by {name}" if name else None
    elif user_authored:
        # The member who filed the report named this reviewer, so no agent suggested them.
        source_label = "Added by teammate"
        explanation = safe_reason
    else:
        source_label = "Agent suggestion"
        explanation = safe_reason

    return {
        **reviewer,
        "reason": safe_reason,
        "relevant_commits": safe_commits,
        "source_label": source_label,
        "explanation": explanation,
        "user": {
            "id": user.id,
            "uuid": str(user.uuid),
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
        }
        if user
        else None,
    }


def normalized_github_logins_from_suggested_reviewer_artefacts(
    artefacts: Iterable[SignalReportArtefact],
) -> frozenset[str]:
    out: set[str] = set()
    for art in artefacts:
        if art.type != SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS:
            continue
        try:
            parsed_list = json.loads(art.content)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(parsed_list, list):
            continue
        out.update(normalized_github_logins_from_reviewer_payloads(parsed_list))
    return frozenset(out)


def source_skills_from_suggested_reviewer_artefacts(artefacts: Iterable[SignalReportArtefact]) -> frozenset[str]:
    skills: set[str] = set()
    for art in artefacts:
        if art.type != SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS:
            continue
        try:
            parsed_list = json.loads(art.content)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(parsed_list, list):
            continue
        for row in parsed_list:
            if isinstance(row, dict) and isinstance(row.get("source_skill"), str):
                skills.add(row["source_skill"])
    return frozenset(skills)


def latest_suggested_reviewer_logins(team_id: int, report_id: str) -> list[str]:
    """Normalized GitHub logins from the report's latest `suggested_reviewers` artefact, in assignment order.

    Empty when the report has no such artefact or its content does not parse as a list.
    """
    artefact = (
        SignalReportArtefact.objects.filter(
            team_id=team_id,
            report_id=report_id,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
        )
        .order_by("-created_at")
        .first()
    )
    if artefact is None:
        return []
    try:
        reviewers = json.loads(artefact.content)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(reviewers, list):
        return []
    return [str(r["github_login"]).strip().lower() for r in reviewers if isinstance(r, dict) and r.get("github_login")]


def normalized_github_logins_from_reviewer_payloads(rows: Iterable[object]) -> frozenset[str]:
    logins: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = row.get("github_login")
        if not raw:
            continue
        s = str(raw).strip().lower()
        if s:
            logins.add(s)
    return frozenset(logins)


def _normalized_reviewer_user_uuid(raw: object) -> str | None:
    """A reviewer payload's `user_uuid` in the canonical form readers match on, or None.

    Artefact content is JSON written by several paths (and historically by the generic artefact API),
    so a stored uuid may be padded or upper-cased. Every consumer normalizes through here so a
    stored value and a live user's uuid compare the same way.
    """
    if not raw:
        return None
    try:
        return str(UUID(str(raw).strip()))
    except (ValueError, AttributeError):
        return None


@frozen
class ReviewerIdentitySet:
    """A set of people named the way a reviewer entry names them: by user uuid, by GitHub login, or
    both. Callers hold one to test whether a reviewer entry falls in the set without caring which
    identity the entry happens to carry — a member with no linked GitHub account is only ever
    matched by uuid.
    """

    user_uuids: frozenset[str]
    github_logins: frozenset[str]

    @classmethod
    def empty(cls) -> ReviewerIdentitySet:
        return cls(user_uuids=frozenset(), github_logins=frozenset())

    def covers(self, *, user_uuid: str | None = None, github_login: str | None = None) -> bool:
        if user_uuid:
            return user_uuid in self.user_uuids
        return bool(github_login and github_login.strip().lower() in self.github_logins)

    def __bool__(self) -> bool:
        return bool(self.user_uuids or self.github_logins)


@frozen
class ReviewerPayloadIndex:
    """Reviewer payloads looked up by either identity, for merging a new list onto a stored one.

    A stored entry and the entry replacing it may not share an identity field: the stored one can
    predate `user_uuid` and carry only a login, while the new one names a PostHog user whose GitHub
    account is gone. Matching on the uuid first and the login second lets the two still recognize
    each other, so a reviewer keeps their commit evidence, display name, and reason across an edit.
    """

    by_user_uuid: dict[str, dict]
    by_github_login: dict[str, dict]

    @classmethod
    def build(cls, rows: Iterable[object]) -> ReviewerPayloadIndex:
        by_user_uuid: dict[str, dict] = {}
        by_github_login: dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            user_uuid = _normalized_reviewer_user_uuid(row.get("user_uuid"))
            if user_uuid:
                by_user_uuid.setdefault(user_uuid, row)
            login = str(row.get("github_login") or "").strip().lower()
            if login:
                by_github_login.setdefault(login, row)
        return cls(by_user_uuid=by_user_uuid, by_github_login=by_github_login)

    def get(self, *, user_uuid: str | None = None, github_login: str | None = None) -> dict | None:
        if user_uuid:
            match = self.by_user_uuid.get(user_uuid)
            if match is not None:
                return match
        if github_login:
            return self.by_github_login.get(github_login.strip().lower())
        return None

    def __bool__(self) -> bool:
        return bool(self.by_user_uuid or self.by_github_login)


def normalized_user_uuids_from_reviewer_payloads(rows: Iterable[object]) -> frozenset[str]:
    uuids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        normalized = _normalized_reviewer_user_uuid(row.get("user_uuid"))
        if normalized:
            uuids.add(normalized)
    return frozenset(uuids)


def normalized_user_uuids_from_suggested_reviewer_artefacts(
    artefacts: Iterable[SignalReportArtefact],
) -> frozenset[str]:
    out: set[str] = set()
    for art in artefacts:
        if art.type != SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS:
            continue
        try:
            parsed_list = json.loads(art.content)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(parsed_list, list):
            continue
        out.update(normalized_user_uuids_from_reviewer_payloads(parsed_list))
    return frozenset(out)


def resolve_suggested_reviewers(
    team_id: int,
    repository: str,
    commit_hashes_with_reasons: dict[str, str],
) -> list[_ResolvedReviewer]:
    return resolve_suggested_reviewers_with_diagnostics(team_id, repository, commit_hashes_with_reasons).reviewers


def resolve_suggested_reviewers_with_diagnostics(
    team_id: int,
    repository: str,
    commit_hashes_with_reasons: dict[str, str],
) -> ReviewerResolution:
    """Resolve commit hashes to up to 3 reviewers, preferring recently-active owners.

    A commit author who has not committed to the repository for ``AUTHOR_ACTIVITY_WINDOW_DAYS``
    is dropped before scoring — see ``_without_inactive_authors``.

    Blame candidates (commit authors, weighted by finding position) are recency-shaped
    against cached area activity, and recently-active area contributors enter as capped
    fallbacks — see ``_score_candidates``. With no activity data available at all, scoring
    degrades to blame-only. This path never proposes nobody while activity data exists:
    an unrouted report goes unreviewed, so crowded-area contributors are proposed as the
    final fallback (``allow_crowd_fallback``).
    """
    commit_hash_count = len(commit_hashes_with_reasons)
    if not repository:
        return _empty_resolution("no_repository", commit_hash_count=commit_hash_count)
    if not commit_hashes_with_reasons:
        return _empty_resolution("no_commit_hashes")

    try:
        github = GitHubIntegration.first_for_team_repository(
            team_id, repository, source="signals_reviewers", priority=Priority.CRITICAL
        )
    except GitHubRateLimitError:
        # Suggested reviewers are an optional artefact — omit them rather than failing the report.
        logger.info("GitHub rate limited while probing %s, skipping reviewer resolution", repository)
        return _empty_resolution("github_rate_limited", commit_hash_count=commit_hash_count)
    if github is None:
        logger.info(
            "No GitHub integration for team %d can access %s, cannot resolve reviewers",
            team_id,
            repository,
        )
        return _empty_resolution("no_github_integration", commit_hash_count=commit_hash_count)

    # Cap lookups — we only need 3 reviewers, so diminishing returns past ~15 commits.
    items = list(commit_hashes_with_reasons.items())[:MAX_COMMIT_LOOKUPS]
    total = len(items)

    # Fetch all commit author info in parallel (IO-bound GitHub API calls)
    author_results: dict[int, Any] = {}
    lookups_rate_limited = 0
    with ThreadPoolExecutor(max_workers=min(total, 5)) as pool:
        future_to_idx = {
            pool.submit(github.get_commit_author_info, repository, sha): i for i, (sha, _reason) in enumerate(items)
        }
        for future in as_completed(future_to_idx):
            try:
                author_results[future_to_idx[future]] = future.result()
            except GitHubRateLimitError:
                # Best-effort: score reviewers from whatever lookups landed before the limit.
                lookups_rate_limited += 1
                logger.info("GitHub rate limited during commit author lookups for %s", repository)

    # Weight earlier commits more heavily (position-based weighting)
    login_weights: Counter[str] = Counter()
    login_commits: dict[str, list[RelevantCommit]] = {}
    login_names: dict[str, str | None] = {}
    bot_author_count = 0

    for i, (sha, reason) in enumerate(items):
        author_info = author_results.get(i)
        if author_info is None:
            continue
        if author_info.is_bot:
            bot_author_count += 1
            continue
        # Lowercased to match the activity map's keys (and the persisted artefact shape).
        login = author_info.login.lower()
        weight = total - i
        login_weights[login] += weight
        login_commits.setdefault(login, []).append(
            RelevantCommit(sha=sha, url=author_info.commit_url, reason=bounded_reviewer_reason(reason) or "")
        )
        if login not in login_names:
            login_names[login] = author_info.name

    touched_paths = [path for info in author_results.values() if info is not None for path in info.file_paths]
    activity_by_login = _relevant_area_activity(team_id, repository, touched_paths)

    proven_active = {
        login for login, activity in activity_by_login.items() if activity.days_since_last_commit < ACTIVITY_WINDOW_DAYS
    }
    active_login_weights = without_inactive_authors(github, repository, login_weights, proven_active=proven_active)
    inactive_author_count = len(login_weights) - len(active_login_weights)

    reviewers = _rank_scored_candidates(
        active_login_weights, activity_by_login, login_commits, login_names, allow_crowd_fallback=True
    )
    lookups_resolved = sum(1 for info in author_results.values() if info is not None)
    outcome: ReviewerResolutionOutcome
    if reviewers:
        outcome = "resolved"
    elif lookups_rate_limited:
        # Any throttled lookup could have been the one holding the missing human author, so a
        # mixed batch is attributed to the rate limit rather than to whatever the lookups that
        # did land happened to return.
        outcome = "github_rate_limited"
    elif lookups_resolved == 0:
        outcome = "no_commit_authors"
    elif not login_weights:
        outcome = "only_bot_authors"
    elif not active_login_weights:
        outcome = "only_inactive_authors"
    else:
        outcome = "no_candidates"
    return ReviewerResolution(
        reviewers=reviewers,
        diagnostics=ReviewerResolutionDiagnostics(
            outcome=outcome,
            commit_hash_count=commit_hash_count,
            lookups_attempted=total,
            lookups_resolved=lookups_resolved,
            lookups_missing=total - lookups_resolved,
            lookups_rate_limited=lookups_rate_limited,
            bot_author_count=bot_author_count,
            blame_login_count=len(login_weights),
            inactive_author_count=inactive_author_count,
            touched_path_count=len(touched_paths),
            activity_login_count=len(activity_by_login),
        ),
    )


def _empty_resolution(outcome: ReviewerResolutionOutcome, *, commit_hash_count: int = 0) -> ReviewerResolution:
    return ReviewerResolution(
        reviewers=[],
        diagnostics=ReviewerResolutionDiagnostics(outcome=outcome, commit_hash_count=commit_hash_count),
    )


def rank_assignee_candidates(
    team_id: int,
    repository: str,
    candidate_logins: list[str],
    touched_paths: list[str],
) -> list[_ResolvedReviewer]:
    """Rank agent-proposed assignees through the area-activity system.

    The ordered candidate list is position-weighted like blame commits, blended with
    cached recent activity for the touched paths, and topped up with active-in-area
    fallbacks — the same scoring the deterministic reviewer path uses. Returns an empty
    list when nothing is known (no candidates and no activity data), so callers keep
    their own ordering as the fallback.
    """
    deduped = list(dict.fromkeys(login.strip().lower() for login in candidate_logins if login.strip()))
    login_weights: Counter[str] = Counter()
    total = len(deduped)
    for i, login in enumerate(deduped):
        login_weights[login] = total - i

    activity_by_login = _relevant_area_activity(team_id, repository, touched_paths)
    if not activity_by_login and not login_weights:
        return []
    return _rank_scored_candidates(login_weights, activity_by_login, login_commits={}, login_names={})


def _rank_scored_candidates(
    login_weights: Counter[str],
    activity_by_login: dict[str, _AreaContributor],
    login_commits: dict[str, list[RelevantCommit]],
    login_names: dict[str, str | None],
    *,
    allow_crowd_fallback: bool = False,
) -> list[_ResolvedReviewer]:
    scores = _score_candidates(login_weights, activity_by_login, allow_crowd_fallback=allow_crowd_fallback)

    def rank_key(item: tuple[str, float]) -> tuple[float, int, str]:
        login, score = item
        activity = activity_by_login.get(login)
        return (-score, -(activity.commit_count if activity else 0), login)

    ranked = sorted(scores.items(), key=rank_key)[:MAX_SUGGESTED_REVIEWERS]
    reviewers: list[_ResolvedReviewer] = []
    for login, score in ranked:
        commits = list(login_commits.get(login, []))
        activity = activity_by_login.get(login)
        if not commits and activity is not None:
            commits = [
                RelevantCommit(
                    sha=activity.last_commit_sha,
                    url=activity.last_commit_url,
                    reason=bounded_reviewer_reason(
                        f"Recently active in {_area_label(activity.area)} "
                        f"({activity.commit_count} commit(s) in the last {ACTIVITY_WINDOW_DAYS} days)."
                    )
                    or "Recently active in the affected code.",
                )
            ]
        name = login_names.get(login)
        if name is None and activity is not None:
            name = activity.name
        reviewers.append(_ResolvedReviewer(login=login, name=name, commits=commits, weight=score))
    return reviewers


def _area_label(area: str) -> str:
    if area == REPO_WIDE_AREA:
        return "this repository"
    if area == "":
        return "the repository root"
    return f"`{area}`"


@dataclass(frozen=True)
class _AreaContributor:
    """A login's activity aggregated across the report's relevant areas."""

    name: str | None
    commit_count: int
    days_since_last_commit: float
    last_commit_sha: str
    last_commit_url: str
    area: str  # the area of the evidence (freshest) commit, for evidence wording
    # True if *any* area this contributor was drawn from is focused enough to count as owned.
    # Not tied to the evidence area: a crowded area still supplies recency, it proposes
    # contributors only as the crowd fallback of last resort (see _score_candidates), and it
    # must not cancel a claim earned in a focused one.
    is_likely_owner_of_area: bool


def _relevant_area_activity(
    team_id: int,
    repository: str,
    touched_paths: list[str],
) -> dict[str, _AreaContributor]:
    """Aggregate cached area activity across the areas the finding commits touched.

    Cache-only; a missing or stale map schedules an async rebuild and this report falls
    back to whatever is cached (possibly nothing). An area with no active contributors
    falls back up its chain (parent directory, then repo-wide) — someone active nearby
    beats nobody. Levels above ``MAX_CONTRIBUTORS_FOR_OWNERSHIP`` contributors still supply
    recency, but imply no ownership. Returns an empty dict when nothing is known — callers
    must treat that as "no signal", not "nobody is active".
    """
    areas = areas_for_paths(touched_paths)
    if not areas:
        return {}
    chains = [area_fallback_chain(area) for area in areas]
    lookup_areas = list(dict.fromkeys(area for chain in chains for area in chain))
    activity_by_area = get_area_activity(team_id, repository, lookup_areas)
    if repository_activity_needs_rebuild(team_id, repository):
        _schedule_activity_rebuild(team_id, repository)

    now = timezone.now()
    merged: dict[str, _AreaContributor] = {}
    used_levels: set[str] = set()
    for chain in chains:
        level = next((area for area in chain if activity_by_area.get(area)), None)
        if level is None or level in used_levels:
            continue
        used_levels.add(level)
        is_likely_owner_of_area = len(activity_by_area[level]) <= MAX_CONTRIBUTORS_FOR_OWNERSHIP
        for contributor in activity_by_area[level]:
            existing = merged.get(contributor.login)
            merged[contributor.login] = _merge_contributor(existing, contributor, level, now, is_likely_owner_of_area)
    return merged


def _schedule_activity_rebuild(team_id: int, repository: str) -> None:
    # Local import: tasks.py imports repo_activity at load time.
    from products.signals.backend.tasks import rebuild_signal_repository_activity

    try:
        rebuild_signal_repository_activity.delay(team_id=team_id, repository=repository)
    except Exception:
        logger.warning("Failed to schedule activity rebuild for %s", repository, exc_info=True)


def _merge_contributor(
    existing: _AreaContributor | None,
    incoming: ContributorActivity,
    area: str,
    now: datetime,
    is_likely_owner_of_area: bool,
) -> _AreaContributor:
    days_since_commit = days_since(incoming.last_commit_at, now)
    if existing is None:
        return _AreaContributor(
            name=incoming.name,
            commit_count=incoming.commit_count,
            days_since_last_commit=days_since_commit,
            last_commit_sha=incoming.last_commit_sha,
            last_commit_url=incoming.last_commit_url,
            area=area,
            is_likely_owner_of_area=is_likely_owner_of_area,
        )
    # Evidence follows the freshest commit, so sha/url/area always agree with
    # days_since_last_commit. Ownership does not: it accumulates, so a fresher commit in a
    # crowded level can't erase a claim earned in a focused one.
    keep_incoming_evidence = days_since_commit < existing.days_since_last_commit
    return _AreaContributor(
        name=existing.name or incoming.name,
        commit_count=existing.commit_count + incoming.commit_count,
        days_since_last_commit=min(existing.days_since_last_commit, days_since_commit),
        last_commit_sha=incoming.last_commit_sha if keep_incoming_evidence else existing.last_commit_sha,
        last_commit_url=incoming.last_commit_url if keep_incoming_evidence else existing.last_commit_url,
        area=area if keep_incoming_evidence else existing.area,
        is_likely_owner_of_area=existing.is_likely_owner_of_area or is_likely_owner_of_area,
    )


def _recency_multiplier(days_since_last_commit: float | None) -> float:
    """How much of a blame weight survives, given the author's latest area commit."""
    if days_since_last_commit is None:
        return STALE_BLAME_MULTIPLIER
    if days_since_last_commit <= RECENCY_FULL_WEIGHT_DAYS:
        return 1.0
    if days_since_last_commit >= ACTIVITY_WINDOW_DAYS:
        return STALE_BLAME_MULTIPLIER
    span = ACTIVITY_WINDOW_DAYS - RECENCY_FULL_WEIGHT_DAYS
    progress = (days_since_last_commit - RECENCY_FULL_WEIGHT_DAYS) / span
    return 1.0 - progress * (1.0 - RECENCY_DECAY_FLOOR)


def _has_live_reviewer(
    login_weights: Counter[str],
    activity_by_login: dict[str, _AreaContributor],
) -> bool:
    """Whether a candidate with a blame or agent-proposed weight is still committing in the report's areas.

    Recency decides, not membership in the cached map: it is served while a rebuild is
    scheduled, so an entry can have aged past the window.
    """
    for login in login_weights:
        activity = activity_by_login.get(login)
        if activity is not None and activity.days_since_last_commit < ACTIVITY_WINDOW_DAYS:
            return True
    return False


def _score_candidates(
    login_weights: Counter[str],
    activity_by_login: dict[str, _AreaContributor],
    *,
    allow_crowd_fallback: bool = False,
) -> dict[str, float]:
    """Blend blame weights with area recency; add capped activity-only fallbacks.

    Blame and agent-proposed weights decay toward the stale floor as their author's last
    commit in the area recedes. Area contributors are proposed in their own right only as a
    last resort: no live reviewer, and an area focused enough to imply ownership. Their base
    starts above the stale floor, so they outrank authors who have left the area. With no
    activity data at all, blame weights pass through unchanged (legacy behavior).

    ``allow_crowd_fallback`` decides what happens when even that yields nobody (no blame
    candidate at all, and every relevant area too crowded to imply ownership): the pipeline
    reviewer path proposes the crowded areas' most active contributors, because an empty
    suggestion list leaves the report unrouted; the agent re-ranking path keeps returning
    nothing, so the agent's own judgment (including a deliberate "no clear candidate") wins.
    """
    if not activity_by_login:
        return {login: float(weight) for login, weight in login_weights.items()}

    scores: dict[str, float] = {}
    for login, weight in login_weights.items():
        activity = activity_by_login.get(login)
        multiplier = _recency_multiplier(activity.days_since_last_commit if activity else None)
        scores[login] = float(weight) * multiplier

    if _has_live_reviewer(login_weights, activity_by_login):
        return scores

    # If not, nobody the report points at is around to review, so fall back to area contributors.
    def activity_only_score(activity: _AreaContributor) -> float:
        max_blame_weight = float(max(login_weights.values(), default=0)) or 1.0
        saturation = min(activity.commit_count, ACTIVITY_BONUS_SATURATION_COMMITS) / ACTIVITY_BONUS_SATURATION_COMMITS
        base = STALE_BLAME_MULTIPLIER + (ACTIVITY_ONLY_SCORE_CAP - STALE_BLAME_MULTIPLIER) * saturation
        return max_blame_weight * base * _recency_multiplier(activity.days_since_last_commit)

    for login, activity in activity_by_login.items():
        if login in scores or not activity.is_likely_owner_of_area:
            continue
        scores[login] = activity_only_score(activity)

    if scores or not allow_crowd_fallback:
        return scores

    for login, activity in activity_by_login.items():
        scores[login] = activity_only_score(activity)
    return scores


@dataclass
class _ResolvedReviewer:
    """Intermediate result from commit resolution."""

    login: str
    name: str | None
    commits: list[RelevantCommit]
    weight: float


def resolve_org_users_by_uuid(team_id: int, user_uuids: Iterable[str]) -> dict[str, User]:
    """Map user UUID -> org member ``User`` for the team's organization, GitHub-linked or not.

    The uuid counterpart of ``resolve_org_github_login_to_users``: reviewer entries route to a
    PostHog user, so this is what resolves one without asking whether they connected GitHub.
    """
    wanted = {u for u in (_normalized_reviewer_user_uuid(raw) for raw in user_uuids) if u}
    if not wanted:
        return {}

    try:
        org_id = str(Team.objects.values_list("organization_id", flat=True).get(id=team_id))
    except Team.DoesNotExist:
        return {}

    member_ids = OrganizationMembership.objects.filter(organization_id=org_id, user__uuid__in=wanted).values_list(
        "user_id", flat=True
    )
    users = User.objects.filter(id__in=member_ids, is_active=True).order_by("id")
    return {str(user.uuid): user for user in users}


def search_org_member_users_by_uuid(team_id: int, *, query: str = "", limit: int) -> dict[str, User] | None:
    """Search active org members for the inbox reviewer picker, keyed by user UUID."""
    try:
        org_id = str(Team.objects.values_list("organization_id", flat=True).get(id=team_id))
    except Team.DoesNotExist:
        return None

    member_ids = OrganizationMembership.objects.filter(organization_id=org_id).values_list("user_id", flat=True)
    users = User.objects.filter(id__in=member_ids, is_active=True)
    if query:
        users = users.annotate(
            _full_name=Concat(
                Coalesce("first_name", Value("")),
                Value(" "),
                Coalesce("last_name", Value("")),
            )
        ).filter(
            Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
            | Q(_full_name__icontains=query)
        )
    users = users.order_by(
        Lower(Coalesce("first_name", Value(""))),
        Lower(Coalesce("last_name", Value(""))),
        Lower(Coalesce("email", Value(""))),
        "uuid",
    )[:limit]
    return {str(user.uuid): user for user in users}


def get_org_member_github_logins_by_user_uuid(team_id: int, user_uuids: list[str]) -> dict[str, str]:
    """Build a mapping of PostHog user UUID string -> GitHub login for org members on the team."""
    if not user_uuids:
        return {}

    try:
        org_id = str(Team.objects.values_list("organization_id", flat=True).get(id=team_id))
    except Team.DoesNotExist:
        return {}

    org_member_user_ids = list(
        OrganizationMembership.objects.filter(
            organization_id=org_id,
            user__uuid__in=user_uuids,
        ).values_list("user_id", flat=True)
    )
    if not org_member_user_ids:
        return {}

    users = User.objects.filter(id__in=org_member_user_ids).prefetch_related(*_github_identity_prefetches())
    mapped_by_user: dict[int, str] = {
        user_id: login.lower()
        for user_id, login in GitHubMemberMapping.objects.filter(
            organization_id=org_id,
            organization_member__user_id__in=org_member_user_ids,
            status__in=[GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED],
        ).values_list("organization_member__user_id", "github_login")
        if user_id is not None
    }

    user_uuid_to_login: dict[str, str] = {}
    for user in _with_team_github_integrations(users):
        login = user.get_github_login() or mapped_by_user.get(user.id)
        if login:
            user_uuid_to_login[str(user.uuid)] = login.lower()

    return user_uuid_to_login


MAX_PROJECT_MEMBERS = 200
_GITHUB_IDENTITY_PAGE_SIZE = 500


@frozen
class ProjectMemberIdentity:
    """One project member's routing identity — enough for a scout to pick a `suggested_reviewers` entry."""

    user_uuid: str
    email: str
    first_name: str
    last_name: str
    github_login: str | None
    teams: tuple[MemberTeam, ...] = ()


@frozen
class ProjectMemberRoster:
    """The members a roster call resolved, plus what the membership snapshot could say about them."""

    members: tuple[ProjectMemberIdentity, ...]
    # False when nothing is synced, so every member's `teams` is empty and a filter cannot resolve.
    membership_synced: bool
    # True when the roster read failed, which is a retry rather than a sync to turn on.
    membership_read_failed: bool
    # False when the snapshot holds no rows under the asked-for slug. Distinct from an empty
    # ``members``, which means the team is synced but nobody on it can review here.
    team_is_covered: bool


def _merge_member_teams(primary: tuple[MemberTeam, ...], secondary: tuple[MemberTeam, ...]) -> tuple[MemberTeam, ...]:
    if not secondary:
        return primary
    if not primary:
        return secondary
    by_slug: dict[str, MemberTeam] = {team.slug: team for team in primary}
    for team in secondary:
        by_slug.setdefault(team.slug, team)
    return tuple(sorted(by_slug.values(), key=lambda item: item.slug))


def list_project_members(
    team: Team,
    *,
    search: str | None = None,
    team_slug: str | None = None,
    team_query: str | None = None,
    limit: int = MAX_PROJECT_MEMBERS,
) -> ProjectMemberRoster:
    """Members with access to ``team`` — their UUID/email/name, resolved GitHub login, and teams.

    Backs the `scout-members-list` tool: the cold-start reviewer-routing path for a scout
    that can't read an owner off a fetched entity's ``created_by`` and has no cached
    ``reviewer:<area>`` memory or inbox precedent. Scoped via ``Team.all_users_with_access()`` so
    private-project access control is honored — a scout on a private project sees only the people who
    can actually act on it, not the whole org roster — and inactive users are excluded.
    ``get_github_login`` reads the same prefetched relations the reviewer resolver uses, so a member
    with no linked GitHub identity gets a null login rather than dropping out. ``search``
    (case-insensitive, over email + name) narrows the roster; the result is capped at ``limit`` so a
    large org can't push its whole directory into the scout's context in one call.

    ``team_slug`` narrows to the people on one team and puts its maintainers first, so a caller that
    takes the first few entries takes the people most likely to own the work. Resolves through a
    mapped or matching PostHog role first, falling back to the synced GitHub team roster. Search and
    the filter compose, and the cap applies after both.
    """
    roster = resolve_membership_roster(team)
    role_team = resolve_role_team(team, team_query or team_slug, slug=team_slug) if team_slug is not None else None
    users = team.all_users_with_access()
    if search:
        # Match the search against email, each name part, AND the concatenated full name, so a
        # display-name query like "Jane Doe" still finds a member stored as first_name="Jane",
        # last_name="Doe" — not just one whose email happens to contain the whole phrase.
        users = users.annotate(_full_name=Concat("first_name", Value(" "), "last_name")).filter(
            Q(email__icontains=search)
            | Q(first_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(_full_name__icontains=search)
        )
    users = users.prefetch_related(*_github_identity_prefetches()).order_by("id")
    if team_slug is None:
        users = users[:limit]
    elif role_team is not None:
        users = users.filter(id__in=role_team.user_ids)
    else:
        # Narrowed in SQL, so a team filter never pulls a whole org's roster into memory to keep a
        # handful of rows. The cap waits for the maintainer ordering, which needs the whole team.
        users = _users_holding_logins(users, team, _logins_on_team(roster, team_slug))

    loaded_users = _with_team_github_integrations(users)
    loaded_user_ids = [user.id for user in loaded_users]
    mapped_logins_by_user: dict[int, str] = (
        {
            user_id: login.lower()
            for user_id, login in GitHubMemberMapping.objects.filter(
                organization_id=team.organization_id,
                organization_member__user_id__in=loaded_user_ids,
                status__in=[GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED],
            ).values_list("organization_member__user_id", "github_login")
            if user_id is not None
        }
        if loaded_user_ids
        else {}
    )
    mapped_teams_by_user = resolve_user_mapped_teams(team, loaded_user_ids) if team_slug is None else {}
    role_member_team = (
        (
            MemberTeam(
                provider=role_team.provider,
                slug=role_team.slug,
                name=role_team.role_name,
                is_maintainer=False,
            ),
        )
        if role_team is not None
        else ()
    )

    members: list[ProjectMemberIdentity] = []
    for user in loaded_users:
        raw = user.get_github_login() or mapped_logins_by_user.get(user.id)
        login = raw.lower() if raw else None
        extra_teams = role_member_team if team_slug is not None else mapped_teams_by_user.get(user.id, ())
        members.append(
            ProjectMemberIdentity(
                user_uuid=str(user.uuid),
                email=user.email,
                first_name=user.first_name,
                last_name=user.last_name,
                github_login=login,
                teams=_merge_member_teams(roster.teams_for(login), extra_teams),
            )
        )
    if team_slug is not None:
        if role_team is None:
            members = [member for member in members if _team_membership(member, team_slug) is not None]
        # Stable, so members keep their id order inside each group and only the maintainer split moves.
        members.sort(key=lambda member: not _is_maintainer_of(member, team_slug))
    if role_team is not None:
        return ProjectMemberRoster(
            members=tuple(members[:limit]),
            membership_synced=True,
            membership_read_failed=False,
            team_is_covered=True,
        )
    return ProjectMemberRoster(
        members=tuple(members[:limit]),
        membership_synced=roster.synced,
        membership_read_failed=roster.read_failed,
        team_is_covered=team_slug is None or team_slug in roster.covered_slugs,
    )


def _logins_on_team(roster: MembershipRoster, team_slug: str) -> frozenset[str]:
    return frozenset(
        login for login, teams in roster.teams_by_login.items() if any(team.slug == team_slug for team in teams)
    )


def _users_holding_logins(users: QuerySet, team: Team, logins: frozenset[str]) -> QuerySet:
    """``users`` narrowed to those whose stored GitHub identity could be one of ``logins``.

    A superset match on the same three identity sources ``User.get_github_login()`` reads, so the
    caller still confirms each resolved login before it keeps the member.
    """
    if not logins:
        return users.none()
    return users.filter(id__in=_candidate_user_ids_for_org_and_logins(str(team.organization_id), logins))


def _team_membership(member: ProjectMemberIdentity, team_slug: str) -> MemberTeam | None:
    return next((team for team in member.teams if team.slug == team_slug), None)


def _is_maintainer_of(member: ProjectMemberIdentity, team_slug: str) -> bool:
    membership = _team_membership(member, team_slug)
    return membership is not None and membership.is_maintainer


def resolve_org_github_login_to_users(team_id: int, github_logins: Iterable[str]) -> dict[str, User]:
    """Map normalized GitHub login -> org member ``User`` (same identity rules as ``User.get_github_login()``).

    Restricts DB work to users that plausibly match the requested logins.
    """
    logins_normalized = frozenset(s.strip().lower() for s in github_logins if s and str(s).strip())
    if not logins_normalized:
        return {}

    try:
        org_id = str(Team.objects.values_list("organization_id", flat=True).get(id=team_id))
    except Team.DoesNotExist:
        return {}

    candidate_ids = _candidate_user_ids_for_org_and_logins(org_id, logins_normalized)
    if not candidate_ids:
        return {}

    users = User.objects.filter(id__in=candidate_ids).prefetch_related(*_github_identity_prefetches()).order_by("id")
    users_by_id: dict[int, User] = {}
    login_to_user: dict[str, User] = {}
    for user in _with_team_github_integrations(users):
        users_by_id[user.id] = user
        gl = user.get_github_login()
        if not gl:
            continue
        k = gl.lower()
        if k in logins_normalized:
            login_to_user[k] = user

    remaining = logins_normalized - set(login_to_user)
    if remaining:
        mapped_rows = (
            GitHubMemberMapping.objects.annotate(_login_lc=Lower("github_login"))
            .filter(
                organization_id=org_id,
                _login_lc__in=sorted(remaining),
                organization_member__isnull=False,
                status__in=[GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED],
            )
            .values_list("_login_lc", "organization_member__user_id")
        )
        for login_lc, user_id in mapped_rows:
            if login_lc not in login_to_user and (mapped_user := users_by_id.get(user_id)) is not None:
                login_to_user[login_lc] = mapped_user
    return login_to_user


def _candidate_user_ids_for_org_and_logins(org_id: str, logins_lower: frozenset[str]) -> set[int]:
    """Subset of org members whose stored GitHub identity might match one of ``logins_lower`` (case-insensitive)."""
    if not logins_lower:
        return set()
    mid_sq = Subquery(OrganizationMembership.objects.filter(organization_id=org_id).values("user_id"))
    candidates: set[int] = set()
    candidates.update(
        GitHubMemberMapping.objects.annotate(_login_lc=Lower("github_login"))
        .filter(
            organization_id=org_id,
            _login_lc__in=sorted(logins_lower),
            organization_member__isnull=False,
            status__in=[GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED],
        )
        .values_list("organization_member__user_id", flat=True)
    )
    candidates.update(
        _filter_github_login_field_lc(
            UserSocialAuth.objects.filter(provider="github", user_id__in=mid_sq),
            "extra_data__login",
            logins_lower,
        ).values_list("user_id", flat=True)
    )
    candidates.update(
        _filter_github_login_field_lc(
            UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB, user_id__in=mid_sq),
            "config__github_user__login",
            logins_lower,
        ).values_list("user_id", flat=True)
    )
    member_ids = list(OrganizationMembership.objects.filter(organization_id=org_id).values_list("user_id", flat=True))
    # One paged read of the members' rows, matched here: the SDK compares one login per filter without case.
    for row in _iter_team_github_identity_rows(member_ids):
        login = row.config.get("connecting_user_github_login")
        if isinstance(login, str) and login.lower() in logins_lower:
            candidates.add(row.created_by_id)
    return candidates


def _filter_github_login_field_lc(
    qs: QuerySet,
    login_field_lookup: GitHubLoginFieldLookup,
    logins_lower: frozenset[str],
) -> QuerySet:
    """Case-insensitive match: ``Lower(login_field_lookup) ∈ logins_lower`` (expects lowercased logins).

    Uses ``->>`` for the final JSON key so the operand of ``LOWER`` is text — Postgres has
    no ``lower(jsonb)`` overload, and Django's plain ``__`` JSON path lookups render to
    ``->`` (jsonb).
    """
    column, *intermediate_keys, final_key = login_field_lookup.split("__")
    expr: str | Expression = column
    for key in intermediate_keys:
        expr = KeyTransform(key, expr)
    return qs.annotate(_github_login_lc_lookup=Lower(KeyTextTransform(final_key, expr))).filter(
        _github_login_lc_lookup__in=sorted(logins_lower)
    )


def _iter_team_github_identity_rows(created_by_ids: Iterable[int]) -> Iterator[Any]:
    """Team GitHub rows created by ``created_by_ids`` that hold a connecting user's login, in pages."""
    user_ids = tuple(created_by_ids)
    if not user_ids:
        return
    after_id: int | None = None
    while True:
        page = IntegrationManager.github.any.list_across_teams(
            CrossTeamFilter(
                created_by_ids=user_ids,
                has_config_key="connecting_user_github_login",
                limit=_GITHUB_IDENTITY_PAGE_SIZE,
                after_id=after_id,
            )
        )
        for row in page:
            if row.created_by_id is not None and row.config.get("connecting_user_github_login") is not None:
                yield row
        if len(page) < _GITHUB_IDENTITY_PAGE_SIZE:
            return
        after_id = page[-1].id


def _with_team_github_integrations(users: Iterable[User]) -> list[User]:
    """Load ``users`` and give each the team GitHub rows that ``User.get_github_login()`` reads."""
    loaded = list(users)
    if not loaded:
        return loaded
    rows_by_user: dict[int, list[Any]] = {user.id: [] for user in loaded}
    for row in _iter_team_github_identity_rows(rows_by_user):
        rows_by_user[row.created_by_id].append(row)
    for user in loaded:
        user._prefetched_github_integrations = rows_by_user[user.id]  # type: ignore[attr-defined]
    return loaded


def _github_identity_prefetches() -> tuple[Prefetch, ...]:
    """Prefetch relations read by `User.get_github_login()`."""
    return (
        Prefetch(
            "integrations",
            UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB),
            to_attr="_prefetched_github_user_integrations",
        ),
        Prefetch("social_auth", UserSocialAuth.objects.filter(provider="github")),
    )
