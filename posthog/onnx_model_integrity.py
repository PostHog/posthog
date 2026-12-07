"""SHA256 checks for the ONNX model directories that the image bakes.

ONNX Runtime runs whatever graph model.onnx holds, and a crafted graph can run code in the worker. The bake
records the SHA256 of every file it writes in MANIFEST_FILE. A loader calls verify_model_files before it
creates a session, so a file that changed after the bake, or a file the bake did not write, stops the load.
"""

import json
import hashlib
from pathlib import Path

# The bake steps in Dockerfile.aeo and Dockerfile.llm-analytics and bin/download-sentiment-model write this file.
# They cannot import this module, so keep the name and the format the same in all of them.
MANIFEST_FILE = "sha256-manifest.json"

_HASH_CHUNK_BYTES = 1024 * 1024


class ModelIntegrityError(RuntimeError):
    pass


def verify_model_files(model_dir: Path) -> None:
    """Raise ModelIntegrityError unless the files in model_dir are exactly the files of its manifest."""
    manifest_path = model_dir / MANIFEST_FILE
    try:
        expected = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as error:
        raise ModelIntegrityError(f"Cannot read the model manifest {manifest_path}: {error}") from error
    if not isinstance(expected, dict) or not all(
        isinstance(name, str) and isinstance(digest, str) for name, digest in expected.items()
    ):
        raise ModelIntegrityError(f"The model manifest {manifest_path} is not a map of file names to SHA256 digests")

    # ONNX Runtime and the tokenizer read other files in the directory, such as external tensor data, so a file
    # that the manifest does not list fails the check too.
    present = {path.relative_to(model_dir).as_posix() for path in model_dir.rglob("*") if path.is_file()}
    present.discard(MANIFEST_FILE)
    if present != set(expected):
        raise ModelIntegrityError(
            f"The files in {model_dir} do not match its manifest: "
            f"not in the manifest {sorted(present - set(expected))}, missing {sorted(set(expected) - present)}"
        )
    for name, expected_digest in sorted(expected.items()):
        actual_digest = _sha256(model_dir / name)
        if actual_digest != expected_digest:
            raise ModelIntegrityError(
                f"SHA256 mismatch for {model_dir / name}: the manifest has {expected_digest}, the file has {actual_digest}"
            )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
