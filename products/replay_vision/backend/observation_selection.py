"""Which observations an outcome selection (verdicts, tags, score bounds) picks, in SQL and in memory.

Alerts, the observations list and impact all filter on the same outcome fields, so they share these
functions. Tags compare by slug, the way search does: fixed-vocabulary tags are stored as the person typed
them, so an exact comparison misses a selection written in another case or spelling.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Q

from products.replay_vision.backend.core.scanners.stored_config import ClassifierConfig, parse_scanner_config
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.tags import slug_list, slugify_tag

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from products.replay_vision.backend.models import ReplayObservation, ReplayScanner


def fixed_tag_vocabulary(scanners: Iterable["ReplayScanner"]) -> list[str]:
    """The fixed tags the scanners' configs list, spelled as the person typed them, which is how they are stored."""
    vocabulary: list[str] = []
    for scanner in scanners:
        if scanner.scanner_type == ScannerType.CLASSIFIER:
            config = parse_scanner_config(scanner.scanner_type, scanner.scanner_config)
            vocabulary.extend(cast(ClassifierConfig, config).tags)
    return vocabulary


def carries_any_tag_q(tags: Iterable[Any], vocabulary: Iterable[str] = ()) -> Q:
    """Observations whose fixed or freeform tags include any of `tags`, compared by slug.

    Freeform tags are stored as slugs and fixed tags as the vocabulary spells them, so the slugs plus every
    vocabulary spelling that slugs the same cover both, and each stays a plain JSONB containment.
    """
    tags = list(tags)
    slugs = set(slug_list(tags))
    if not slugs:
        return Q(pk__in=[])
    spellings = {
        *slugs,
        *(tag for tag in tags if isinstance(tag, str)),
        *(t for t in vocabulary if slugify_tag(t) in slugs),
    }
    q = Q()
    for spelling in sorted(spellings):
        q |= Q(scanner_result__model_output__tags__contains=[spelling])
        q |= Q(scanner_result__model_output__tags_freeform__contains=[spelling])
    return q


def apply_observation_predicate(
    queryset: "QuerySet[ReplayObservation]", selection: dict[str, Any], vocabulary: Iterable[str] = ()
) -> "QuerySet[ReplayObservation]":
    """Narrow an observation queryset to the alert's targeting predicate ("run this on…").

    Filters on the persisted `scanner_result["model_output"]` JSON: monitor verdicts, classifier tags
    (fixed or freeform, any-of), and scorer score bounds. Empty or absent keys are ignored, so a
    default `selection` matches everything. Verdict/score filters implicitly exclude observations of
    other scanner types (the JSON key is absent there), which is what targeting means.
    """
    verdicts = selection.get("verdict") or []
    if isinstance(verdicts, str):  # tolerate a legacy single-string row
        verdicts = [verdicts]
    if verdicts:
        queryset = queryset.filter(scanner_result__model_output__verdict__in=verdicts)
    tags = selection.get("tags") or []
    if tags:
        queryset = queryset.filter(carries_any_tag_q(tags, vocabulary))
    # jsonb comparison is numeric for JSON numbers, so these bounds work for int and float scores.
    # bool is rejected explicitly (it's an int subclass but a nonsensical bound).
    min_score = selection.get("min_score")
    if isinstance(min_score, int | float) and not isinstance(min_score, bool):
        queryset = queryset.filter(scanner_result__model_output__score__gte=min_score)
    max_score = selection.get("max_score")
    if isinstance(max_score, int | float) and not isinstance(max_score, bool):
        queryset = queryset.filter(scanner_result__model_output__score__lte=max_score)

    return queryset


def _stored_tags(value: Any) -> list[str]:
    # Mirrors JSONB containment, which only looks inside arrays: a stored string or number holds no tags.
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def selection_matches(model_output: dict[str, Any], selection: dict[str, Any]) -> bool:
    """`apply_observation_predicate` for one in-memory model output, so the hot success path runs no query."""
    verdicts = selection.get("verdict")
    if verdicts:
        if isinstance(verdicts, str):
            verdicts = [verdicts]
        if model_output.get("verdict") not in verdicts:
            return False

    tags = selection.get("tags")
    if tags:
        carried = slug_list(tag for key in ("tags", "tags_freeform") for tag in _stored_tags(model_output.get(key)))
        if not set(carried).intersection(slug_list(tags)):
            return False

    for key, opposite in (("min_score", False), ("max_score", True)):
        bound = selection.get(key)
        # Non-numeric bounds (bool included) are ignored, as in `apply_observation_predicate`.
        if not isinstance(bound, int | float) or isinstance(bound, bool):
            continue
        score = model_output.get("score")
        if not isinstance(score, int | float) or isinstance(score, bool):
            return False
        if (score > bound) if opposite else (score < bound):
            return False

    return True
