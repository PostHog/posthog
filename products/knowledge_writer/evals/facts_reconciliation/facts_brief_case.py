from __future__ import annotations

import json
import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from posthog.dataclasses import frozen

from products.knowledge_writer.backend.facade.contracts import DocsRequest
from products.knowledge_writer.backend.facade.enums import DocsRequestSource
from products.knowledge_writer.backend.logic import facts_launch
from products.knowledge_writer.backend.logic.routing import PageRouting
from products.tasks.backend.facade.contracts import SandboxRunExecutionState
from products.tasks.backend.facade.sandbox import sandbox_repo_path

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


def build_no_facts_launch(case: FactsBriefCase, ws: MaterializedCaseWorkspace) -> PreparedCaseLaunch:
    require_recorded_inputs(case, ws)
    brief_request = _brief_request(case, ws)
    request = dataclasses.replace(
        brief_request,
        source=DocsRequestSource.REPO_MERGE,
        evidence=case.summary,
        dedupe_id=f"knowledge_writer:repo_merge:{case.scenario.name}-{ws.run_tag}",
    )
    with_facts = _register_reader_artifacts(case, ws, request.dedupe_id)
    without_register = tuple(spec for spec in with_facts.clone_specs if spec.repository != ws.register_repo_slug)
    derived = facts_launch.DerivedLaunchArtifacts(
        internal_sandbox_env={
            "DOCS_REPO_DIR": sandbox_repo_path(ws.docs_repo_slug),
            "SOURCE_REPO_DIR": sandbox_repo_path(ws.source_repo_slug),
        },
        clone_specs=without_register,
        extra_run_state=SandboxRunExecutionState(
            internal_sandbox_env={},
            repository_clone_specs=without_register,
            overlap_clone_boot_enabled=False,
            fail_on_any_clone_failure=True,
        ).to_state_entries(),
        state_entries={},
        prompt_section="",
    )
    routing = PageRouting(page_urls=request.suggested_page_urls)
    return docs_writer_launch(request, routing, derived, docs_base_sha=ws.docs_base_sha)


def build_brief_launch(case: FactsBriefCase, ws: MaterializedCaseWorkspace) -> PreparedCaseLaunch:
    require_recorded_inputs(case, ws)
    request = _brief_request(case, ws)
    derived = _register_reader_artifacts(case, ws, request.dedupe_id)
    routing = PageRouting(page_urls=request.suggested_page_urls)
    return docs_writer_launch(request, routing, derived, docs_base_sha=ws.docs_base_sha)


def _brief_request(case: FactsBriefCase, ws: MaterializedCaseWorkspace) -> DocsRequest:
    return facts_brief_request(
        case.brief,
        summary=case.summary,
        change_kind=case.scenario.change_kind,
        dedupe_id=f"knowledge_writer:facts_brief:{case.scenario.name}-{ws.run_tag}",
        source_url=f"https://github.com/{ws.source_repo_slug}/commit/{ws.source_head_sha[:12]}",
        source_repository=ws.source_repo_slug,
        source_commit_sha=ws.source_head_sha,
        facts_base_sha=ws.facts_base_sha,
        docs_url_prefix=DOCS_URL_PREFIX,
        docs_folders=DOCS_FOLDERS,
    )


def _register_reader_artifacts(
    case: FactsBriefCase, ws: MaterializedCaseWorkspace, dedupe_id: str
) -> facts_launch.DerivedLaunchArtifacts:
    return facts_launch.build_derived_launch_artifacts(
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
