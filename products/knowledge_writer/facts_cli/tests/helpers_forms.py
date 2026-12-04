"""Workspace primitive types, git/patch helpers, register readers, and staged-form builders for `facts_cli` tests."""

from __future__ import annotations

import os
import json
import shlex
import shutil
import difflib
import hashlib
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from products.knowledge_writer.facts_cli.cli import run_cli
from products.knowledge_writer.facts_cli.rules import RULES
from products.knowledge_writer.facts_cli.schema import CliResult

PRODUCT = "sample-product"
OVERVIEW_PAGE = "contents/docs/sample-product/overview.mdx"
_GIT_FIXTURE_CONFIG = (
    "-c",
    "user.name=fixture",
    "-c",
    "user.email=fixture@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
)

# Genuinely new code that the base fixture does not contain.
LINKS_PATH = "products/sample_product/backend/links.py"
LINKS_SYMBOL = "resolve_trace_link"
LINKS_QUOTE = "def resolve_trace_link(span_id: str) -> str:"
LINKS_PY = 'def resolve_trace_link(span_id: str) -> str:\n    return f"/traces/{span_id}"\n'
LINKS_PIN = f"app:{LINKS_PATH}#{LINKS_SYMBOL}"

EXPORTS_PATH = "products/sample_product/backend/exports.py"
EXPORTS_SYMBOL = "export_batch_report"
EXPORTS_QUOTE = "def export_batch_report(team_id: int) -> str:"
EXPORTS_PY = 'def export_batch_report(team_id: int) -> str:\n    return f"report-{team_id}"\n'
EXPORTS_PIN = f"app:{EXPORTS_PATH}#{EXPORTS_SYMBOL}"

# The appended function's closing `}` line is the same text as the last line of `validate_batch`, so a
# net-new check has to match added lines by position inside the symbol, not by text.
COUNT_ITEMS_RS = "\npub fn count_batch_items(payload: &[u8]) -> usize {\n    payload.len()\n}\n"
COUNT_ITEMS_QUOTE = "payload.len()"

# A new function whose body line is, character for character, the last body line of the unchanged
# `validate_batch`. Only the position of the added line tells which symbol it belongs to.
REPEATED_LINE = "    !payload.is_empty() && !event_tag.is_empty()"
HAS_ITEMS_RS = f"\npub fn has_batch_items(payload: &[u8], event_tag: &str) -> bool {{\n{REPEATED_LINE}\n}}\n"


def code_md5(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def make_fact_row(
    *,
    product: str = "sample-product",
    fact_idx: int,
    fact_code: str,
    repo: str = "app",
    path: str,
    symbol: str,
    surface: str = "API",
    claim: str,
    quote: str,
    commit: str = "base0001",
    slice_text: str,
    start_line: int = 1,
    end_line: int = 1,
    section_key: str = "sec-limits",
    fact_type: str = "fact",
    feature_flags: tuple[str, ...] = (),
    port_kind: str = "",
    port_dir: str = "",
    port_key: str = "",
) -> dict[str, object]:
    surf_up = surface.upper()
    surf_low = surface.lower()
    md5_hex = code_md5(slice_text)
    quote_hash = hashlib.sha256(quote.encode("utf-8")).hexdigest()[:12]
    leaf_key = f"f3:{surf_low}:{repo}:{path}#{symbol}:{fact_type}:{quote_hash}"
    pin_obj = {"commit": commit, "code_hash": md5_hex, "own_runs": [[start_line, end_line]]}
    return {
        "product": product,
        "fact_idx": fact_idx,
        "fact_code": fact_code,
        "leaf_key": leaf_key,
        "def_id": f"{repo}:{path}#{symbol}",
        "repo": repo,
        "path": path,
        "symbol": symbol,
        "surface": surf_up,
        "section_key": section_key,
        "fact_type": fact_type,
        "claim": claim,
        "quote": quote,
        "port_kind": port_kind,
        "port_dir": port_dir,
        "port_key": port_key,
        "feature_flags": " ".join(feature_flags),
        "feature_flags_json": json.dumps(list(feature_flags)),
        "lines": f"{start_line}-{end_line}",
        "pin": f"{commit}-{md5_hex}",
        "pin_json": json.dumps(pin_obj, separators=(",", ":")),
    }


def make_piece(
    *,
    piece_id: str,
    claim_codes: list[str],
    line: int,
    end_line: int,
    text: str,
    state: str = "fresh",
    kind: str = "paragraph",
    sections: list[str] | None = None,
    facts: list[str] | None = None,
    cross_facts: list[str] | None = None,
    heading_path: str = "",
) -> dict[str, object]:
    return {
        "id": piece_id,
        "claimCodes": claim_codes,
        "sections": sections or [],
        "kind": kind,
        "lines": [line, end_line],
        "text": text,
        "state": state,
        "outcome": state,
        "verdict": None,
        "facts": facts or [],
        "crossFacts": cross_facts or [],
        "quote": None,
        "why": "",
        "group": None,
        "headingPath": heading_path,
    }


@dataclass(frozen=True, kw_only=True, slots=True)
class SampleWorkspace:
    root: Path
    facts_dir: Path
    docs_dir: Path
    source_dir: Path
    env: dict[str, str]

    def run(
        self,
        args: str | Sequence[str],
        *,
        role: str | None = None,
        run_id: str | None = None,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> CliResult:
        argv = shlex.split(args) if isinstance(args, str) else list(args)
        active_env = dict(self.env)
        if role is not None:
            active_env["FACTS_STAGE"] = role
        if run_id is not None:
            active_env["FACTS_RUN_ID"] = run_id
        if extra_env:
            active_env.update(extra_env)
        return run_cli(argv, stdin_text=stdin_text, env=active_env)

    def run_as(
        self,
        role: str,
        args: str | Sequence[str],
        *,
        run_id: str | None = None,
        stdin_text: str | None = None,
    ) -> CliResult:
        return self.run(args, role=role, run_id=run_id, stdin_text=stdin_text)

    def run_json(
        self,
        args: str | Sequence[str],
        *,
        role: str | None = None,
        run_id: str | None = None,
        stdin_text: str | None = None,
    ) -> dict[str, Any]:
        argv = shlex.split(args) if isinstance(args, str) else list(args)
        res = self.run(["--json", *argv], role=role, run_id=run_id, stdin_text=stdin_text)
        assert res.exit_code == 0, res.stderr
        assert res.stderr == ""
        return json.loads(res.stdout)


def refusal_token(rule_id: str) -> str:
    """The `<level>:<id>` token a refusal on this rule prints to stderr."""
    rule = RULES[rule_id]
    return f"{rule.level.value}:{rule.id}"


def assert_refused(result: CliResult, rule_id: str, *, exit_code: int = 1) -> None:
    token = refusal_token(rule_id)
    assert result.exit_code == exit_code, (result.exit_code, result.stdout, result.stderr)
    assert token in result.stderr, (token, result.stderr)


def skip_entry(rule_id: str, target: str) -> dict[str, str]:
    """An entry of `settle --merged` output `skipped`: the operation's broken rule token and its target."""
    return {"rule": refusal_token(rule_id), "target": target}


def run_server_entry(ws: SampleWorkspace, entry: str, run_id: str, form: Path) -> CliResult:
    """Hand a form to the server: `verify` before a pull request exists, or `settle --merged` after it merges."""
    if entry == "verify":
        return ws.run(["--json", "verify", run_id, "--staged", str(form)], role="server")
    return ws.run(["--json", "settle", run_id, "--pr", "9", "--merged", "--staged", str(form)], role="server")


def refused_at_verify_skipped_at_settle(
    ws: SampleWorkspace,
    entry: str,
    run_id: str,
    form: Path,
    rule_id: str,
    target: str,
    *,
    also_skipped: Sequence[dict[str, str]] = (),
) -> dict[str, Any] | None:
    """`verify` refuses the form on the rule. `settle --merged` still settles, skipping the operation that broke it."""
    res = run_server_entry(ws, entry, run_id, form)
    if entry == "verify":
        assert_refused(res, rule_id)
        return None
    assert res.exit_code == 0, res.stderr
    settled = json.loads(res.stdout)
    for expected in (skip_entry(rule_id, target), *also_skipped):
        assert expected in settled["skipped"], (expected, settled["skipped"])
    return settled


def add_docsmap_piece(
    ws: SampleWorkspace,
    claim_id: str | None,
    line: int,
    text: str,
    facts: list[str],
    *,
    state: str = "fresh",
) -> None:
    """Record a piece in the product's docsmap, as if the base already held it."""
    path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    docsmap = json.loads(path.read_text(encoding="utf-8"))
    page = next(p for p in docsmap["pages"] if p["source"] == OVERVIEW_PAGE)
    piece_suffix = claim_id.lower() if claim_id is not None else f"line-{line}"
    page["pieces"].append(
        make_piece(
            piece_id=f"sample-product/overview#{piece_suffix}",
            claim_codes=[claim_id] if claim_id is not None else [],
            line=line,
            end_line=line,
            text=text,
            state=state,
            facts=facts,
        )
    )
    path.write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")
    }
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    proc = subprocess.run(
        ["git", *_GIT_FIXTURE_CONFIG, "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    )
    return proc.stdout.strip()


def _init_docs_repo(docs_dir: Path) -> str:
    _git(docs_dir, "init", "-q")
    return git_commit_docs_dir(docs_dir, "docs base")


def git_commit_docs_dir(docs_dir: Path, message: str) -> str:
    _git(docs_dir, "add", "-A")
    _git(docs_dir, "commit", "-q", "--allow-empty", "-m", message)
    return _git(docs_dir, "rev-parse", "HEAD")


def git_commit_docs(ws: SampleWorkspace, message: str) -> str:
    """Commit the docs working tree without moving the run's docs base, as an agent in the sandbox could."""
    return git_commit_docs_dir(ws.docs_dir, message)


def advance_docs_base(ws: SampleWorkspace, message: str) -> SampleWorkspace:
    """Commit the docs working tree and return the workspace with its docs base moved to that commit."""
    return with_env(ws, {"FACTS_DOCS_BASE": git_commit_docs(ws, message)})


def without_env(ws: SampleWorkspace, *keys: str) -> SampleWorkspace:
    return replace(ws, env={k: v for k, v in ws.env.items() if k not in keys})


def with_env(ws: SampleWorkspace, env: Mapping[str, str]) -> SampleWorkspace:
    return replace(ws, env={**ws.env, **env})


def file_patch(rel_path: str, old_text: str | None, new_text: str | None) -> str:
    """Unified `git diff` text for one file. `None` on a side means the file does not exist there."""
    old_lines = (old_text or "").splitlines(keepends=True)
    new_lines = (new_text or "").splitlines(keepends=True)
    header = [f"diff --git a/{rel_path} b/{rel_path}\n"]
    if old_text is None:
        header.append("new file mode 100644\n")
    elif new_text is None:
        header.append("deleted file mode 100644\n")
    body = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile="/dev/null" if old_text is None else f"a/{rel_path}",
        tofile="/dev/null" if new_text is None else f"b/{rel_path}",
    )
    return "".join([*header, *body])


def change_source_file(ws: SampleWorkspace, rel_path: str, new_text: str | None) -> str:
    """Write (or delete, with `None`) a source file and return the patch for the change."""
    target = ws.source_dir / rel_path
    old_text = target.read_text(encoding="utf-8") if target.is_file() else None
    if new_text is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8")
    return file_patch(rel_path, old_text, new_text)


def add_source_file(ws: SampleWorkspace, rel_path: str, content: str) -> str:
    """Add a genuinely new source file and return the patch that adds it."""
    assert not (ws.source_dir / rel_path).exists(), rel_path
    return change_source_file(ws, rel_path, content)


def append_to_source_file(ws: SampleWorkspace, rel_path: str, addition: str) -> str:
    old_text = (ws.source_dir / rel_path).read_text(encoding="utf-8")
    return change_source_file(ws, rel_path, old_text + addition)


def write_patch(ws: SampleWorkspace, name: str, *patches: str) -> Path:
    patch_path = ws.root / name
    patch_path.write_text("".join(patches), encoding="utf-8")
    return patch_path


def given_new_code(
    ws: SampleWorkspace, *, name: str = "change.patch", extra_patches: Sequence[str] = ()
) -> SampleWorkspace:
    """Add `links.py` to the source, write the change's diff, and return the workspace with `FACTS_DIFF` set."""
    patch = add_source_file(ws, LINKS_PATH, LINKS_PY)
    return with_env(ws, {"FACTS_DIFF": str(write_patch(ws, name, *extra_patches, patch))})


def propose_args(
    pin: str = LINKS_PIN, quote: str = LINKS_QUOTE, summary: str = "Resolves span IDs to trace links."
) -> list[str]:
    return ["propose", "--surface", "api", "--summary", summary, "--pin", pin, "--quote", quote]


def append_docs(ws: SampleWorkspace, text: str, page: str = OVERVIEW_PAGE) -> int:
    """Append a paragraph after a blank line and return the line number of its first line."""
    page_path = ws.docs_dir / page
    old = page_path.read_text(encoding="utf-8")
    page_path.write_text(old + "\n" + text + "\n", encoding="utf-8")
    return len(old.splitlines()) + 2


def replace_docs_text(ws: SampleWorkspace, old: str, new: str, page: str = OVERVIEW_PAGE) -> None:
    page_path = ws.docs_dir / page
    text = page_path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    page_path.write_text(text.replace(old, new), encoding="utf-8")


def read_docsmap(ws: SampleWorkspace, product: str = PRODUCT) -> dict[str, Any]:
    return json.loads((ws.facts_dir / "data" / f"{product}.docsmap.json").read_text(encoding="utf-8"))


def docsmap_pieces(ws: SampleWorkspace, page: str = OVERVIEW_PAGE) -> list[dict[str, Any]]:
    for page_obj in read_docsmap(ws)["pages"]:
        if page_obj["source"] == page:
            return list(page_obj["pieces"])
    return []


def docsmap_piece_at(ws: SampleWorkspace, line: int, page: str = OVERVIEW_PAGE) -> dict[str, Any]:
    matches = [p for p in docsmap_pieces(ws, page) if p["lines"][0] <= line <= p["lines"][1]]
    assert len(matches) == 1, (line, matches)
    return matches[0]


def docsmap_piece_for_claim(ws: SampleWorkspace, claim_id: str, product: str = PRODUCT) -> dict[str, Any]:
    for page_obj in read_docsmap(ws, product)["pages"]:
        for piece in page_obj["pieces"]:
            if claim_id in piece.get("claimCodes", []):
                return piece
    raise AssertionError(f"no docsmap piece for {claim_id}")


def docsmap_piece_with_text(ws: SampleWorkspace, text: str, page: str = OVERVIEW_PAGE) -> dict[str, Any]:
    matches = [p for p in docsmap_pieces(ws, page) if p["text"] == text]
    assert len(matches) == 1, (text, matches)
    return matches[0]


def add_claim_fact(ws: SampleWorkspace, claim_id: str, code: str) -> None:
    """Make a claim in the docsmap cite one more fact."""
    path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    docsmap = json.loads(path.read_text(encoding="utf-8"))
    pieces = [p for page in docsmap["pages"] for p in page["pieces"] if claim_id in p["claimCodes"]]
    assert len(pieces) == 1, claim_id
    pieces[0]["facts"].append(code)
    path.write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")


def read_fact_rows(ws: SampleWorkspace, code: str | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for shard in sorted((ws.facts_dir / "facts" / PRODUCT).glob("*.jsonl")):
        for line in shard.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return [r for r in rows if code is None or r["fact_code"] == code]


def read_codes_file(ws: SampleWorkspace) -> dict[str, Any]:
    return yaml.safe_load((ws.facts_dir / "data" / f"{PRODUCT}.codes.yml").read_text(encoding="utf-8"))


def register_snapshot(ws: SampleWorkspace) -> dict[str, Any]:
    """Snapshot the register files excluding `settledRuns` so closed-run checks prove nothing else changed."""
    return {
        "repos": yaml.safe_load((ws.facts_dir / "repos.yml").read_text(encoding="utf-8")),
        "docsmap": read_docsmap(ws),
        "shards": {
            shard.name: [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
            for shard in sorted((ws.facts_dir / "facts" / PRODUCT).glob("*.jsonl"))
        },
        "codes": {k: v for k, v in read_codes_file(ws).items() if k != "settledRuns"},
    }


def clone_workspace(ws: SampleWorkspace, dest: Path) -> SampleWorkspace:
    """Copy a workspace into an independent server directory before any writer command runs."""
    shutil.copytree(ws.facts_dir.parent, dest / "register-repo")
    shutil.copytree(ws.docs_dir, dest / "docs")
    shutil.copytree(ws.source_dir, dest / "app")
    env = dict(ws.env)
    env["FACTS_REPO_DIR"] = str(dest / "register-repo")
    env["DOCS_REPO_DIR"] = str(dest / "docs")
    env["SOURCE_REPO_DIR"] = str(dest / "app")
    return SampleWorkspace(
        root=dest,
        facts_dir=dest / "register-repo" / "facts",
        docs_dir=dest / "docs",
        source_dir=dest / "app",
        env=env,
    )


def _sync_relative_paths(src_root: Path, dst_root: Path, rel_paths: Sequence[str]) -> None:
    for rel in rel_paths:
        src = src_root / rel
        dst = dst_root / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        elif dst.exists():
            dst.unlink()


def sync_merged_changes(
    sandbox: SampleWorkspace,
    server: SampleWorkspace,
    *,
    docs_pages: Sequence[str] = (OVERVIEW_PAGE,),
    source_paths: Sequence[str] = (),
) -> SampleWorkspace:
    """Carry merged docs pages, source changes, and `FACTS_DIFF` from a writer sandbox onto a clean server workspace."""
    _sync_relative_paths(sandbox.docs_dir, server.docs_dir, docs_pages)
    _sync_relative_paths(sandbox.source_dir, server.source_dir, source_paths)
    if "FACTS_DIFF" in sandbox.env and "FACTS_DIFF" not in server.env:
        return with_env(server, {"FACTS_DIFF": sandbox.env["FACTS_DIFF"]})
    return server


def set_fact_port(ws: SampleWorkspace, code: str, *, kind: str, direction: str, key: str) -> None:
    """Attach a port declaration to an existing fact's rows in its JSONL shard."""
    for shard in sorted((ws.facts_dir / "facts" / PRODUCT).glob("*.jsonl")):
        rows = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
        updated = False
        for row in rows:
            if row["fact_code"] == code:
                row.update({"port_kind": kind, "port_dir": direction, "port_key": key})
                updated = True
        if updated:
            shard.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            return
    raise AssertionError(f"fact {code} not found")


def add_second_pin(
    ws: SampleWorkspace,
    code: str,
    *,
    path: str,
    symbol: str,
    quote: str,
    slice_text: str,
    first: bool = False,
) -> None:
    """Give a fact a second pin. With `first=True` the new pin is listed before the existing one."""
    for shard in sorted((ws.facts_dir / "facts" / PRODUCT).glob("*.jsonl")):
        rows = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
        idx = next((i for i, r in enumerate(rows) if r["fact_code"] == code), None)
        if idx is None:
            continue
        base = rows[idx]
        new_row = make_fact_row(
            fact_idx=max(int(r["fact_idx"]) for r in rows) + 1,
            fact_code=code,
            repo=str(base["repo"]),
            path=path,
            symbol=symbol,
            surface=str(base["surface"]),
            claim=str(base["claim"]),
            quote=quote,
            slice_text=slice_text,
            start_line=1,
            end_line=len(slice_text.splitlines()),
            section_key=str(base["section_key"]),
            fact_type=str(base["fact_type"]),
        )
        rows.insert(idx if first else idx + 1, new_row)
        shard.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return
    raise AssertionError(f"fact {code} not found")


def pin_dict(
    *, path: str, symbol: str, quote: str, text: str, repo: str = "app", commit: str = "base0001"
) -> dict[str, object]:
    """A pin in the staged form's JSON shape, hashed from `text` (the symbol's whole body)."""
    return {
        "repo": repo,
        "path": path,
        "symbol": symbol,
        "commit": commit,
        "md5": code_md5(text),
        "quote": quote,
        "startLine": 1,
        "endLine": len(text.splitlines()),
    }


def exception(rule: str, target: str, why: str) -> dict[str, str]:
    """A writer's exception to one policy rule, in the JSON shape of the form and of command output."""
    return {"rule": rule, "target": target, "why": why}


def contest(ws: SampleWorkspace, rule: str, target: str, why: str, *, run_id: str = "run-1") -> dict[str, Any]:
    return ws.run_json(["contest", rule, "--target", target, "--why", why], role="writer", run_id=run_id)


def write_staged_form(
    path: Path,
    *,
    run_id: str,
    proposed: Iterable[Mapping[str, object]] = (),
    updating: Iterable[Mapping[str, object]] = (),
    retired: Iterable[Mapping[str, object]] = (),
    bindings: Iterable[Mapping[str, object]] = (),
    contradicted_claims: Iterable[str] = (),
    removed_claims: Iterable[Mapping[str, object]] = (),
    verified_quotes: Iterable[Mapping[str, object]] | None = None,
    files: Iterable[Mapping[str, object]] = (),
    exceptions: Iterable[Mapping[str, object]] = (),
    source_commit_sha: str | None = None,
) -> Path:
    """Write a hand-made staged change form, as an agent could forge it, in the shape `export` writes.

    `verified_quotes` defaults to the quotes in the pins; pass it to make the form's own quote list disagree with them.
    """
    proposed_l: list[dict[str, Any]] = [dict(p) for p in proposed]
    updating_l: list[dict[str, Any]] = [dict(u) for u in updating]
    retired_l: list[dict[str, Any]] = [dict(r) for r in retired]
    if verified_quotes is not None:
        quotes = [dict(q) for q in verified_quotes]
    else:
        quotes = []
        for item in (*proposed_l, *updating_l):
            pins = item.get("pins")
            if isinstance(pins, list):
                for pin in pins:
                    if isinstance(pin, Mapping):
                        quotes.append(
                            {"code": item["code"], "repo": pin["repo"], "path": pin["path"], "quote": pin["quote"]}
                        )
    payload = {
        "version": 1,
        "product": PRODUCT,
        "run_id": run_id,
        "base_sha": "",
        "source_repository": "acme/app",
        "source_commit_sha": source_commit_sha,
        "branch_outcome": "facts_and_docs",
        "summary": {
            "bumped_pins": 0,
            "updated_facts": [u["code"] for u in updating_l],
            "retired_facts": [r["code"] for r in retired_l],
            "minted_facts": [p["code"] for p in proposed_l],
        },
        "verified_quotes": quotes,
        "staged": {
            "proposed": proposed_l,
            "updating": updating_l,
            "retired": retired_l,
            "bindings": [dict(b) for b in bindings],
            "contradicted_claims": list(contradicted_claims),
            "removed_claims": [dict(r) for r in removed_claims],
            "exceptions": [dict(e) for e in exceptions],
        },
        "files": [dict(f) for f in files],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path
