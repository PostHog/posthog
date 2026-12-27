from typing import Any, get_args

from parameterized import parameterized

from products.replay_vision.backend.api.schema_fields import AnyScannerConfig
from products.replay_vision.backend.core.scanners import validate_scanner_config
from products.replay_vision.backend.core.scanners.stored_config import (
    ClassifierConfig,
    ExperimentConfig,
    MonitorConfig,
    ScorerConfig,
    StoredScannerConfig,
    StoredScoreScale,
    SummarizerConfig,
    parse_scanner_config,
)
from products.replay_vision.backend.models.replay_scanner import ScannerType


class TestParseScannerConfig:
    @parameterized.expand(
        [
            (
                "monitor_without_inconclusive_flag",
                ScannerType.MONITOR,
                {"prompt": "Did checkout fail?"},
                MonitorConfig(prompt="Did checkout fail?", allow_inconclusive=False),
            ),
            (
                "classifier_without_multi_label",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["a", "b"]},
                ClassifierConfig(prompt="p", tags=("a", "b"), multi_label=True, allow_freeform_tags=False),
            ),
            (
                "classifier_single_label",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["a"], "multi_label": False},
                ClassifierConfig(prompt="p", tags=("a",), multi_label=False, allow_freeform_tags=False),
            ),
            (
                "scorer_without_scale",
                ScannerType.SCORER,
                {"prompt": "p"},
                ScorerConfig(prompt="p", scale=None),
            ),
            (
                "scorer_keeps_int_bounds",
                ScannerType.SCORER,
                {"prompt": "p", "scale": {"min": 1, "max": 5.5, "label": "joy"}},
                ScorerConfig(prompt="p", scale=StoredScoreScale(min=1, max=5.5, label="joy")),
            ),
            (
                "summarizer_with_dropped_embeddings_key",
                ScannerType.SUMMARIZER,
                {"prompt": "p", "length": "short", "emits_embeddings": True},
                SummarizerConfig(prompt="p", length="short"),
            ),
            (
                "experiment_without_optional_keys",
                ScannerType.EXPERIMENT,
                {"prompt": "p", "experiment_id": 7},
                ExperimentConfig(
                    prompt="p",
                    length=None,
                    experiment_id=7,
                    variants=None,
                    balance_variants=None,
                    start_on_launch=None,
                ),
            ),
            (
                "mistyped_fields_read_as_absent",
                ScannerType.EXPERIMENT,
                {"prompt": 3, "experiment_id": True, "variants": "control", "balance_variants": "no"},
                ExperimentConfig(
                    prompt="",
                    length=None,
                    experiment_id=None,
                    variants=None,
                    balance_variants=None,
                    start_on_launch=None,
                ),
            ),
            (
                "not_an_object",
                ScannerType.SCORER,
                None,
                ScorerConfig(prompt="", scale=None),
            ),
        ]
    )
    def test_reads_legacy_and_off_shape_configs(
        self, _name: str, scanner_type: ScannerType, raw: Any, expected: StoredScannerConfig
    ) -> None:
        assert parse_scanner_config(scanner_type, raw) == expected

    def test_scale_bounds_keep_their_stored_number_type(self) -> None:
        config = parse_scanner_config(ScannerType.SCORER, {"prompt": "p", "scale": {"min": 1, "max": 5.0}})

        assert isinstance(config, ScorerConfig) and config.scale is not None
        assert (type(config.scale.min), type(config.scale.max)) == (int, float)

    @parameterized.expand(
        [
            ("no_experiment", {"prompt": "p"}, None),
            ("absent_keys_are_omitted", {"experiment_id": 7}, {"experiment_id": 7, "variants": None}),
            (
                "an_empty_variant_list_stays_a_list",
                {"experiment_id": 7, "variants": []},
                {"experiment_id": 7, "variants": []},
            ),
            ("an_id_stored_as_text_still_scopes", {"experiment_id": "7"}, {"experiment_id": 7, "variants": None}),
            ("an_id_stored_as_a_float_still_scopes", {"experiment_id": 7.0}, {"experiment_id": 7, "variants": None}),
            ("an_id_that_is_no_number_reads_as_no_scope", {"experiment_id": "seven"}, None),
            (
                "defaults_are_omitted",
                {"experiment_id": 7, "balance_variants": True, "start_on_launch": False},
                {"experiment_id": 7, "variants": None},
            ),
            (
                "non_defaults_are_carried",
                {"experiment_id": 7, "variants": ["control"], "balance_variants": False, "start_on_launch": True},
                {"experiment_id": 7, "variants": ["control"], "balance": False, "start_on_launch": True},
            ),
        ]
    )
    def test_experiment_scope(self, _name: str, raw: dict[str, Any], expected: dict[str, Any] | None) -> None:
        config = parse_scanner_config(ScannerType.EXPERIMENT, raw)

        assert isinstance(config, ExperimentConfig)
        assert config.experiment_scope() == expected


class TestScannerConfigSchemaParity:
    @parameterized.expand([(scanner_type,) for scanner_type in ScannerType])
    def test_documented_keys_match_what_the_write_gate_accepts(self, scanner_type: ScannerType) -> None:
        documented = next(
            schema
            for schema in get_args(AnyScannerConfig.model_fields["root"].annotation)
            if schema.__name__ == f"{scanner_type.value.title()}ScannerConfig"
        )
        scanner = type(validate_scanner_config(scanner_config=_VALID_CONFIGS[scanner_type], scanner_type=scanner_type))
        # Keys the gate lets through but no client should send: set by column, or injected per scan.
        undocumented = scanner.session_fields | {"emits_signals", "scanner_type", "known_freeform_tags"}
        assert set(documented.model_fields) == set(scanner.model_fields) - undocumented


_VALID_CONFIGS: dict[ScannerType, dict[str, Any]] = {
    ScannerType.MONITOR: {"prompt": "p"},
    ScannerType.CLASSIFIER: {"prompt": "p", "tags": ["a"]},
    ScannerType.SCORER: {"prompt": "p", "scale": {"min": 0, "max": 1}},
    ScannerType.SUMMARIZER: {"prompt": "p"},
    ScannerType.EXPERIMENT: {"prompt": "p", "experiment_id": 1},
}
