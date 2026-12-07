from pathlib import Path

import yaml
from drf_spectacular.generators import SchemaGenerator
from jsonschema import Draft202012Validator
from rest_framework.routers import SimpleRouter

from products.hogs.backend.chat import CHAT_OUTPUT_SCHEMA
from products.hogs.backend.goal_findings import Finding, output_schema
from products.hogs.backend.presentation.views import TopicViewSet
from products.hogs.backend.report_turns import report_reply_schema
from products.hogs.backend.task_results import research_output_error, task_output_schema


def test_model_tools_have_flat_root_schemas() -> None:
    router = SimpleRouter()
    router.register("hogs/topics", TopicViewSet, basename="project_hogs_topics")
    openapi = SchemaGenerator(patterns=router.urls).get_schema(request=None, public=True)
    mcp = yaml.safe_load((Path(__file__).resolve().parents[2] / "mcp" / "tools.yaml").read_text())
    operations = {
        operation["operationId"]: operation
        for path in openapi["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }

    schemas = {
        "chat reply": CHAT_OUTPUT_SCHEMA,
        "report reply": report_reply_schema(),
        "board task": task_output_schema({}),
        "build result": task_output_schema({"proposal_id": "proposal"}),
        "research result": task_output_schema({"research_trigger": "trigger"}),
        "initial Scout record": Finding.model_json_schema(),
        "Scout record with basis": output_schema(
            "trigger", [{"id": "row"}], {"secondary"}, allow_idea=True, basis_ids={"owner-fact"}
        ),
        "Scout record without basis": output_schema(
            "trigger", [{"id": "row"}], set(), allow_idea=True, basis_ids=set()
        ),
        "Scout measurement": output_schema("trigger", [], set(), allow_idea=False, basis_ids=set()),
    }
    for name, tool in mcp["tools"].items():
        operation = operations[tool["operation"]]
        body = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
        if body is None:
            body = {"type": "object", "properties": {p["name"]: p["schema"] for p in operation.get("parameters", [])}}
        if ref := body.get("$ref"):
            body = openapi["components"]["schemas"][ref.rsplit("/", 1)[-1]]
        schemas[name] = body

    for name, schema in schemas.items():
        assert schema.get("type") == "object", name
        assert not {"oneOf", "allOf", "anyOf"} & schema.keys(), name

    research = Draft202012Validator(schemas["research result"])
    conclusion = {"result_type": "conclusion", "conclusion": "The counts fell.", "answered": "partly", "basis": "data"}
    question = {"result_type": "needs_information", "information_needed": "the path affected"}
    for output in (conclusion, question):
        assert research.is_valid(output)
        assert research_output_error(output) is None
    for output in (
        {**conclusion, "information_needed": "the path affected"},
        {**question, "conclusion": "The counts fell."},
        {"result_type": "conclusion"},
        {"result_type": "needs_information"},
    ):
        assert not research.is_valid(output)
        assert research_output_error(output)
