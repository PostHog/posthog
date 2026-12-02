"""Per-`scanner_type` config schemas and the plain validator, importable without temporalio or the worker graph."""

from typing import Annotated, Any, cast

from pydantic import Field, TypeAdapter

from products.replay_vision.backend.core.scanners.classifier import ClassifierScanner
from products.replay_vision.backend.core.scanners.experiment import ExperimentScanner
from products.replay_vision.backend.core.scanners.monitor import MonitorScanner
from products.replay_vision.backend.core.scanners.scorer import ScorerScanner
from products.replay_vision.backend.core.scanners.summarizer import SummarizerScanner
from products.replay_vision.backend.models.replay_scanner import ScannerType

AnyScanner = Annotated[
    ClassifierScanner | ExperimentScanner | MonitorScanner | ScorerScanner | SummarizerScanner,
    Field(discriminator="scanner_type"),
]
_SCANNER_ADAPTER: TypeAdapter[AnyScanner] = TypeAdapter(cast(Any, AnyScanner))


def validate_scanner_config(
    *, scanner_config: Any, scanner_type: ScannerType, emits_signals: bool = False
) -> AnyScanner:
    """Validate `scanner_config` against the per-`scanner_type` Pydantic schema; raises `ValueError` or `pydantic.ValidationError`."""
    if not isinstance(scanner_config, dict):
        raise ValueError(f"scanner_config must be a JSON object, got {type(scanner_config).__name__}")
    # Spread `scanner_config` first so the trusted top-level columns override anything that leaked into the JSON.
    return _SCANNER_ADAPTER.validate_python(
        {**scanner_config, "scanner_type": scanner_type, "emits_signals": emits_signals}
    )
