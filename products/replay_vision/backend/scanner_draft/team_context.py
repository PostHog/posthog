"""What the draft prompt knows about the team: its existing scanners and business context."""

import itertools
from dataclasses import dataclass

import structlog

from posthog.llm.semantic_enrichment import get_team_business_context
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.replay_vision.backend.core.scanners.stored_config import ClassifierConfig, parse_scanner_config
from products.replay_vision.backend.models.replay_scanner import ReplayScanner

from ee.hogai.utils.feature_flags import is_core_memory_disabled

from . import draft_result

logger = structlog.get_logger(__name__)


# CoreMemory.text is model-capped at 10k chars; cap lower to keep the one-shot draft prompt lean.
_MAX_BUSINESS_CONTEXT_CHARS = 5_000

# Bounds on assembled context so a scanner-heavy team can't blow up the prompt.
_MAX_EXISTING_SCANNERS = 15

_SCANNER_GIST_CHARS = 200


@dataclass(frozen=True, kw_only=True)
class _ExistingScanner:
    """One existing scanner, condensed for the drafting prompt."""

    name: str
    scanner_type: str
    gist: str
    tags: tuple[str, ...] = ()


def _existing_scanners(team: Team, user_access_control: UserAccessControl) -> list[_ExistingScanner]:
    """Scanners the caller can read, newest first. Lets a goal reference them by name and keeps
    drafts from duplicating one. Access-filtered so a private scanner's config never leaks."""
    out: list[_ExistingScanner] = []
    try:
        qs = ReplayScanner.objects.filter(team_id=team.id)
        # Moved unchanged from scanner_draft.py, so the grandfathered v1 call looks new to the baseline diff.
        qs = user_access_control.filter_queryset_by_access_level(qs)  # nosemgrep: authorization-through-sdk
        rows = qs.order_by("-created_at").values_list("name", "scanner_type", "description", "scanner_config")
        for name, scanner_type, description, config in rows[:_MAX_EXISTING_SCANNERS]:
            stored = parse_scanner_config(scanner_type, config)
            gist = (description or stored.prompt).strip()[:_SCANNER_GIST_CHARS]
            tags: tuple[str, ...] = ()
            if isinstance(stored, ClassifierConfig):
                # Sibling vocabularies keep a drafted classifier's tags stylistically consistent
                # and let the model avoid re-covering a dimension that's already scanned.
                tags = stored.tags[: draft_result._MAX_DRAFT_TAGS]
            out.append(_ExistingScanner(name=name, scanner_type=scanner_type, gist=gist, tags=tags))
    except Exception:
        logger.warning("replay_vision.scanner_draft.existing_scanners_failed", team_id=team.id, exc_info=True)
    return out


def _free_scanner_name(team_id: int, name: str) -> str:
    """The drafted name, or the first free "<name> (n)" when the team already has a scanner by that name.

    Names are unique per team, so a taken name would fail only at save, after the person reviewed the
    draft. Checked against every configured scanner, not only the ones the caller can read, because the
    constraint covers them all.
    """
    # The stem leaves room for a " (n)" suffix, so a candidate cut to fit the column is still checked.
    stem = name[: draft_result._MAX_NAME_LENGTH - 10]
    taken = set(ReplayScanner.objects.filter(team_id=team_id, name__startswith=stem).values_list("name", flat=True))
    if name not in taken:
        return name
    for n in itertools.count(2):
        suffix = f" ({n})"
        candidate = name[: draft_result._MAX_NAME_LENGTH - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
    raise AssertionError("unreachable")


def _head_and_tail(text: str, cap: int) -> str:
    """Memory facts are appended chronologically, so a head-only slice would drop the newest ones.
    Keep both ends, like CoreMemory.formatted_text does."""
    if len(text) <= cap:
        return text
    half = cap // 2
    return text[:half] + "\n…\n" + text[-half:]


def _business_context(team: Team, user: User) -> str:
    """What the company does and is trying to learn: the project's own product description plus
    Max's core memory (read through the shared facade, honoring the kill switch). Both are sent
    when both exist — the description is the user's one-liner, the memory the accumulated facts.
    Empty string when neither exists."""
    parts: list[str] = []
    try:
        description = (team.project.product_description or "").strip() if team.project else ""
        if description:
            parts.append(description)
        memory_text = "" if is_core_memory_disabled(team, user) else get_team_business_context(team)
        if memory_text:
            parts.append(_head_and_tail(memory_text, _MAX_BUSINESS_CONTEXT_CHARS))
    except Exception:
        logger.warning("replay_vision.scanner_draft.business_context_failed", team_id=team.id, exc_info=True)
    return "\n\n".join(parts)


def _scanner_context_line(s: _ExistingScanner) -> str:
    line = f"- {s.name} ({s.scanner_type})"
    if s.gist:
        line += f": {s.gist}"
    if s.tags:
        line += f" [tags: {', '.join(s.tags)}]"
    return line
