"""What a scan adds to the scanner before it runs: learned rules, known freeform tags and experiment context."""

import re
import dataclasses
from collections import Counter
from collections.abc import Iterable
from datetime import timedelta
from typing import Any
from uuid import UUID

from django.utils import timezone

import structlog
from asgiref.sync import sync_to_async

from posthog.models import Team

from products.replay_vision.backend.core.scanners.base import BaseScanner
from products.replay_vision.backend.core.scanners.classifier import ClassifierScanner
from products.replay_vision.backend.learned_rules import ScanRules, load_scan_rules
from products.replay_vision.backend.models.replay_observation import ObservationStatus, ReplayObservation
from products.replay_vision.backend.tags import slugify_tag
from products.replay_vision.backend.temporal.types import CallScannerProviderInputs, ScannerSnapshot

logger = structlog.get_logger(__name__)


# Bounds for the known-freeform-tags prompt context: a recent window so tags that stopped being emitted
# (renamed, promoted into the vocabulary, off-topic) age out, a row cap to bound the read, and a tag cap
# to bound prompt size.
_KNOWN_FREEFORM_TAGS_DAYS = 30

_KNOWN_FREEFORM_TAGS_MAX_ROWS = 300

_KNOWN_FREEFORM_TAGS_MAX = 30

# Stored tags are model output derived from untrusted recording content, and this path echoes them into
# future scan instructions. Real tag identifiers are a few short words (the suggestion flow asks for <= 4);
# anything longer is more likely a smuggled instruction than a label, so cap both characters and words.
_KNOWN_FREEFORM_TAG_MAX_LENGTH = 60

_KNOWN_FREEFORM_TAG_MAX_WORDS = 5


def _is_taglike(slug: str) -> bool:
    return (
        0 < len(slug) <= _KNOWN_FREEFORM_TAG_MAX_LENGTH
        and len(re.split(r"[_-]", slug)) <= _KNOWN_FREEFORM_TAG_MAX_WORDS
    )


async def _apply_experiment_scan_context(
    scanner: BaseScanner, inputs: CallScannerProviderInputs, experiment_id: int | None
) -> BaseScanner:
    """Give a scanner that watches an experiment the description the workflow resolved.

    Scan-time context, never persisted. On the experiment it watches rather than the type it is: a
    scope puts any answer format on an experiment, and gating on the type would leave a scoped
    scanner judging a change it was never told about.

    The session's variant is never injected: the prompt stays blind to it, and the workflow stores
    it beside the model output. When the inputs carry no attribution, the source observation's
    persisted attribution stands in. Best effort there: a lookup failure must not fail the scan,
    and a row without attribution simply has nothing persisted to inject."""
    if experiment_id is None:
        return scanner
    context = inputs.experiment_context
    if context is None and inputs.experiment_variant is None:
        try:
            context = await sync_to_async(_load_persisted_experiment_context)(
                inputs.observation_id, inputs.team_id, experiment_id
            )
        except Exception:
            logger.warning("replay_vision.call_scanner_provider.experiment_context_fallback_failed", exc_info=True)
            return scanner
    if context is None:
        return scanner
    return scanner.model_copy(update={"experiment_context": context})


def _load_persisted_experiment_context(observation_id: UUID, team_id: int, experiment_id: int) -> dict[str, Any] | None:
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import experiment_prompt_context  # noqa: PLC0415

    result = (
        ReplayObservation.objects.filter(pk=observation_id, team_id=team_id)
        .values_list("scanner_result", flat=True)
        .first()
    )
    variant = result.get("experiment_variant") if isinstance(result, dict) else None
    if not isinstance(variant, str):
        return None
    context = experiment_prompt_context(Team.objects.get(pk=team_id), experiment_id=experiment_id)
    return dataclasses.asdict(context) if context is not None else None


def apply_known_freeform_tags(scanner: BaseScanner, tags: list[str]) -> BaseScanner:
    """No-op unless `scanner` is a freeform-emitting classifier and there are tags to inject."""
    if not tags or not isinstance(scanner, ClassifierScanner) or not scanner.allow_freeform_tags:
        return scanner
    return scanner.model_copy(update={"known_freeform_tags": tags})


def apply_learned_rules(scanner: BaseScanner, rules: ScanRules) -> BaseScanner:
    if not rules.project and not rules.scanner:
        return scanner
    return scanner.model_copy(update={"project_rules": rules.project, "scanner_rules": rules.scanner})


async def _inject_learned_rules(scanner: BaseScanner, snapshot: ScannerSnapshot, team_id: int) -> BaseScanner:
    """Give the scan the learned rules frozen into its snapshot. Best effort: a lookup failure must not fail the scan."""
    if not snapshot.learned_ruleset_ids:
        return scanner
    try:
        rules = await sync_to_async(load_scan_rules)(team_id, snapshot.learned_ruleset_ids)
    except Exception:
        logger.warning("replay_vision.call_scanner_provider.learned_rules_failed", exc_info=True)
        return scanner
    return apply_learned_rules(scanner, rules)


async def _inject_known_freeform_tags(scanner: BaseScanner, inputs: CallScannerProviderInputs) -> BaseScanner:
    """Give a freeform-emitting classifier the freeform tags it recently coined, so it reuses established
    names instead of inventing synonyms per scan. Best effort: a lookup failure must not fail the scan."""
    if not isinstance(scanner, ClassifierScanner) or not scanner.allow_freeform_tags:
        return scanner
    try:
        known = await sync_to_async(_load_known_freeform_tags)(inputs.observation_id, inputs.team_id)
    except Exception:
        logger.warning("replay_vision.call_scanner_provider.known_freeform_tags_failed", exc_info=True)
        return scanner
    return apply_known_freeform_tags(scanner, known)


def rank_freeform_tags(tag_lists: Iterable[Any]) -> list[str]:
    """Slug-normalized freeform tags ranked most frequent first, capped to bound prompt size."""
    counts: Counter[str] = Counter()
    for tags in tag_lists:
        if not isinstance(tags, list):
            continue
        # Stored values are already slugified at emission; re-slugify so nothing unnormalized reaches the prompt.
        counts.update(slug for tag in tags if isinstance(tag, str) and _is_taglike(slug := slugify_tag(tag)))
    # Alphabetical tie-break so equal-count tags keep a stable order across scans.
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [tag for tag, _ in ranked[:_KNOWN_FREEFORM_TAGS_MAX]]


def _load_known_freeform_tags(observation_id: UUID, team_id: int) -> list[str]:
    """Freeform tags this observation's scanner emitted on recent recordings, most frequent first."""
    scanner_id = (
        ReplayObservation.objects.filter(pk=observation_id, team_id=team_id)
        .values_list("scanner_id", flat=True)
        .first()
    )
    if scanner_id is None:
        return []
    recent = (
        ReplayObservation.objects.filter(
            team_id=team_id,
            scanner_id=scanner_id,
            status=ObservationStatus.SUCCEEDED,
            created_at__gte=timezone.now() - timedelta(days=_KNOWN_FREEFORM_TAGS_DAYS),
        )
        .order_by("-created_at")
        .values_list("scanner_result__model_output__tags_freeform", flat=True)[:_KNOWN_FREEFORM_TAGS_MAX_ROWS]
    )
    return rank_freeform_tags(recent)
