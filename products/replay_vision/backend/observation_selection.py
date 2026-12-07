"""Which observations an outcome selection (verdicts, tags, score bounds) picks, in SQL and in memory.

Alerts, the observations list and impact all filter on the same outcome fields, so they share these two
functions. Tags compare by slug on both sides, the way search does: fixed-vocabulary tags are stored as the
person typed them, so an exact comparison misses a selection written in another case or spelling.
"""

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.db.models import BooleanField, Expression, F, Func, Q

from products.replay_vision.backend.tags import postgres_slugify_sql, slug_list

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from products.replay_vision.backend.models import ReplayObservation


class _CarriesAnyTagSlug(Func):
    # Lax-mode `[*]` turns a missing key into no rows and a non-array into one, so no row raises.
    template = (
        "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
        "jsonb_path_query_array(%(expressions)s, '$.model_output.tags[*]') "
        "|| jsonb_path_query_array(%(expressions)s, '$.model_output.tags_freeform[*]')) AS stored_tag "
        f"WHERE {postgres_slugify_sql('stored_tag')} = ANY(%(slugs)s))"
    )
    output_field = BooleanField()

    def __init__(self, scanner_result: Expression, slugs: list[str]) -> None:
        super().__init__(scanner_result)
        self.slugs = slugs

    def as_sql(self, compiler: Any, connection: Any, **extra_context: Any) -> tuple[str, list[Any]]:
        column_sql, column_params = compiler.compile(self.source_expressions[0])
        sql = self.template % {"expressions": column_sql, "slugs": "%s"}
        # The column appears twice in the template, so its parameters do too.
        return sql, [*column_params, *column_params, self.slugs]


def carries_any_tag_q(tags: Iterable[Any]) -> Q:
    """Observations whose fixed or freeform tags include any of `tags`, compared by slug."""
    slugs = slug_list(tags)
    if not slugs:
        return Q(pk__in=[])
    return Q(_CarriesAnyTagSlug(F("scanner_result"), slugs))


def apply_observation_predicate(
    queryset: "QuerySet[ReplayObservation]", selection: dict[str, Any]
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
        queryset = queryset.filter(carries_any_tag_q(tags))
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
    # Mirrors lax-mode `[*]` in `_CarriesAnyTagSlug`: a list unnests, a lone scalar counts as one tag, null as none.
    values = value if isinstance(value, list) else [] if value is None else [value]
    return [v if isinstance(v, str) else json.dumps(v) for v in values if v is not None]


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
