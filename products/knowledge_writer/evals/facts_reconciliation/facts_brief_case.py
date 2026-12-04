from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from posthog.dataclasses import frozen

from products.knowledge_writer.backend.logic import facts_launch
from products.knowledge_writer.backend.logic.routing import PageRouting

from .facts_brief import FactsBrief, facts_brief_request
from .fixtures import PRODUCT_SLUG, SCENARIOS_BY_NAME, FactsReconciliationScenario
from .server_eval import PreparedCaseLaunch, docs_writer_launch
from .workspace import MaterializedCaseWorkspace

FACTS_BRIEF_CASES_DIR = Path(__file__).parent / "facts_brief_cases"
DOCS_URL_PREFIX = "https://posthog.com/docs/"
DOCS_FOLDERS = ("contents/docs",)

_facts_brief_adapter = TypeAdapter(FactsBrief)


class RecordedBriefDrift(Exception):
    pass


@frozen
class FactsBriefCase:
    scenario: FactsReconciliationScenario
    summary: str
    source_diff: str
    brief: FactsBrief
    expected_settled: Mapping[str, Any]


def load_facts_brief_case(path: Path) -> FactsBriefCase:
    recorded = json.loads(path.read_text(encoding="utf-8"))
    return FactsBriefCase(
        scenario=SCENARIOS_BY_NAME[recorded["scenario"]],
        summary=recorded["summary"],
        source_diff=recorded["source_diff"],
        brief=_facts_brief_adapter.validate_python(recorded["brief"]),
        expected_settled=recorded["expected_settled"],
    )


def require_recorded_inputs(case: FactsBriefCase, ws: MaterializedCaseWorkspace) -> None:
    if ws.source_diff_text != case.source_diff:
        raise RecordedBriefDrift(f"{case.scenario.name}: the workspace source diff differs from the recorded one")
    if ws.stage1_decision.triaged_facts != case.brief.triaged_facts:
        raise RecordedBriefDrift(
            f"{case.scenario.name}: Stage 1 triaged {ws.stage1_decision.triaged_facts}, "
            f"the brief records {case.brief.triaged_facts}"
        )


def build_brief_launch(case: FactsBriefCase, ws: MaterializedCaseWorkspace) -> PreparedCaseLaunch:
    require_recorded_inputs(case, ws)
    dedupe_id = f"knowledge_writer:facts_brief:{case.scenario.name}-{ws.run_tag}"
    request = facts_brief_request(
        case.brief,
        summary=case.summary,
        change_kind=case.scenario.change_kind,
        dedupe_id=dedupe_id,
        source_url=f"https://github.com/{ws.source_repo_slug}/commit/{ws.source_head_sha[:12]}",
        source_repository=ws.source_repo_slug,
        source_commit_sha=ws.source_head_sha,
        facts_base_sha=ws.facts_base_sha,
        docs_url_prefix=DOCS_URL_PREFIX,
        docs_folders=DOCS_FOLDERS,
    )
    derived = facts_launch.build_derived_launch_artifacts(
        facts_launch.DerivedLaunchConfig(
            product_slug=PRODUCT_SLUG,
            facts_repository=ws.register_repo_slug,
            facts_base_sha=ws.facts_base_sha,
            docs_repository=ws.docs_repo_slug,
            docs_base_sha=ws.docs_base_sha,
            source_repository=ws.source_repo_slug,
            source_commit_sha=ws.source_head_sha,
            dedupe_id=dedupe_id,
            run_id=ws.run_id,
            triaged_facts=case.brief.triaged_facts,
            facts_writes=False,
        )
    )
    routing = PageRouting(page_urls=request.suggested_page_urls)
    return docs_writer_launch(request, routing, derived, docs_base_sha=ws.docs_base_sha)
