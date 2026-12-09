import re
from pathlib import Path

from products.logs.backend.presentation.views.api import _LogsServicesBodySerializer

SKILL_PATH = Path(__file__).parent / "investigating-logs" / "SKILL.md"
SCOPE_PARAMS = {"serviceNames", "serviceNameSearch", "environment"}


def _services_tool_row(skill_content: str) -> str:
    rows = [line for line in skill_content.splitlines() if line.startswith("| `posthog:logs-services-create`")]
    assert len(rows) == 1
    return rows[0]


def _health_workflow_services_step(skill_content: str) -> str:
    section = re.search(r'^### "Is it healthy\?".*?(?=^### )', skill_content, re.MULTILINE | re.DOTALL)
    assert section is not None
    steps = re.split(r"^\d+\. ", section.group(0), flags=re.MULTILINE)
    services_steps = [step for step in steps if "posthog:logs-services-create" in step]
    assert len(services_steps) == 1
    return services_steps[0]


def test_services_guidance_scopes_the_call_with_parameters_the_tool_accepts() -> None:
    skill_content = SKILL_PATH.read_text(encoding="utf-8")
    accepted_fields = set(_LogsServicesBodySerializer().fields)

    for text in (_services_tool_row(skill_content), _health_workflow_services_step(skill_content)):
        named_scopes = {param for param in SCOPE_PARAMS if f"`{param}`" in text}
        assert named_scopes, text
        assert named_scopes <= accepted_fields

    assert re.search(r"\btop[- ]\d+", _services_tool_row(skill_content), re.IGNORECASE) is None
