import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

from pydantic import JsonValue
from rest_framework.exceptions import ValidationError


def _request(
    operation: Literal["view", "publish-view", "topic-rows"], state: dict | None, envelope: dict
) -> dict[str, Any]:
    binary = shutil.which("hogs-domain") or Path(__file__).resolve().parents[1] / "domain/target/debug/hogs-domain"
    payload = {"operation": operation, "state": state, "envelope": envelope, "now": timezone.now()}
    result = subprocess.run(
        [binary],
        input=json.dumps(payload, cls=DjangoJSONEncoder),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    response = json.loads(result.stdout)
    if "error" in response:
        raise ValidationError(response["error"])
    return response["state"]


def edit_view(state: dict | None, envelope: dict) -> dict[str, Any]:
    return _request("view", state, envelope)


def publish_view(state: dict, source: str, expected: int) -> dict[str, Any]:
    return _request("publish-view", state, {"source": source, "expected": expected})


def topic_rows(state: dict, tool: str) -> list[JsonValue]:
    return _request("topic-rows", state, {"tool": tool})["rows"]
