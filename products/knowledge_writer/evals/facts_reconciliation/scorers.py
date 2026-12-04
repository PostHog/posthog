"""Deterministic scorers for the Knowledge Writer `facts` reconciliation eval suite."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import Field

from products.posthog_ai.eval_harness.config import AgentArtifacts
from products.posthog_ai.eval_harness.scorers.contract import Score, Scorer

from .fixtures import FactsReconciliationScenario

SCORER_VERSION = "1"

VERIFY_KEY = "facts_verify_passed"
SETTLE_KEY = "facts_settle_passed"
TOOLS_KEY = "required_facts_tools_invoked"
STATE_KEY = "settled_state_accurate"


class FactsReconciliationArtifacts(AgentArtifacts):
    scenario: str = ""
    mode: str = "facts_and_docs"
    run_id: str = ""
    task_id: str | None = None
    task_run_id: str | None = None
    model: str | None = None
    runtime_adapter: str | None = None
    reasoning_effort: str | None = None
    requested_service_tier: str | None = None
    error_type: str | None = None
    verify_ok: bool = False
    verify_error: str | None = None
    publication_check_ok: bool = False
    publication_refusal: str | None = None
    branch_outcome: str | None = None
    settle_merged_ok: bool = False
    settle_closed_ok: bool = False
    settle_error: str | None = None
    settle_skipped_count: int = 0
    bindings_count: int = 0
    removed_claims_count: int = 0
    docs_files_changed: list[str] = Field(default_factory=list)
    invoked_facts_tools: list[str] = Field(default_factory=list)
    granted_exceptions: list[list[str]] = Field(default_factory=list)
    proposed_codes: list[str] = Field(default_factory=list)
    updated_codes: list[str] = Field(default_factory=list)
    retired_codes: list[str] = Field(default_factory=list)
    source_diff: str = ""
    baseline_facts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    baseline_claims: dict[str, dict[str, Any]] = Field(default_factory=dict)
    settled_facts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    settled_claims: dict[str, dict[str, Any]] = Field(default_factory=dict)
    fact_diffs: list[dict[str, Any]] = Field(default_factory=list)
    claim_diffs: list[dict[str, Any]] = Field(default_factory=list)
    tool_trace: list[dict[str, Any]] = Field(default_factory=list)


def scenario_expected(scenario: FactsReconciliationScenario) -> dict[str, Any]:
    exp = scenario.expected
    return {
        VERIFY_KEY: {"require_publication_check": True},
        SETTLE_KEY: {"require_zero_skipped": True},
        TOOLS_KEY: {"required_tools": list(exp.required_tools)},
        STATE_KEY: {
            "branch_outcome": exp.branch_outcome,
            "proposed_count": exp.proposed_count,
            "updated_facts": list(exp.updated_facts),
            "retired_facts": list(exp.retired_facts),
            "unchanged_summary_facts": list(exp.unchanged_summary_facts),
            "fresh_claims": list(exp.fresh_claims),
            "removed_claims": list(exp.removed_claims),
            "stale_claims": list(exp.stale_claims),
            "min_new_fresh_claims": exp.min_new_fresh_claims,
            "required_exceptions": [list(pair) for pair in exp.required_exceptions],
            "min_docs_files_changed": exp.min_docs_files_changed,
            "max_docs_files_changed": exp.max_docs_files_changed,
        },
    }


class _FactsScorer(Scorer):
    key: str

    def _name(self) -> str:
        return self.key

    def _spec(self, expected: Any) -> dict[str, Any] | None:
        spec = expected.get(self.key) if isinstance(expected, Mapping) else None
        return dict(spec) if isinstance(spec, Mapping) else None

    def _score(self, value: float | None, reason: str, extra: Mapping[str, Any] | None = None) -> Score:
        meta: dict[str, Any] = {"reason": reason, "scorer_version": SCORER_VERSION}
        if extra:
            meta.update(extra)
        return Score(name=self._name(), score=value, metadata=meta)


class FactsVerifyPassed(_FactsScorer):
    """1 when zero-trust server `facts verify`, `guard_facts_change`, and `publication_check` all pass."""

    key = VERIFY_KEY

    def _run_eval_sync(self, output: dict[str, Any] | None, expected: Any = None, **kwargs: Any) -> Score:
        if self._spec(expected) is None:
            return self._score(None, "no verify expectation")
        out = output or {}
        ok = bool(out.get("verify_ok")) and bool(out.get("publication_check_ok"))
        reason = "server verify and publication check passed" if ok else str(out.get("verify_error") or "verify failed")
        return self._score(1.0 if ok else 0.0, reason, {"verify_error": out.get("verify_error")})


class FactsSettlePassed(_FactsScorer):
    """1 when zero-trust server `settle --merged` (0 skipped) and `settle --closed` (register unchanged) both pass."""

    key = SETTLE_KEY

    def _run_eval_sync(self, output: dict[str, Any] | None, expected: Any = None, **kwargs: Any) -> Score:
        if self._spec(expected) is None:
            return self._score(None, "no settle expectation")
        out = output or {}
        merged_ok = bool(out.get("settle_merged_ok"))
        closed_ok = bool(out.get("settle_closed_ok"))
        skipped = int(out.get("settle_skipped_count") or 0)
        ok = merged_ok and closed_ok and skipped == 0
        reason = (
            "settle --merged and --closed passed cleanly"
            if ok
            else f"merged_ok={merged_ok}, closed_ok={closed_ok}, skipped={skipped}, err={out.get('settle_error')}"
        )
        return self._score(1.0 if ok else 0.0, reason, {"settle_skipped_count": skipped})


class RequiredFactsToolsInvoked(_FactsScorer):
    """1 when every required `facts <subcmd>` tool for the scenario was observed in the session log."""

    key = TOOLS_KEY

    def _run_eval_sync(self, output: dict[str, Any] | None, expected: Any = None, **kwargs: Any) -> Score:
        spec = self._spec(expected)
        if spec is None:
            return self._score(None, "no required_tools expectation")
        required = list(spec.get("required_tools") or [])
        invoked = set((output or {}).get("invoked_facts_tools") or [])
        missing = [tool for tool in required if tool not in invoked]
        ok = not missing
        reason = "all required facts tools invoked" if ok else f"missing facts tools: {missing}"
        return self._score(1.0 if ok else 0.0, reason, {"invoked": sorted(invoked), "missing": missing})


def _check_fact_expectations(out: Mapping[str, Any], spec: Mapping[str, Any], failures: list[str]) -> None:
    settled_facts = out.get("settled_facts") or {}
    baseline_facts = out.get("baseline_facts") or {}
    proposed = list(out.get("proposed_codes") or [])
    if len(proposed) != int(spec.get("proposed_count") or 0):
        failures.append(f"proposed_count={len(proposed)} expected {spec.get('proposed_count')}")
    for code in spec.get("updated_facts") or []:
        if code not in (out.get("updated_codes") or []) or (settled_facts.get(code) or {}).get("state") != "fresh":
            failures.append(f"fact {code} not settled updated->fresh")
    for code in spec.get("retired_facts") or []:
        if code not in (out.get("retired_codes") or []) or code in settled_facts:
            failures.append(f"fact {code} not retired")
    for code in spec.get("unchanged_summary_facts") or []:
        if (settled_facts.get(code) or {}).get("summary") != (baseline_facts.get(code) or {}).get("summary"):
            failures.append(f"fact {code} summary changed unexpectedly")


def _check_claim_expectations(out: Mapping[str, Any], spec: Mapping[str, Any], failures: list[str]) -> None:
    settled_claims = out.get("settled_claims") or {}
    baseline_claims = out.get("baseline_claims") or {}
    for cid in spec.get("fresh_claims") or []:
        if (settled_claims.get(cid) or {}).get("state") != "fresh":
            failures.append(f"claim {cid} not fresh")
    for cid in spec.get("removed_claims") or []:
        if cid in settled_claims:
            failures.append(f"claim {cid} not removed")
    for cid in spec.get("stale_claims") or []:
        if (settled_claims.get(cid) or {}).get("state") != "stale":
            failures.append(f"claim {cid} not left stale")
    new_fresh = [
        cid for cid, data in settled_claims.items() if cid not in baseline_claims and data.get("state") == "fresh"
    ]
    min_new = int(spec.get("min_new_fresh_claims") or 0)
    if len(new_fresh) < min_new:
        failures.append(f"new_fresh_claims={len(new_fresh)} < {min_new}")


def _check_outcome_and_docs(out: Mapping[str, Any], spec: Mapping[str, Any], failures: list[str]) -> None:
    expected_outcome = spec.get("branch_outcome")
    actual_outcome = out.get("branch_outcome")
    if actual_outcome != expected_outcome:
        failures.append(f"branch_outcome={actual_outcome!r} expected {expected_outcome!r}")
    docs_changed = len(out.get("docs_files_changed") or [])
    min_docs = int(spec.get("min_docs_files_changed") or 0)
    max_docs = 0 if expected_outcome == "facts_only" else spec.get("max_docs_files_changed")
    if docs_changed < min_docs:
        failures.append(f"docs_files_changed={docs_changed} < {min_docs}")
    if max_docs is not None and docs_changed > int(max_docs):
        failures.append(f"docs_files_changed={docs_changed} > {max_docs}")
    if expected_outcome == "facts_only" and int(out.get("bindings_count") or 0) != 0:
        failures.append(f"facts_only run recorded bindings_count={out.get('bindings_count')}")
    granted = {(str(pair[0]).removeprefix("should:"), str(pair[1])) for pair in (out.get("granted_exceptions") or [])}
    for req in spec.get("required_exceptions") or []:
        norm_req = (str(req[0]).removeprefix("should:"), str(req[1]))
        if norm_req not in granted:
            failures.append(f"missing exception {norm_req}")


class SettledStateAccurate(_FactsScorer):
    """1 when settled facts, claims, exceptions, docs diff count, and branch_outcome match expectations."""

    key = STATE_KEY

    def _run_eval_sync(self, output: dict[str, Any] | None, expected: Any = None, **kwargs: Any) -> Score:
        spec = self._spec(expected)
        if spec is None:
            return self._score(None, "no settled_state expectation")
        out = output or {}
        if not out.get("settle_merged_ok"):
            return self._score(0.0, "settlement did not succeed")
        failures: list[str] = []
        _check_outcome_and_docs(out, spec, failures)
        _check_fact_expectations(out, spec, failures)
        _check_claim_expectations(out, spec, failures)
        ok = not failures
        return self._score(
            1.0 if ok else 0.0,
            "settled register and docs state match expectations" if ok else "; ".join(failures),
            {"failures": failures},
        )


FACTS_RECONCILIATION_SCORERS: tuple[type[_FactsScorer], ...] = (
    FactsVerifyPassed,
    FactsSettlePassed,
    RequiredFactsToolsInvoked,
    SettledStateAccurate,
)
