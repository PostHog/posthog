"""Command-line dispatch, role enforcement, workspace resolution, and JSON/human output for `facts`."""

from __future__ import annotations

import os
import sys
import json
import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path

from . import limits
from .author_cmd import (
    EditInput as EditInput,
    ProposeInput as ProposeInput,
    cmd_bind,
    cmd_contest,
    cmd_edit,
    cmd_export,
    cmd_propose,
    cmd_retire,
)
from .check_cmd import cmd_check, cmd_groom, cmd_judge, is_docs_repo
from .cli_parse import (
    _build_bind_input,
    _build_edit_input,
    _build_groom_input,
    _build_propose_input,
    _FactsParser as _FactsParser,
    _HelpRequested,
    build_parser as build_parser,
    reject_unknown_leading_flags,
)
from .codes import resolve_facts_root
from .docsmap import BindInput as BindInput
from .git_io import load_yaml_if_exists, read_text_bounded
from .query_cmd import cmd_impact, cmd_query
from .schema import (
    DOCS_REPO_DIR_ENV,
    EXIT_OK,
    EXIT_VALIDATION_ERROR,
    FACTS_DIFF_ENV,
    FACTS_DOCS_BASE_ENV,
    FACTS_PRODUCT_ENV,
    FACTS_REPO_DIR_ENV,
    FACTS_RUN_ID_ENV,
    FACTS_STAGE_ENV,
    FACTS_TRIAGED_STATE_ENV,
    SOURCE_REPO_DIR_ENV,
    CallerRole,
    CheckInput,
    CliResult,
    ContestInput,
    ExportInput,
    FactsError,
    FactState,
    FactsUsageError,
    FactsValidationError,
    FactsWorkspace,
    ImpactInput,
    JudgeInput,
    QueryInput,
    QueryOutput,
    RetireInput,
    SettleInput,
    SettleOutcome,
    VerdictKind,
    VerifyInput,
)
from .settle_cmd import cmd_settle, cmd_verify
from .validate import validate_caller_role

_KEY_OVERRIDES: Mapping[str, str] = {"from_state": "from", "to_state": "to"}
_OMIT_WHEN_NONE: frozenset[str] = frozenset({"start_line", "end_line", "prose"})
_OMIT_FIELDS: frozenset[str] = frozenset({"cross_codes"})
_DIFF_ENV_COMMANDS: frozenset[str] = frozenset({"propose", "edit", "export", "verify", "settle"})
_DOCS_BASE_ENV_COMMANDS: frozenset[str] = frozenset({"export", "verify"})


def check_caller_role(role: CallerRole | None, command: str) -> None:
    validate_caller_role(role, command)


def _parse_stage_env(raw_stage: str) -> CallerRole | None:
    cleaned = raw_stage.strip().lower()
    if not cleaned:
        return None
    try:
        return CallerRole(cleaned)
    except ValueError as err:
        raise FactsUsageError(f"Unknown caller stage {raw_stage!r}; expected judge, writer, or server.") from err


def _single_non_docs_repo_key(facts_dir: Path) -> str | None:
    repos_file = resolve_facts_root(facts_dir) / "repos.yml"
    try:
        raw = load_yaml_if_exists(repos_file, limits.MAX_YAML_FILE_BYTES, label="repos.yml")
    except FactsValidationError:
        return None
    if not isinstance(raw, Mapping):
        return None
    keys = [str(k) for k in raw if str(k) != "codeReferencedHash" and not is_docs_repo(str(k))]
    return keys[0] if len(keys) == 1 else None


def _resolve_triaged_state_env(active_env: Mapping[str, str]) -> str | None:
    raw = active_env.get(FACTS_TRIAGED_STATE_ENV, "").strip()
    if not raw:
        return None
    if not raw.startswith("@"):
        return raw
    target = Path(raw[1:])
    if target.is_symlink() or not target.is_file():
        raise FactsValidationError(f"FACTS_TRIAGED_STATE file not found: {target}")
    return read_text_bounded(target, limits.MAX_DOCSMAP_BYTES, label="FACTS_TRIAGED_STATE")


def resolve_workspace(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> FactsWorkspace:
    active_env = os.environ if env is None else env
    facts_dir = args.facts_dir or Path(active_env.get(FACTS_REPO_DIR_ENV) or ".")
    docs_dir = args.docs_dir or Path(active_env.get(DOCS_REPO_DIR_ENV) or ".")
    raw_source = args.source_dir or (Path(val) if (val := active_env.get(SOURCE_REPO_DIR_ENV, "").strip()) else None)

    source_dirs: dict[str, Path] = {}
    for docs_key in ("docs", "posthog.com", "posthog-com", docs_dir.name):
        if docs_key:
            source_dirs[docs_key] = docs_dir
    if raw_source is not None:
        if raw_source.name:
            source_dirs[raw_source.name] = raw_source
        source_dirs["posthog"] = raw_source
        if (primary_key := _single_non_docs_repo_key(facts_dir)) is not None:
            source_dirs.setdefault(primary_key, raw_source)
    for mapping in getattr(args, "repo_dir", ()) or ():
        if "=" not in mapping:
            raise FactsUsageError(f"Invalid --repo-dir value {mapping!r}; expected <repo>=<path>.")
        rk, rpath = mapping.split("=", 1)
        if not rk.strip() or not rpath.strip():
            raise FactsUsageError(f"Invalid --repo-dir value {mapping!r}; expected <repo>=<path>.")
        source_dirs[rk.strip()] = Path(rpath.strip())

    raw_stage = active_env.get(FACTS_STAGE_ENV, "")
    run_id = getattr(args, "run_id", None) or active_env.get(FACTS_RUN_ID_ENV, "").strip() or None
    triaged = _resolve_triaged_state_env(active_env)
    return FactsWorkspace(
        facts_dir=facts_dir,
        docs_dir=docs_dir,
        source_dirs=source_dirs,
        role=_parse_stage_env(raw_stage),
        run_id=run_id,
        triaged_state_json=triaged,
    )


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _normalize_json_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _to_json_obj(value)
    if isinstance(value, (tuple, list)):
        return [_normalize_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _normalize_json_value(v) for k, v in value.items()}
    return value


def _to_json_obj(result: object) -> dict[str, object]:
    if not is_dataclass(result) or isinstance(result, type):
        raise TypeError(f"Expected dataclass output, got {type(result).__name__}")
    out: dict[str, object] = {}
    for field_info in fields(result):
        key = field_info.name
        if key in _OMIT_FIELDS:
            continue
        val = getattr(result, key)
        if val is None and key in _OMIT_WHEN_NONE:
            continue
        out_key = _KEY_OVERRIDES.get(key) or _snake_to_camel(key)
        out[out_key] = _normalize_json_value(val)
    return out


def _format_human(result: object) -> str:
    if isinstance(result, QueryOutput):
        lines = [f"{m.code}\t{m.state.value}\t{m.surface}\t{m.summary}" for m in result.matches]
        return "\n".join(lines) + ("\n" if lines else "")
    return json.dumps(_to_json_obj(result), indent=2, ensure_ascii=False) + "\n"


def _require_run_id(command: str, args: argparse.Namespace, workspace: FactsWorkspace) -> str:
    run_id = getattr(args, "run_id", None) or workspace.run_id
    if not run_id:
        raise FactsUsageError(f"{command} requires --run or FACTS_RUN_ID.")
    return run_id


def _run_query_cmd(product: str, ws: FactsWorkspace, args: argparse.Namespace, _stdin: str | None) -> object:
    if args.limit < 1 or args.limit > limits.MAX_QUERY_LIMIT:
        raise FactsUsageError(f"query --limit must be between 1 and {limits.MAX_QUERY_LIMIT}.")
    states = tuple(FactState(s) for s in args.states)
    return cmd_query(
        ws,
        QueryInput(
            product=product,
            text=args.text[: limits.MAX_QUERY_TEXT_CHARS],
            surfaces=tuple(args.surfaces),
            states=states,
            limit=args.limit,
        ),
    )


_SUBCOMMAND_HANDLERS: Mapping[str, Callable[[str, FactsWorkspace, argparse.Namespace, str | None], object]] = {
    "check": lambda p, ws, a, _s: cmd_check(
        ws, CheckInput(product=p, repo=a.repo, commit=a.commit, diff_path=a.diff, title=a.title)
    ),
    "query": _run_query_cmd,
    "impact": lambda p, ws, a, _s: cmd_impact(ws, ImpactInput(product=p, codes=tuple(a.codes))),
    "judge": lambda p, ws, a, _s: cmd_judge(
        ws,
        JudgeInput(
            product=p,
            claim_id=a.claim_id,
            verdict=VerdictKind.CLEAR if a.clear else VerdictKind.CONTRADICTED,
            reason=a.reason,
        ),
    ),
    "groom": lambda p, ws, a, s: cmd_groom(ws, _build_groom_input(p, a, s)),
    "propose": lambda p, ws, a, s: cmd_propose(ws, _build_propose_input(p, _require_run_id("propose", a, ws), a, s)),
    "edit": lambda p, ws, a, s: cmd_edit(ws, _build_edit_input(p, _require_run_id("edit", a, ws), a, s)),
    "retire": lambda p, ws, a, _s: cmd_retire(
        ws,
        RetireInput(
            product=p,
            code=a.code,
            reason=a.reason,
            replaced_by=a.replaced_by,
            run_id=_require_run_id("retire", a, ws),
            force=bool(a.force),
        ),
    ),
    "bind": lambda p, ws, a, s: cmd_bind(ws, _build_bind_input(p, _require_run_id("bind", a, ws), a, s)),
    "contest": lambda p, ws, a, _s: cmd_contest(
        ws,
        ContestInput(
            product=p,
            run_id=_require_run_id("contest", a, ws),
            rule=a.rule,
            target=a.target,
            why=getattr(a, "why", "") or "",
            withdraw=bool(getattr(a, "withdraw", False)),
        ),
    ),
    "export": lambda p, ws, a, _s: cmd_export(
        ws,
        ExportInput(
            product=p,
            run_id=_require_run_id("export", a, ws),
            out_path=a.out,
            docs_base=getattr(a, "docs_base", None),
            diff_path=getattr(a, "diff", None),
        ),
    ),
    "verify": lambda p, ws, a, _s: cmd_verify(
        ws,
        VerifyInput(
            product=p,
            run_id=a.run_id,
            staged_path=a.staged,
            diff_path=getattr(a, "diff", None),
            docs_base=getattr(a, "docs_base", None),
        ),
    ),
    "settle": lambda p, ws, a, _s: cmd_settle(
        ws,
        SettleInput(
            product=p,
            run_id=a.run_id,
            pr_number=a.pr,
            outcome=SettleOutcome.MERGED if a.merged else SettleOutcome.CLOSED,
            staged_path=a.staged,
            diff_path=getattr(a, "diff", None),
        ),
    ),
}


def _apply_env_fallbacks(args: argparse.Namespace, active_env: Mapping[str, str]) -> None:
    command = str(args.command)
    if command in _DIFF_ENV_COMMANDS and getattr(args, "diff", None) is None:
        if raw_diff := active_env.get(FACTS_DIFF_ENV, "").strip():
            args.diff = Path(raw_diff)
    if command in _DOCS_BASE_ENV_COMMANDS and getattr(args, "docs_base", None) is None:
        if raw_base := active_env.get(FACTS_DOCS_BASE_ENV, "").strip():
            args.docs_base = raw_base


def run_cli(
    argv: Sequence[str] | None = None, *, stdin_text: str | None = None, env: Mapping[str, str] | None = None
) -> CliResult:
    active_env = os.environ if env is None else env
    parser = build_parser()
    try:
        raw_argv = list(argv) if argv is not None else sys.argv[1:]
        reject_unknown_leading_flags(raw_argv)
        args = parser.parse_args(raw_argv)
        if not getattr(args, "command", None):
            parser.print_help()
        workspace = resolve_workspace(args, active_env)
        check_caller_role(workspace.role, args.command)
        product = args.product or active_env.get(FACTS_PRODUCT_ENV, "").strip()
        if not product:
            raise FactsUsageError("Product is required via --product or FACTS_PRODUCT.")
        _apply_env_fallbacks(args, active_env)
        result = _SUBCOMMAND_HANDLERS[args.command](product, workspace, args, stdin_text)
        stdout = (
            json.dumps(_to_json_obj(result), indent=2, ensure_ascii=False) + "\n"
            if args.json
            else _format_human(result)
        )
        return CliResult(exit_code=EXIT_OK, stdout=stdout, stderr="")
    except _HelpRequested as req:
        return CliResult(exit_code=EXIT_OK, stdout=req.text, stderr="")
    except FactsError as err:
        return CliResult(exit_code=err.exit_code, stdout="", stderr=f"error: {err}\n")
    except (OSError, UnicodeDecodeError) as err:
        return CliResult(exit_code=EXIT_VALIDATION_ERROR, stdout="", stderr=f"error: {err}\n")


def main(argv: Sequence[str] | None = None) -> int:
    res = run_cli(argv)
    if res.stdout:
        sys.stdout.write(res.stdout)
    if res.stderr:
        sys.stderr.write(res.stderr)
    return res.exit_code
