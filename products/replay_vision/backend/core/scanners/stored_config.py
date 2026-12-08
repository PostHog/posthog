"""A typed read of the `scanner_config` JSON stored on a scanner or an observation snapshot.

The write gate lives in `scanner_config.py` and the scan-time schemas in this package; a missing or mistyped
field never raises, because rows saved before a field existed, or by a path that skipped the gate, still have to be readable.
"""

from typing import Any

from posthog.dataclasses import frozen

from products.replay_vision.backend.models.replay_scanner import ScannerType


@frozen
class StoredScoreScale:
    # Kept as stored rather than coerced to float, because readers format these numbers into fingerprinted text.
    min: int | float | None
    max: int | float | None
    label: str | None


@frozen
class MonitorConfig:
    prompt: str
    allow_inconclusive: bool


@frozen
class ClassifierConfig:
    prompt: str
    tags: tuple[str, ...]
    multi_label: bool
    allow_freeform_tags: bool


@frozen
class ScorerConfig:
    prompt: str
    # None on rows saved before the scale was required.
    scale: StoredScoreScale | None


@frozen
class SummarizerConfig:
    prompt: str
    length: str | None


@frozen
class ExperimentConfig:
    prompt: str
    length: str | None
    experiment_id: int | None
    # None means every variant.
    variants: tuple[str, ...] | None
    # None when the key is absent, which readers treat differently from an explicit value.
    balance_variants: bool | None
    start_on_launch: bool | None

    def experiment_scope(self) -> dict[str, Any] | None:
        """The experiment scope this config carries, in the scope column's key names.

        Carries `balance_variants` and `start_on_launch` across under the scope names, so a scanner that samples
        proportionally keeps doing so once the sampler reads the scope instead of the config. Both are omitted at
        their default, because the mirror decides whether it owns a row's scope by comparing the stored blob
        against a fresh derivation of it.
        """
        if self.experiment_id is None:
            return None
        scope: dict[str, Any] = {
            "experiment_id": self.experiment_id,
            "variants": list(self.variants) if self.variants is not None else None,
        }
        if self.balance_variants is False:
            scope["balance"] = False
        if self.start_on_launch is True:
            scope["start_on_launch"] = True
        return scope


StoredScannerConfig = MonitorConfig | ClassifierConfig | ScorerConfig | SummarizerConfig | ExperimentConfig


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _number(value: object) -> int | float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _str_list(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _scale(value: object) -> StoredScoreScale | None:
    if not isinstance(value, dict):
        return None
    return StoredScoreScale(
        min=_number(value.get("min")), max=_number(value.get("max")), label=_str(value.get("label"))
    )


def _experiment_id(value: object) -> int | None:
    # A whole number stored as text or as a float still names its experiment, and reading it as absent would unscope the scanner.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def parse_experiment_config(raw: object) -> ExperimentConfig:
    config = raw if isinstance(raw, dict) else {}
    return ExperimentConfig(
        prompt=_str(config.get("prompt")) or "",
        length=_str(config.get("length")),
        experiment_id=_experiment_id(config.get("experiment_id")),
        variants=_str_list(config.get("variants")),
        balance_variants=_bool(config.get("balance_variants")),
        start_on_launch=_bool(config.get("start_on_launch")),
    )


def parse_scanner_config(scanner_type: ScannerType | str, raw: object) -> StoredScannerConfig:
    """Read a stored config as its type's shape; a missing or mistyped field reads as that field's default.

    Raises `ValueError` for a scanner type that does not exist.
    """
    config = raw if isinstance(raw, dict) else {}
    prompt = _str(config.get("prompt")) or ""
    match ScannerType(scanner_type):
        case ScannerType.MONITOR:
            return MonitorConfig(prompt=prompt, allow_inconclusive=_bool(config.get("allow_inconclusive")) or False)
        case ScannerType.CLASSIFIER:
            multi_label = _bool(config.get("multi_label"))
            return ClassifierConfig(
                prompt=prompt,
                tags=_str_list(config.get("tags")) or (),
                multi_label=True if multi_label is None else multi_label,
                allow_freeform_tags=_bool(config.get("allow_freeform_tags")) or False,
            )
        case ScannerType.SCORER:
            return ScorerConfig(prompt=prompt, scale=_scale(config.get("scale")))
        case ScannerType.SUMMARIZER:
            return SummarizerConfig(prompt=prompt, length=_str(config.get("length")))
        case ScannerType.EXPERIMENT:
            return parse_experiment_config(config)
    raise ValueError(f"No stored config shape for scanner type {scanner_type!r}")
