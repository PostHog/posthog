"""ACP tool-trace parsing and readable Markdown reporting for Knowledge Writer `facts` evals.

python -m products.knowledge_writer.evals.facts_reconciliation.report <artifacts.json> [--raw-log <raw_log.jsonl>]
"""

from __future__ import annotations

import re
import sys
import json
import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from products.posthog_ai.eval_harness.acp_log import parse_log

_KNOWN_FACTS_SUBCMDS = frozenset(
    "query impact propose edit retire bind contest export check judge groom verify settle".split()
)
_FACTS_CMD_RE = re.compile(
    r"(?:^|[;&|(\n\s])(?:/opt/posthog/scripts/)?facts"
    r"(?:\s+(?:--[a-z-]+(?:=\S+)?|-h))*\s+([a-z][a-z0-9_-]*)\b"
)
_ATT_PATH_RE = re.compile(r"/tmp/workspace/\.posthog/attachments/[0-9a-f-]+/[0-9a-f-]+/([^\s'\"`]+)")
_REPO_PATH_RE = re.compile(r"/tmp/workspace/repos/kw-eval-[^/\s'\"`]+/(posthog\.com|posthog|register|context-mill)")
_SAFE_DIR_PREFIX_RE = re.compile(
    r"export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe\.directory GIT_CONFIG_VALUE_0='\*';\s*"
)
_CMD_KEYS = ("command", "cmd", "script")
_KEY_TOOLS = frozenset({"Edit", "Write", "upload_artifact"})


def _command_string(tool_name: str, tool_input: Mapping[str, Any]) -> str:
    for key in _CMD_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list):
            return " ".join(str(part) for part in val)
    if tool_name == "Edit" and (fp := tool_input.get("file_path")):
        return f"edit {fp}"
    if tool_name.endswith("upload_artifact"):
        return f"upload_artifact {tool_input.get('name', '')} <- {tool_input.get('path', '')}".strip()
    if tool_name.endswith("task_summary_update"):
        return str(tool_input.get("summary") or "")
    return ""


def _unwrap_output_text(raw: str) -> str:
    text = raw.strip()
    if not text.startswith("{"):
        return text
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(parsed, dict):
        if isinstance(parsed.get("stdout"), str):
            stderr = str(parsed.get("stderr") or "").strip()
            stdout = parsed["stdout"].strip()
            return f"{stdout}\n{stderr}".strip() if stderr else stdout
        content = parsed.get("content")
        if isinstance(content, list):
            parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("text")]
            if parts:
                return "\n".join(parts).strip()
    return text


def _tool_result_map(generations: list[Any], trailing: list[dict[str, Any]]) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}
    for msg in [*(msg for gen in generations for msg in gen.input_messages), *trailing]:
        if not isinstance((content := msg.get("content")), list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and (tid := str(block.get("tool_use_id") or ""))
            ):
                unwrapped = _unwrap_output_text(str(block.get("content") or ""))
                results[tid] = (bool(block.get("is_error")), unwrapped[:1200])
    return results


def parse_facts_tool_trace(raw_log: str) -> tuple[list[dict[str, Any]], list[str]]:
    parsed = parse_log(raw_log)
    result_map = _tool_result_map(parsed.generations, parsed.trailing_messages)
    trace: list[dict[str, Any]] = []
    invoked: list[str] = []
    for turn_idx, gen in enumerate(parsed.generations, start=1):
        for block in gen.output_content:
            if block.get("type") != "tool_use":
                continue
            tool_name = str(block.get("name") or "unknown")
            raw_in = block.get("input")
            in_map = raw_in if isinstance(raw_in, Mapping) else {}
            cmd = _command_string(tool_name, in_map)
            subcmds = [m for m in _FACTS_CMD_RE.findall(cmd) if m in _KNOWN_FACTS_SUBCMDS]
            invoked.extend(subcmds)
            is_err, preview = result_map.get(str(block.get("id") or ""), (False, ""))
            entry: dict[str, Any] = {
                "turn": turn_idx,
                "tool": tool_name,
                "command": cmd[:2000],
                "facts_subcommands": subcmds,
                "is_error": is_err,
                "output_preview": preview,
            }
            if tool_name == "Edit" and in_map.get("file_path"):
                entry["edit"] = {
                    "file_path": str(in_map.get("file_path")),
                    "old_string": str(in_map.get("old_string") or ""),
                    "new_string": str(in_map.get("new_string") or ""),
                }
            trace.append(entry)
    return trace, list(dict.fromkeys(invoked))


def _shorten_paths(text: str) -> str:
    def _repo_sub(match: re.Match[str]) -> str:
        mapping = {"posthog.com": "$DOCS", "posthog": "$SRC", "register": "$FACTS", "context-mill": "$FACTS"}
        return mapping.get(match.group(1), match.group(0))

    short = _ATT_PATH_RE.sub(r"$ATT/\1", text)
    short = _REPO_PATH_RE.sub(_repo_sub, short)
    return _SAFE_DIR_PREFIX_RE.sub("", short)


def _display_tool_name(tool: str) -> str:
    if tool.startswith("mcp__"):
        parts = tool.split("__", 2)
        return parts[2] if len(parts) == 3 else tool
    return tool


def _escape_cell(value: Any) -> str:
    return str(value or "").replace("|", "\\|").replace("\n", " ").strip()


def _format_codes(codes: Sequence[str] | None) -> str:
    items = [f"`{c}`" for c in (codes or [])]
    return ", ".join(items) if items else "-"


def _status_badge(ok: Any) -> str:
    return "PASS" if ok is True else ("FAIL" if ok is False else "-")


def _render_header(art: Mapping[str, Any]) -> list[str]:
    scenario = art.get("scenario") or "unknown"
    mode = art.get("mode") or art.get("branch_outcome") or ""
    model = art.get("model") or "-"
    duration = art.get("duration_seconds")
    dur_str = f"{float(duration):.1f}s" if isinstance(duration, (int, float)) else "-"
    tools = _format_codes(art.get("invoked_facts_tools") or [])
    gates_ok = all(
        art.get(k) is True for k in ("verify_ok", "settle_merged_ok", "settle_closed_ok") if art.get(k) is not None
    )
    return [
        f"# Knowledge Writer facts eval: `{scenario}`",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| **Mode** | `{mode}` |",
        f"| **Model** | `{model}` |",
        f"| **Duration** | `{dur_str}` |",
        f"| **`facts` tools invoked** | {tools} |",
        f"| **Server gates** | **{'ALL PASS' if gates_ok else 'CHECK GATES'}** |",
    ]


def _render_inputs(art: Mapping[str, Any]) -> list[str]:
    lines = [
        "",
        "## Inputs",
        "",
        "### Source code diff",
        "",
        "```diff",
        str(art.get("source_diff") or "").rstrip(),
        "```",
    ]
    lines.extend(["", "### Baseline facts", "", "| Code | State | Pin | Summary |", "| --- | --- | --- | --- |"])
    for code, fact in sorted((art.get("baseline_facts") or {}).items()):
        pins = ", ".join(f"`{p.split(':', 1)[-1]}`" for p in (fact.get("pins") or []))
        lines.append(f"| `{code}` | `{fact.get('state')}` | {pins or '-'} | {_escape_cell(fact.get('summary'))} |")
    lines.extend(
        ["", "### Baseline docs claims", "", "| Claim | Location | Linked facts | Text |", "| --- | --- | --- | --- |"]
    )
    for cid, claim in sorted((art.get("baseline_claims") or {}).items()):
        loc = f"`{claim.get('page')}:{claim.get('line')}`"
        lines.append(f"| `{cid}` | {loc} | {_format_codes(claim.get('codes'))} | {_escape_cell(claim.get('text'))} |")
    return lines


def _format_shell_block(cmd: str) -> str:
    cleaned = _shorten_paths(cmd).strip()
    parts = [seg.strip() for seg in re.split(r";\s+(?![^'\"]*['\"])|\n", cleaned) if seg.strip()]
    formatted: list[str] = []
    for part in parts:
        if part.startswith("facts ") and len(part) > 100:
            part = re.sub(
                r"\s+(--(?:surface|summary|pin|quote|codes|why|diff|out|line|reason|flag)\b)", r" \\\n  \1", part
            )
        formatted.append(part)
    return "\n".join(formatted)


def _summarize_call(entry: Mapping[str, Any]) -> str:
    tool = str(entry.get("tool") or "unknown")
    subcmds = entry.get("facts_subcommands") or []
    if subcmds:
        return " ".join(f"`facts {s}`" for s in dict.fromkeys(subcmds))
    if tool == "Edit":
        edit = entry.get("edit") or {}
        path = _shorten_paths(str(edit.get("file_path") or entry.get("command") or ""))
        return f"Edit `{_escape_cell(path)}`"
    if tool.endswith("upload_artifact"):
        return f"`{_escape_cell(_shorten_paths(str(entry.get('command') or 'upload_artifact')))}`"
    if tool.endswith("task_summary_update"):
        return "Save task summary"
    cmd = _escape_cell(_shorten_paths(str(entry.get("command") or "")))
    return f"`{cmd[:78]}{'...' if len(cmd) > 78 else ''}`"


def _render_edit_diff(entry: Mapping[str, Any]) -> list[str]:
    edit = entry.get("edit")
    if not isinstance(edit, Mapping):
        return []
    old_lines = str(edit.get("old_string") or "").splitlines()
    new_lines = str(edit.get("new_string") or "").splitlines()
    diff_lines = [*(f"-{line}" for line in old_lines), *(f"+{line}" for line in new_lines)]
    path = _shorten_paths(str(edit.get("file_path") or ""))
    return [f"**File:** `{path}`", "", "```diff", *diff_lines, "```"]


def _render_call_detail(idx: int, entry: Mapping[str, Any]) -> list[str]:
    tool = str(entry.get("tool") or "unknown")
    display_tool = _display_tool_name(tool)
    turn = entry.get("turn")
    subcmds = entry.get("facts_subcommands") or []
    badge = f" · **{' + '.join(f'`facts {s}`' for s in dict.fromkeys(subcmds))}**" if subcmds else ""
    err = " · `ERROR`" if entry.get("is_error") else ""
    lines = [f"#### Step {idx} (Turn {turn}) · `{display_tool}`{badge}{err}", ""]
    if tool == "Edit" and entry.get("edit"):
        lines.extend(_render_edit_diff(entry))
    elif cmd := str(entry.get("command") or "").strip():
        if tool == "Bash":
            lines.extend(["```bash", _format_shell_block(cmd), "```"])
        else:
            lines.extend(["```text", _shorten_paths(cmd), "```"])
    out = _unwrap_output_text(str(entry.get("output_preview") or ""))
    if out and tool != "Edit":
        short_out = _shorten_paths(out)
        lang = "json" if short_out.startswith(("{", "[")) else "text"
        lines.extend(["", "<details><summary>Output</summary>", "", f"```{lang}", short_out[:900], "```", "</details>"])
    lines.append("")
    return lines


def _render_tool_trace(trace: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "",
        "## Turn-by-turn tool calls",
        "",
        (
            "> Path shorthand: `$DOCS` = docs repo, `$SRC` = source repo,"
            " `$FACTS` = facts register, `$ATT/<file>` = task attachment."
        ),
        "",
    ]
    if not trace:
        return [*lines, "_No tool calls recorded._"]
    lines.extend(["| # | Turn | Tool | Action |", "| --- | --- | --- | --- |"])
    for idx, entry in enumerate(trace, start=1):
        display_tool = _display_tool_name(str(entry.get("tool") or "unknown"))
        lines.append(f"| {idx} | T{entry.get('turn')} | `{display_tool}` | {_summarize_call(entry)} |")
    key_steps = [
        (idx, e)
        for idx, e in enumerate(trace, start=1)
        if e.get("facts_subcommands") or _display_tool_name(str(e.get("tool") or "")) in _KEY_TOOLS
    ]
    other_steps = [(idx, e) for idx, e in enumerate(trace, start=1) if (idx, e) not in key_steps]
    if key_steps:
        lines.extend(["", "### Key `facts`, edit, and upload calls", ""])
        for idx, entry in key_steps:
            lines.extend(_render_call_detail(idx, entry))
    if other_steps:
        lines.extend([f"<details><summary>Inspect {len(other_steps)} exploration / check commands</summary>", ""])
        for idx, entry in other_steps:
            lines.extend(_render_call_detail(idx, entry))
        lines.append("</details>")
    return lines


def _render_docs_section(art: Mapping[str, Any], trace: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["", "### Docs changes"]
    edits = [e for e in trace if e.get("tool") == "Edit" and e.get("edit")]
    if edits:
        lines.append("")
        for entry in edits:
            lines.extend(_render_edit_diff(entry))
        return lines
    changed = art.get("docs_files_changed") or []
    if not changed:
        return [*lines, "", "_Zero docs files modified (`facts_only`)._"]
    return [*lines, "", *(f"- `{path}`" for path in changed)]


def _render_piece_diffs(art: Mapping[str, Any], trace: Sequence[Mapping[str, Any]]) -> list[str]:
    verify_detail = _escape_cell(art.get("verify_error") or "0 exceptions")
    pub_detail = _escape_cell(art.get("publication_refusal") or "clean")
    skipped = art.get("settle_skipped_count", 0)
    outcome = art.get("branch_outcome") or "-"
    docs_count = len(art.get("docs_files_changed") or [])
    lines = [
        "",
        "## Settled diffs",
        "",
        "| Gate | Result | Detail |",
        "| --- | --- | --- |",
        f"| `facts verify` | **{_status_badge(art.get('verify_ok'))}** | {verify_detail} |",
        f"| `publication_check` | **{_status_badge(art.get('publication_check_ok'))}** | {pub_detail} |",
        f"| `facts settle --merged` | **{_status_badge(art.get('settle_merged_ok'))}** | skipped: `{skipped}` |",
        f"| `facts settle --closed` | **{_status_badge(art.get('settle_closed_ok'))}** | rollback verified |",
        f"| `branch_outcome` | `{outcome}` | docs changed: `{docs_count}` |",
    ]
    if exceptions := art.get("granted_exceptions"):
        lines.append(f"| `exceptions` | `{len(exceptions)}` | `{exceptions}` |")

    lines.extend(_render_docs_section(art, trace))

    lines.extend(["", "### Facts register diff"])
    fact_diffs = art.get("fact_diffs") or []
    if not fact_diffs:
        lines.extend(["", "_No facts changed._"])
    else:
        lines.extend(["", "| Code | Change | Pin | Summary |", "| --- | --- | --- | --- |"])
        for diff in fact_diffs:
            status = str(diff.get("status") or "").capitalize()
            after = diff.get("after") or {}
            before = diff.get("before") or {}
            pins = ", ".join(f"`{p.split(':', 1)[-1]}`" for p in (after.get("pins") or before.get("pins") or []))
            if before.get("summary") and after.get("summary") and before.get("summary") != after.get("summary"):
                summary = f"~~{_escape_cell(before['summary'])}~~ -> {_escape_cell(after['summary'])}"
            else:
                summary = _escape_cell(after.get("summary") or before.get("summary"))
            lines.append(f"| `{diff.get('code')}` | **{status}** | {pins or '-'} | {summary} |")

    lines.extend(["", "### Docs claims diff"])
    claim_diffs = art.get("claim_diffs") or []
    if not claim_diffs:
        lines.extend(["", "_No docs claims changed._"])
    else:
        lines.extend(["", "| Claim | Change | Location | Linked facts | Text |", "| --- | --- | --- | --- | --- |"])
        for diff in claim_diffs:
            before = diff.get("before") or {}
            after = diff.get("after") or {}
            if before and after and before.get("text") == after.get("text") and before.get("line") != after.get("line"):
                change = f"Line shift `L{before.get('line')} -> L{after.get('line')}`"
            elif not before:
                change = f"**Added** (`{after.get('state')}`)"
            elif not after:
                change = "**Removed**"
            else:
                change = f"`{before.get('state')}` -> `{after.get('state')}`"
            loc = f"`{after.get('page') or before.get('page')}:{after.get('line') or before.get('line')}`"
            codes = _format_codes(after.get("codes") or before.get("codes"))
            txt = _escape_cell(after.get("text") or before.get("text"))
            lines.append(f"| `{diff.get('claim_id')}` | {change} | {loc} | {codes} | {txt} |")
    return lines


def render_markdown(artifacts: Mapping[str, Any], *, raw_log: str | None = None) -> str:
    trace = parse_facts_tool_trace(raw_log)[0] if raw_log else list(artifacts.get("tool_trace") or [])
    sections = [
        *_render_header(artifacts),
        *_render_inputs(artifacts),
        *_render_tool_trace(trace),
        *_render_piece_diffs(artifacts, trace),
    ]
    return "\n".join(sections) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render Knowledge Writer facts eval artifacts as Markdown.")
    parser.add_argument("artifacts_json", type=Path, help="Path to case artifacts JSON file.")
    parser.add_argument("--raw-log", type=Path, default=None, help="Optional raw ACP JSONL log for full trace.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    raw = json.loads(args.artifacts_json.read_text(encoding="utf-8"))
    artifacts_val = raw.get("artifacts") if isinstance(raw, Mapping) else None
    payload: Mapping[str, Any] = (
        artifacts_val if isinstance(artifacts_val, Mapping) else (raw if isinstance(raw, Mapping) else {})
    )
    raw_log_text = args.raw_log.read_text(encoding="utf-8") if args.raw_log else None
    sys.stdout.write(render_markdown(payload, raw_log=raw_log_text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
