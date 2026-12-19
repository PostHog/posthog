"""The aspect sentiment model: how one sentence speaks of one named brand.

DeBERTa-v3 fine-tuned for aspect-based sentiment reads a (sentence, brand) pair, so praise of a competitor in the
same sentence does not count for the brand. Dockerfile.aeo bakes the exported ONNX model; it only loads on the AEO
Temporal worker, and the worker refuses a model file that differs from the bake's SHA256 manifest.
"""

from __future__ import annotations

import os
import asyncio
import threading
import contextvars
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from posthog.dataclasses import frozen
from posthog.onnx_model_integrity import verify_model_files

ASPECT_MODEL = "yangheng/deberta-v3-base-absa-v1.1"
# The worker image sets a root-owned path. The fallback sits in the user's home, not in a /tmp directory another
# account on the host could create first and fill with its own model files.
ASPECT_MODEL_CACHE = Path(
    os.environ.get("POSTHOG_ASPECT_SENTIMENT_MODEL_CACHE")
    or Path.home() / ".cache" / "posthog" / "aspect-sentiment-onnx"
)
ASPECT_MAX_TOKENS = 256

# One thread runs the model, and one fast tokenizer is enough: the Rust tokenizer cannot be shared across threads.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aeo-aspect-sentiment")
_lock = threading.Lock()
_cache: dict[str, _AspectModel] = {}


@frozen
class _AspectModel:
    session: Any
    tokenizer: Any


def load() -> None:
    """Load the model now, so a missing or altered model fails before any answer is read.

    Raises ImportError without the ML dependencies, FileNotFoundError without the baked model, and
    ModelIntegrityError when a file differs from the bake's manifest."""
    _model()


async def classify_in_executor(sentences: list[str], aspect: str) -> list[dict[str, float]]:
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(_executor, context.run, classify, sentences, aspect)


def classify(sentences: list[str], aspect: str) -> list[dict[str, float]]:
    """Per sentence, the probability that it speaks of `aspect` negatively, neutrally or positively."""
    import numpy as np  # noqa: PLC0415 -- the worker image's ML dependencies

    model = _model()
    encoded = model.tokenizer(
        sentences,
        [aspect] * len(sentences),
        return_tensors="np",
        truncation=True,
        max_length=ASPECT_MAX_TOKENS,
        padding=True,
    )
    logits = np.asarray(model.session(**encoded).logits)
    exp = np.exp(logits - logits.max(axis=-1, keepdims=True))
    probabilities = exp / exp.sum(axis=-1, keepdims=True)
    labels = {int(index): name.lower() for index, name in model.session.config.id2label.items()}
    return [{labels[i]: float(row[i]) for i in labels} for row in probabilities]


def _model() -> _AspectModel:
    with _lock:
        if "model" not in _cache:
            onnx_path = ASPECT_MODEL_CACHE / "model.onnx"
            if not onnx_path.exists():
                raise FileNotFoundError(f"Aspect sentiment model not found at {onnx_path}")
            # Raises ModelIntegrityError when a file differs from the bake's manifest, before ONNX Runtime parses it.
            verify_model_files(ASPECT_MODEL_CACHE)
            from onnxruntime import SessionOptions  # noqa: PLC0415 -- the worker image's ML dependencies
            from optimum.onnxruntime import ORTModelForSequenceClassification  # noqa: PLC0415
            from transformers import AutoTokenizer  # noqa: PLC0415

            options = SessionOptions()
            options.intra_op_num_threads = 1
            options.inter_op_num_threads = 1
            _cache["model"] = _AspectModel(
                session=ORTModelForSequenceClassification.from_pretrained(
                    str(ASPECT_MODEL_CACHE), session_options=options
                ),
                tokenizer=AutoTokenizer.from_pretrained(str(ASPECT_MODEL_CACHE)),
            )
        return _cache["model"]
