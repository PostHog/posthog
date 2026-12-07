import re
import json
from pathlib import Path
from typing import Any

from products.messaging.backend.facade.testing import apply_document_operations

REFERENCE = Path(__file__).resolve().parent.parent / "references" / "email-document-json.md"
JSON_FENCE = re.compile(r"```json\n(.*?)\n```", re.DOTALL)


def _examples() -> list[dict[str, Any]]:
    return [json.loads(block) for block in JSON_FENCE.findall(REFERENCE.read_text(encoding="utf-8"))]


def test_documented_operations_apply_to_the_example_document() -> None:
    (doc,) = [example for example in _examples() if example.get("type") == "doc"]
    operations = [example for example in _examples() if "op" in example]

    edited = apply_document_operations(doc, operations)

    assert edited["content"][0]["content"][0]["text"] == "Welcome aboard, "
    assert edited["content"][0]["attrs"]["level"] == 1
    assert edited["content"][1]["content"][0]["text"] == "Your first week, in three steps."
    assert edited["content"][3]["attrs"]["href"] == "https://example.com/welcome"
    assert edited["content"][4]["type"] == "emailSpacer"
    assert edited["attrs"]["page"]["bodyBackgroundColor"] == "#fafafa"
