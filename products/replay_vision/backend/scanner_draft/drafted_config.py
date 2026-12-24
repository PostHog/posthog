"""The scanner config, answer format and experiment scope a draft settles on."""

from collections.abc import Sequence
from typing import Any

import structlog

from products.replay_vision.backend.core.scanners.stored_config import parse_experiment_config
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.scanner_config import scanner_config_error
from products.replay_vision.backend.scope.experiment import (
    MAX_SCOPE_VARIANTS,
    MAX_VARIANT_KEY_LENGTH,
    ExperimentScope,
    ExperimentScopeSettings,
    VariantsSource,
)
from products.replay_vision.backend.tags import slugify_tag

from . import draft_result, llm_prompt

logger = structlog.get_logger(__name__)


_MAX_PROMPT_LENGTH = 20_000

_DEFAULT_SCALE = (0, 10)

# Draft-only sanity bounds. Create accepts any min < max, but a drafted scale outside every plausible
# rubric (0-10, 1-5, 0-100) is model noise, not intent, so it falls back to the default.
_SCALE_MIN_ALLOWED = -100

_SCALE_MAX_ALLOWED = 100

_SCALE_SPAN_ALLOWED = 100


def _normalized_config(parsed: llm_prompt._LlmDraft) -> dict[str, Any]:
    """The type-specific config from the model output, held to the create endpoint's own gate."""
    prompt = parsed.prompt.strip()[:_MAX_PROMPT_LENGTH]
    scanner_config: dict[str, Any] = {"prompt": prompt}
    if parsed.scanner_type == "monitor":
        # Only carried when on, mirroring the wizard toggle's off-by-default.
        if parsed.allow_inconclusive:
            scanner_config["allow_inconclusive"] = True
    elif parsed.scanner_type == "classifier":
        # Order-preserving dedup of slugified tags, dropping anything that slugs to empty.
        tags = list(dict.fromkeys(s for t in parsed.tags if (s := slugify_tag(t))))[: draft_result._MAX_DRAFT_TAGS]
        scanner_config["tags"] = tags
        scanner_config["multi_label"] = parsed.multi_label
    elif parsed.scanner_type == "scorer":
        scale_min, scale_max = parsed.scale_min, parsed.scale_max
        if (
            scale_min >= scale_max
            or scale_min < _SCALE_MIN_ALLOWED
            or scale_max > _SCALE_MAX_ALLOWED
            or scale_max - scale_min > _SCALE_SPAN_ALLOWED
        ):
            scale_min, scale_max = _DEFAULT_SCALE
        scale: dict[str, Any] = {"min": scale_min, "max": scale_max}
        label = (parsed.scale_label or "").strip()
        if label:
            scale["label"] = label
        scanner_config["scale"] = scale
    elif parsed.scanner_type == "summarizer":
        scanner_config["length"] = parsed.length

    # The same gate the create endpoint applies, so the wizard never opens on a config it can't save
    # (e.g. a classifier whose tags all slugified away).
    error = scanner_config_error(ScannerType(parsed.scanner_type), scanner_config)
    if error:
        raise draft_result.DraftError("config_invalid", str(error))
    return scanner_config


def _answer_format(parsed: llm_prompt._LlmDraft) -> llm_prompt._LlmDraft:
    """The draft with a real answer format, so a scope carries the question the model meant to ask.

    `experiment` is not an answer format. It named a sweep, which a scope now names instead, so a
    draft that picked it falls back to the summarizer it was built on.
    """
    if parsed.scanner_type == "experiment":
        return parsed.model_copy(update={"scanner_type": "summarizer"})
    return parsed


def _typed_config(
    parsed: llm_prompt._LlmDraft,
    targeting: dict[str, Any] | None,
    *,
    scope_enabled: bool,
) -> tuple[str, dict[str, Any]]:
    """The scanner type and config for the draft, without the scope.

    With the flag on, an experiment is a scope rather than a type, so the draft keeps the answer
    format the model picked and `_drafted_scope` carries the experiment. Flag off, a draft that
    watches an experiment becomes the experiment type whatever type the model picked, because only
    that type scopes the scan to the experiment's participants.
    """
    if targeting is None or scope_enabled:
        parsed = _answer_format(parsed)
        return parsed.scanner_type, _normalized_config(parsed)
    summary = _normalized_config(parsed.model_copy(update={"scanner_type": "summarizer"}))
    variant = targeting.get("variant")
    scanner_config = {
        **summary,
        "experiment_id": targeting["experiment_id"],
        "variants": targeting.get("variants") or ([variant] if variant else None),
        "balance_variants": True,
    }
    if error := scanner_config_error(ScannerType.EXPERIMENT, scanner_config):
        raise draft_result.DraftError("config_invalid", error)
    return ScannerType.EXPERIMENT.value, scanner_config


def _drafted_targeting(draft: draft_result.ScannerDraft) -> dict[str, Any] | None:
    """The experiment the draft watches, from whichever store it used.

    With the flag on the experiment lives in `scope`, so costing has to read it there or it sizes
    the budget against every session the filters match rather than the experiment's participants.
    """
    if draft.scope is not None:
        return {"experiment_id": draft.scope["experiment_id"], "variants": draft.scope.get("variants")}
    return parse_experiment_config(draft.scanner_config).experiment_scope()


def _scope_the_api_would_refuse(variants: Sequence[str]) -> str | None:
    """Why the create API would refuse a scope naming these variants, or None when it would not.

    Checked before the draft rather than on save, so the wizard never opens on a scanner whose
    save always fails with nothing to say which variant key caused it.

    A variant key comes from a flag's JSONB filters, which bound neither its length nor its count
    and store it verbatim. The scope serializer trims it, so a key that is only whitespace saves as
    blank and a padded one saves as a key the experiment's flag does not define.
    """
    if not variants:
        return "it names no variant to watch"
    if len(variants) > MAX_SCOPE_VARIANTS:
        return f"it watches more than {MAX_SCOPE_VARIANTS} variants. Pick the variants to watch and try again"
    if any(len(v) > MAX_VARIANT_KEY_LENGTH for v in variants):
        return (
            f"one of its variant names is longer than {MAX_VARIANT_KEY_LENGTH} characters. "
            "Rename that variant on the experiment, or pick other variants to watch"
        )
    if any(not v.strip() for v in variants):
        return "one of its variant names is blank. Rename that variant on the experiment"
    if any(v.strip() != v for v in variants):
        return (
            "one of its variant names starts or ends with a space. Rename that variant on the "
            "experiment, or pick other variants to watch"
        )
    return None


def _drafted_scope(
    targeting: dict[str, Any] | None,
    *,
    every_variant: Sequence[str],
    someone_picked: bool,
) -> dict[str, Any] | None:
    """The `scope` the draft watches, or None when it watches every session.

    `variants` is always explicit, because the API refuses a scope that names none.

    `variants_source` describes the list, not who chose it: `all_at_creation` means the list was the
    experiment's full variant set, which is the only thing the launch receiver extends. A narrowed
    list is `user` whether a person or the model narrowed it, because extending it would widen the
    scan past what the draft was costed against.
    """
    if targeting is None:
        return None
    variant = targeting.get("variant")
    picked = list(targeting.get("variants") or ([variant] if variant else []))
    # The flag's JSONB does not make variant keys unique, and the API refuses a repeat, so a
    # duplicate is dropped rather than widening the scan. `picked` is already unique.
    variants = picked or list(dict.fromkeys(every_variant))
    refusal = _scope_the_api_would_refuse(variants)
    if refusal is not None:
        logger.warning(
            "replay_vision.scanner_draft.scope_refused",
            experiment_id=targeting["experiment_id"],
            variant_count=len(variants),
            longest_variant_key=max((len(v) for v in variants), default=0),
            reason=refusal,
        )
        return None
    narrowed = someone_picked or bool(picked) and len(variants) < len(set(every_variant))
    settings = ExperimentScopeSettings(
        experiment_id=targeting["experiment_id"],
        variants=variants,
        variants_source=(VariantsSource.USER if narrowed else VariantsSource.ALL_AT_CREATION).value,
    )
    return ExperimentScope(settings).as_stored()
