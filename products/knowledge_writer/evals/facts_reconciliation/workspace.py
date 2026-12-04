"""Materializes 3-repo git workspaces, runs Stage 1 triage, and snapshots clean server copies."""

from __future__ import annotations

import os
import json
import uuid
import shutil
import hashlib
import tempfile
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import TypeAdapter

from posthog.dataclasses import frozen

from products.knowledge_writer.backend.facade.contracts import TriagedFactsState
from products.knowledge_writer.backend.logic.facts_launch import DerivedMergeDecision, run_independent_facts_judge
from products.knowledge_writer.facts_cli.codes import load_register
from products.knowledge_writer.facts_cli.mdx import split_mdx
from products.knowledge_writer.facts_cli.schema import CallerRole, CheckInput, FactsWorkspace, VerdictKind
from products.knowledge_writer.facts_cli.slicing import slice_symbol

from .fixtures import (
    BASE_DOCS_FILES,
    BASE_SOURCE_FILES,
    BASELINE_CLAIMS,
    BASELINE_FACTS,
    DOCS_REPO_KEY,
    DOCS_REPO_NAME,
    DOCS_ROOTS,
    PRODUCT_PREFIX,
    PRODUCT_SLUG,
    REPO_PREFIXES,
    SOURCE_REPO_KEY,
    SOURCE_REPO_NAME,
    BaselineClaimSpec,
    BaselineFactSpec,
    FactsReconciliationScenario,
)

_TRIAGED_ADAPTER = TypeAdapter(TriagedFactsState)
_GIT_KV = ("user.name=kw-eval", "user.email=kw-eval@posthog.local", "commit.gpgsign=false", "core.hooksPath=/dev/null")
_GIT_CFG = tuple(arg for kv in _GIT_KV for arg in ("-c", kv))
_DROP_GIT_ENV = frozenset({"GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"})
_ZERO_DOCSMAP_BUCKETS = ("prose-backed", "stale", "contradicted", "unverified", "unbound")
_EMPTY_FACT_FIELDS = ("port_kind", "port_dir", "port_key", "feature_flags")
_PIECE_DEFAULTS: Mapping[str, Any] = {
    "sections": [],
    "verdict": None,
    "crossFacts": [],
    "quote": None,
    "why": "",
    "group": None,
}


@frozen
class MaterializedCaseWorkspace:
    scenario: FactsReconciliationScenario
    root: Path
    run_tag: str
    run_id: str
    source_repo_slug: str
    docs_repo_slug: str
    register_repo_slug: str
    source_dir: Path
    docs_dir: Path
    register_dir: Path
    server_merged_dir: Path
    server_closed_dir: Path
    diff_path: Path
    source_diff_text: str
    grounding_diff_text: str
    source_base_sha: str
    source_head_sha: str
    docs_base_sha: str
    facts_base_sha: str
    stage1_decision: DerivedMergeDecision
    triaged_json: str
    baseline_facts: Mapping[str, dict[str, Any]]
    baseline_claims: Mapping[str, dict[str, Any]]

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _DROP_GIT_ENV}
    env.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    cmd = ["git", *_GIT_CFG, "-C", str(repo), *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", env=env).stdout.strip()


def _init_and_commit(repo: Path, files: Mapping[str, str], message: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    for rel, content in sorted(files.items()):
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    _git(repo, "remote", "add", "origin", ".")
    return _git(repo, "rev-parse", "HEAD")


def _build_fact_row(spec: BaselineFactSpec, idx: int, commit_sha: str) -> dict[str, Any]:
    sliced = slice_symbol(SOURCE_REPO_KEY, spec.path, BASE_SOURCE_FILES[spec.path], spec.symbol)
    if sliced is None or spec.quote not in sliced.text:
        raise ValueError(f"Baseline quote for {spec.code} not found in {spec.path}#{spec.symbol}")
    qhash = hashlib.sha256(spec.quote.encode("utf-8")).hexdigest()[:12]
    pin_obj = {"commit": commit_sha, "code_hash": sliced.md5, "own_runs": [[sliced.start_line, sliced.end_line]]}
    return {
        "product": PRODUCT_SLUG,
        "fact_idx": idx,
        "fact_code": spec.code,
        "leaf_key": f"f3:api:{SOURCE_REPO_KEY}:{spec.path}#{spec.symbol}:{spec.fact_type}:{qhash}",
        "def_id": f"{SOURCE_REPO_KEY}:{spec.path}#{spec.symbol}",
        "repo": SOURCE_REPO_KEY,
        "path": spec.path,
        "symbol": spec.symbol,
        "surface": "API",
        "section_key": spec.section_key,
        "fact_type": spec.fact_type,
        "claim": spec.claim,
        "quote": spec.quote,
        **dict.fromkeys(_EMPTY_FACT_FIELDS, ""),
        "feature_flags_json": "[]",
        "lines": f"{sliced.start_line}-{sliced.end_line}",
        "pin": f"{commit_sha}-{sliced.md5}",
        "pin_json": json.dumps(pin_obj, separators=(",", ":")),
    }


def _build_page_pieces(
    page_rel: str, text: str, claims_by_line: Mapping[int, BaselineClaimSpec]
) -> list[dict[str, Any]]:
    slug = page_rel.removeprefix("contents/docs/").removesuffix(".mdx")
    pieces: list[dict[str, Any]] = []
    matched_lines: set[int] = set()
    for idx, piece in enumerate(split_mdx(page_rel, text)):
        matched = claims_by_line.get(piece.start_line)
        if matched is not None:
            matched_lines.add(piece.start_line)
        state = "fresh" if matched is not None else "structural"
        pieces.append(
            {
                **_PIECE_DEFAULTS,
                "id": f"{slug}#p{idx}",
                "claimCodes": [matched.claim_id] if matched is not None else [],
                "kind": piece.kind,
                "lines": [piece.start_line, piece.end_line],
                "text": piece.text,
                "state": state,
                "outcome": state,
                "facts": list(matched.facts) if matched is not None else [],
                "headingPath": piece.heading_path,
            }
        )
    missing = sorted(set(claims_by_line) - matched_lines)
    if missing:
        raise ValueError(f"Baseline claims not anchored on {page_rel} lines {missing}")
    return pieces


def _build_docsmap(source_sha: str, docs_sha: str) -> dict[str, Any]:
    by_page: dict[str, dict[int, BaselineClaimSpec]] = {}
    for claim in BASELINE_CLAIMS:
        by_page.setdefault(claim.page, {})[claim.line] = claim
    pages: list[dict[str, Any]] = [
        {
            "page": f"/docs/{rel.removeprefix('contents/docs/').removesuffix('.mdx')}",
            "source": rel,
            "live": True,
            "groups": [],
            "pieces": _build_page_pieces(rel, text, by_page.get(rel, {})),
        }
        for rel, text in sorted(BASE_DOCS_FILES.items())
    ]
    structural = sum(len(p["pieces"]) for p in pages) - len(BASELINE_CLAIMS)
    totals = {"fresh": len(BASELINE_CLAIMS), "structural": structural, **dict.fromkeys(_ZERO_DOCSMAP_BUCKETS, 0)}
    return {
        "tool": PRODUCT_SLUG,
        "pins": {SOURCE_REPO_KEY: source_sha, DOCS_REPO_KEY: docs_sha},
        "totals": totals,
        "pages": pages,
        "findings": [],
    }


def _build_register_files(source_sha: str, docs_sha: str) -> dict[str, str]:
    rows = [_build_fact_row(spec, idx, source_sha) for idx, spec in enumerate(BASELINE_FACTS)]
    repos = {
        SOURCE_REPO_KEY: {"repo": SOURCE_REPO_NAME, "commit": source_sha},
        DOCS_REPO_KEY: {"repo": DOCS_REPO_NAME, "commit": docs_sha},
        "codeReferencedHash": source_sha,
    }
    tool = {
        "tool": {"code": PRODUCT_PREFIX, "name": "Endpoints"},
        "docs_path": "/docs/endpoints",
        "docs_roots": list(DOCS_ROOTS),
        "repo_prefixes": {k: list(v) for k, v in REPO_PREFIXES.items()},
        "excluded_patterns": ["**/tests/**", "**/__tests__/**", "**/migrations/**"],
        "chapters": ["ch-execution-performance"],
    }
    chapter = {
        "key": "ch-execution-performance",
        "code": "EP-2",
        "title": "Execute, cache, and protect endpoints",
        "sections": [
            {"key": "sec-freshness-caching", "code": "EP-2.2", "title": "Data freshness and caching", "refs": []},
            {"key": "sec-execution-logs-audit", "code": "EP-5.2", "title": "Execution logs", "refs": []},
        ],
    }
    codes = {
        "version": 3,
        "tool": PRODUCT_PREFIX,
        "surfaces": ["API", "UI", "MCP"],
        "live": {"EP-2": "ch-execution-performance", "EP-2.2": "sec-freshness-caching"},
        "titles": {"EP-2": "Execute, cache, and protect endpoints", "EP-2.2": "Data freshness and caching"},
        "slugs": {"EP-2": "execution-performance"},
        "leaves": {str(r["fact_code"]): str(r["leaf_key"]) for r in rows},
        "leafTitles": {str(r["fact_code"]): str(r["claim"]) for r in rows},
        "retired": [],
        "retiredLeaves": [],
    }
    return {
        "facts/repos.yml": yaml.safe_dump(repos, sort_keys=False),
        f"facts/outline/{PRODUCT_SLUG}/tool.yml": yaml.safe_dump(tool, sort_keys=False),
        f"facts/outline/{PRODUCT_SLUG}/ch-execution-performance.yml": yaml.safe_dump(chapter, sort_keys=False),
        f"facts/facts/{PRODUCT_SLUG}/api.jsonl": "\n".join(json.dumps(r) for r in rows) + "\n",
        f"facts/data/{PRODUCT_SLUG}.codes.yml": yaml.safe_dump(codes, sort_keys=False),
        f"facts/data/{PRODUCT_SLUG}.docsmap.json": json.dumps(_build_docsmap(source_sha, docs_sha), indent=2) + "\n",
        f"facts/data/{PRODUCT_SLUG}.reach.json": json.dumps(
            {"tool": PRODUCT_SLUG, "basis": "docsmap", "units": [], "files": []}, indent=2
        )
        + "\n",
    }


def _apply_source_updates(source_dir: Path, updates: Mapping[str, str | None]) -> tuple[str, str, str]:
    base_sha = _git(source_dir, "rev-parse", "HEAD")
    for rel, content in sorted(updates.items()):
        target = source_dir / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    _git(source_dir, "add", "-A")
    _git(source_dir, "commit", "-q", "--allow-empty", "-m", "apply scenario source change")
    head_sha = _git(source_dir, "rev-parse", "HEAD")
    diff_text = _git(source_dir, "diff", "--no-ext-diff", "--no-textconv", f"{base_sha}..{head_sha}") + "\n"
    sections = [diff_text, *(f"\n# Full file: {rel}\n{c}" for rel, c in sorted(updates.items()) if c is not None)]
    return head_sha, diff_text, "".join(sections)


def snapshot_register_state(facts_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    reg = load_register(facts_dir, PRODUCT_SLUG, include_codes=True, include_claims=True)
    facts_snap = {
        code: {"state": f.state.value, "summary": f.summary, "pins": [f"{p.repo}:{p.path}#{p.symbol}" for p in f.pins]}
        for code, f in sorted(reg.facts.items())
    }
    claims_snap = {
        cid: {"state": c.state.value, "page": c.page, "line": c.line, "text": c.text, "codes": list(c.codes)}
        for cid, c in sorted(reg.claims.items())
    }
    return facts_snap, claims_snap


def _clone_server_snapshot(root: Path, name: str, repos: Mapping[str, Path]) -> Path:
    dest = root / name
    for sub, src in repos.items():
        shutil.copytree(src, dest / sub)
    return dest


def materialize_case_workspace(
    scenario: FactsReconciliationScenario,
    *,
    root: Path | None = None,
    run_tag: str | None = None,
    run_id: str | None = None,
) -> MaterializedCaseWorkspace:
    tag = run_tag or uuid.uuid4().hex[:8]
    rid = run_id or f"run-{tag}"
    ws_root = root if root is not None else Path(tempfile.mkdtemp(prefix=f"kw-facts-eval-{scenario.name}-"))
    ws_root.mkdir(parents=True, exist_ok=True)
    src_dir, docs_dir, reg_dir = ws_root / "posthog", ws_root / "posthog.com", ws_root / "register"
    src_base = _init_and_commit(src_dir, BASE_SOURCE_FILES, "baseline endpoints source")
    docs_base = _init_and_commit(docs_dir, BASE_DOCS_FILES, "baseline endpoints docs")
    _init_and_commit(reg_dir, _build_register_files(src_base, docs_base), "baseline endpoints register")
    baseline_facts, baseline_claims = snapshot_register_state(reg_dir / "facts")

    src_head, diff_text, grounding_diff = _apply_source_updates(src_dir, scenario.source_updates)
    diff_path = ws_root / "facts-source.patch"
    diff_path.write_text(diff_text, encoding="utf-8")

    verdict_map = {cid: (v, r) for cid, v, r in scenario.stage1_verdicts}
    evaluator = (
        (lambda cid, _t: verdict_map.get(cid, (VerdictKind.CLEAR, "Claim unaffected."))) if verdict_map else None
    )
    judge_ws = FactsWorkspace(
        facts_dir=reg_dir / "facts",
        docs_dir=docs_dir,
        source_dirs={SOURCE_REPO_KEY: src_dir, DOCS_REPO_KEY: docs_dir},
        role=CallerRole.JUDGE,
    )
    decision = run_independent_facts_judge(
        workspace=judge_ws,
        check_input=CheckInput(product=PRODUCT_SLUG, repo=SOURCE_REPO_KEY, commit=src_head, diff_path=diff_path),
        claim_evaluator=evaluator,
    )
    _git(reg_dir, "add", "-A")
    if _git(reg_dir, "status", "--porcelain"):
        _git(reg_dir, "commit", "-q", "-m", "stage1 check and judge")
    facts_base = _git(reg_dir, "rev-parse", "HEAD")
    repo_dirs = {"posthog": src_dir, "posthog.com": docs_dir, "register": reg_dir}
    return MaterializedCaseWorkspace(
        scenario=scenario,
        root=ws_root,
        run_tag=tag,
        run_id=rid,
        source_repo_slug=f"kw-eval-{tag}/posthog",
        docs_repo_slug=f"kw-eval-{tag}/posthog.com",
        register_repo_slug=f"kw-eval-{tag}/register",
        source_dir=src_dir,
        docs_dir=docs_dir,
        register_dir=reg_dir,
        server_merged_dir=_clone_server_snapshot(ws_root, "server-clean-merged", repo_dirs),
        server_closed_dir=_clone_server_snapshot(ws_root, "server-clean-closed", repo_dirs),
        diff_path=diff_path,
        source_diff_text=diff_text,
        grounding_diff_text=grounding_diff,
        source_base_sha=src_base,
        source_head_sha=src_head,
        docs_base_sha=docs_base,
        facts_base_sha=facts_base,
        stage1_decision=decision,
        triaged_json=_TRIAGED_ADAPTER.dump_json(decision.triaged_facts).decode("utf-8"),
        baseline_facts=baseline_facts,
        baseline_claims=baseline_claims,
    )
