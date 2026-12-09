import sys
import json
import types
import hashlib
import threading
import importlib.util
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.onnx_model_integrity import MANIFEST_FILE, ModelIntegrityError, verify_model_files
from posthog.temporal.ai_observability.sentiment import model
from posthog.temporal.ai_observability.sentiment.model import classify
from posthog.temporal.ai_observability.sentiment.schema import SentimentResult


def _make_pipeline_output(label: str, score: float) -> list[dict[str, object]]:
    """Build a single pipeline result (list of label/score dicts)."""
    labels_scores = {
        "positive": 0.05,
        "neutral": 0.05,
        "negative": 0.05,
    }
    labels_scores[label] = score
    return [{"label": name, "score": s} for name, s in labels_scores.items()]


class TestClassifyBatch:
    @parameterized.expand(
        [
            ("empty_input", [], []),
            (
                "single_text",
                ["hello"],
                [
                    SentimentResult(
                        label="positive", score=0.9, scores={"positive": 0.9, "neutral": 0.05, "negative": 0.05}
                    )
                ],
            ),
            (
                "multiple_texts",
                ["great", "terrible"],
                [
                    SentimentResult(
                        label="positive", score=0.9, scores={"positive": 0.9, "neutral": 0.05, "negative": 0.05}
                    ),
                    SentimentResult(
                        label="negative", score=0.8, scores={"positive": 0.05, "neutral": 0.05, "negative": 0.8}
                    ),
                ],
            ),
        ]
    )
    @patch("posthog.temporal.ai_observability.sentiment.model._thread_pipeline")
    def test_classify(self, _name: str, texts: list[str], expected: list[SentimentResult], mock_load: MagicMock):
        if not texts:
            result = classify(texts)
            assert result == expected
            mock_load.assert_not_called()
            return

        mock_pipe = MagicMock()
        labels = ["positive", "negative", "neutral", "positive"]
        pipeline_outputs = []
        for i, _text in enumerate(texts):
            label = labels[i % len(labels)]
            score = 0.9 if label == "positive" else 0.8
            pipeline_outputs.append(_make_pipeline_output(label, score))

        mock_pipe.return_value = pipeline_outputs
        mock_load.return_value = mock_pipe

        result = classify(texts)

        mock_pipe.assert_called_once_with(texts, batch_size=32)
        assert len(result) == len(expected)
        for r, e in zip(result, expected):
            assert r.label == e.label
            assert r.score == e.score

    @patch("posthog.temporal.ai_observability.sentiment.model._thread_pipeline")
    def test_low_confidence_polar_score_resolves_to_neutral(self, mock_load: MagicMock):
        # A near-tie that argmaxes to negative must come back neutral — guards the wiring
        # of the neutral-margin gate into the model's result parsing.
        mock_pipe = MagicMock()
        mock_pipe.return_value = [
            [
                {"label": "negative", "score": 0.504},
                {"label": "neutral", "score": 0.468},
                {"label": "positive", "score": 0.028},
            ]
        ]
        mock_load.return_value = mock_pipe

        result = classify(["retention graph for these people"])

        assert result[0].label == "neutral"

    @patch("posthog.temporal.ai_observability.sentiment.model._thread_pipeline")
    def test_missing_labels_filled_with_zero(self, mock_load: MagicMock):
        mock_pipe = MagicMock()
        mock_pipe.return_value = [[{"label": "positive", "score": 0.95}]]
        mock_load.return_value = mock_pipe

        result = classify(["text"])

        assert result[0].scores["neutral"] == 0.0
        assert result[0].scores["negative"] == 0.0
        assert result[0].scores["positive"] == 0.95

    def test_concurrent_calls_run_in_parallel_with_one_pipeline_per_thread(self):
        first_call_entered = threading.Event()
        release_first_call = threading.Event()
        built_for_threads: list[int] = []

        def build_pipeline(_model: object):
            built_for_threads.append(threading.get_ident())
            is_first = len(built_for_threads) == 1

            def fake_pipe(texts: list[str], batch_size: int) -> list[list[dict[str, object]]]:
                if is_first:
                    first_call_entered.set()
                    assert release_first_call.wait(timeout=5)
                return [_make_pipeline_output("positive", 0.9) for _ in texts]

            return fake_pipe

        with (
            patch.object(model, "_thread_state", threading.local()),
            patch.object(model, "_load_model", return_value=object()),
            patch.object(model, "_build_pipeline", side_effect=build_pipeline),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(classify, ["first"])
            assert first_call_entered.wait(timeout=5)
            second = executor.submit(classify, ["second"])
            assert second.result(timeout=5)[0].label == "positive"
            assert not first.done()
            release_first_call.set()
            assert first.result(timeout=5)[0].label == "positive"

        assert len(set(built_for_threads)) == 2


def bake(model_dir: Path) -> Path:
    """Write a model directory and its manifest the way the image bake does."""
    model_dir.mkdir(parents=True, exist_ok=True)
    files = {"model.onnx": b"onnx graph", "config.json": b"{}", "tokenizer.json": b"{}"}
    for name, content in files.items():
        (model_dir / name).write_bytes(content)
    manifest = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    (model_dir / MANIFEST_FILE).write_text(json.dumps(manifest))
    return model_dir


def _tamper_model(model_dir: Path) -> None:
    (model_dir / "model.onnx").write_bytes(b"crafted graph")


def _add_external_data(model_dir: Path) -> None:
    (model_dir / "model.onnx_data").write_bytes(b"tensors")


def _delete_listed_file(model_dir: Path) -> None:
    (model_dir / "tokenizer.json").unlink()


def _delete_manifest(model_dir: Path) -> None:
    (model_dir / MANIFEST_FILE).unlink()


def _rewrite_manifest_digest(model_dir: Path) -> None:
    manifest = json.loads((model_dir / MANIFEST_FILE).read_text())
    manifest["model.onnx"] = "0" * 64
    (model_dir / MANIFEST_FILE).write_text(json.dumps(manifest))


def _corrupt_manifest(model_dir: Path) -> None:
    (model_dir / MANIFEST_FILE).write_text("not json")


@pytest.mark.parametrize(
    "change",
    [
        _tamper_model,
        _add_external_data,
        _delete_listed_file,
        _delete_manifest,
        _rewrite_manifest_digest,
        _corrupt_manifest,
    ],
)
def test_verify_rejects_a_model_directory_that_differs_from_its_manifest(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    model_dir = bake(tmp_path / "model")
    change(model_dir)

    with pytest.raises(ModelIntegrityError):
        verify_model_files(model_dir)


def test_verify_accepts_the_files_the_bake_wrote(tmp_path: Path) -> None:
    verify_model_files(bake(tmp_path / "model"))


def test_live_model_refuses_to_load_a_tampered_model_onnx(tmp_path: Path) -> None:
    model_dir = bake(tmp_path / "model")
    _tamper_model(model_dir)

    with patch.object(model, "ONNX_CACHE_DIR", model_dir), patch.dict(model._model_cache, clear=True):
        with pytest.raises(ModelIntegrityError, match="model.onnx"):
            model._load_model()


def _load_download_script() -> types.ModuleType:
    path = Path(__file__).resolve().parents[5] / "bin" / "download-sentiment-model"
    loader = SourceFileLoader("download_sentiment_model", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    script = importlib.util.module_from_spec(spec)
    loader.exec_module(script)
    return script


def test_dev_download_refuses_files_that_differ_from_the_pinned_hashes(tmp_path: Path) -> None:
    script = _load_download_script()
    cache_dir = tmp_path / "cache"

    def tampered_download(repo_id: str, filename: str, *, revision: str, local_dir: Path) -> str:
        path = Path(local_dir) / filename
        path.write_bytes(b"crafted weights")
        return str(path)

    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = tampered_download  # type: ignore[attr-defined]
    with patch.object(script, "CACHE_DIR", cache_dir), patch.dict(sys.modules, {"huggingface_hub": hub}):
        with pytest.raises(SystemExit, match="HASH MISMATCH"):
            script.main()

    assert not (cache_dir / MANIFEST_FILE).exists()
