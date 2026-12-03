"""The envelope every PostMono evidence producer writes: revision stamps and an atomic write.

A reader compares `base` and `head` with the revisions it diffed, so a file left from another revision reads as
missing. The file appears only once its bytes are complete, so a producer that fails or is killed while it writes
leaves no file, which also reads as missing.
"""

import os
import re
import json
from pathlib import Path
from typing import Any

# A full commit id: SHA-1 or SHA-256 object format. An abbreviated id or a ref name could match another revision.
FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
STAMPS = ("base", "head")


class EnvelopeError(ValueError):
    pass


class StampedEvidenceWriter:
    """Writes one producer's evidence file, stamped with the revisions it describes."""

    def __init__(self, base: str, head: str) -> None:
        for name, value in (("base", base), ("head", head)):
            if not FULL_SHA.fullmatch(value):
                raise EnvelopeError(f"{name} {value!r} is not a full commit id")
        self.base = base
        self.head = head

    def stamped(self, data: dict[str, Any]) -> dict[str, Any]:
        for key in STAMPS:
            if key in data:
                raise EnvelopeError(f"the evidence already sets {key}; only the writer stamps it")
        return {**data, "base": self.base, "head": self.head}

    def write(self, path: Path, data: dict[str, Any]) -> None:
        """Writes the stamped data to `path` through a temporary file in the same directory.

        os.replace is atomic only inside one filesystem, so the temporary file sits beside the target. The data is
        serialized before the temporary file opens, so a value JSON cannot hold leaves nothing behind.
        """
        text = json.dumps(self.stamped(data), indent=2, sort_keys=True) + "\n"
        temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
