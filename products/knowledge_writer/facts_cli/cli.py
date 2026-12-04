"""Command-line argument parsing, role enforcement, and JSON/human output for `facts`."""

from __future__ import annotations

import io
import argparse
from collections.abc import Callable, Mapping, Sequence
from typing import NoReturn

from .author_cmd import EditInput, ProposeInput, cmd_bind, cmd_contest, cmd_edit, cmd_export, cmd_propose, cmd_retire
from .check_cmd import cmd_check, cmd_groom, cmd_judge
from .docsmap import BindInput
from .query_cmd import cmd_impact
from .schema import (
    CallerRole,
    CheckInput,
    CliResult,
    ContestInput,
    ExportInput,
    FactsUsageError,
    FactsWorkspace,
    GroomInput,
    ImpactInput,
    JudgeInput,
    PinSpec,
    RetireInput,
    SettleInput,
    SettleOutcome,
    VerdictKind,
    VerifyInput,
)
from .settle_cmd import cmd_settle, cmd_verify

_KEY_OVERRIDES: Mapping[str, str] = {"from_state": "from", "to_state": "to"}
_OMIT_WHEN_NONE: frozenset[str] = frozenset({"start_line", "end_line", "prose"})
_OMIT_FIELDS: frozenset[str] = frozenset({"cross_codes"})


class _HelpRequested(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class _FactsParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise FactsUsageError(message)

    def print_help(self, file: object = None) -> None:
        buf = io.StringIO()
        super().print_help(buf)
        raise _HelpRequested(buf.getvalue())


def _add_verdict_flags(parser: argparse.ArgumentParser, *, required: bool) -> None:
    raise NotImplementedError


def _add_pin_quote_flags(parser: argparse.ArgumentParser) -> None:
    raise NotImplementedError


def _register_read_and_judge_parsers(subs: argparse._SubParsersAction[_FactsParser]) -> None:
    raise NotImplementedError


def _register_writer_and_server_parsers(subs: argparse._SubParsersAction[_FactsParser]) -> None:
    raise NotImplementedError


def build_parser() -> argparse.ArgumentParser:
    raise NotImplementedError


def check_caller_role(role: CallerRole | None, command: str) -> None:
    raise NotImplementedError


def _parse_role_env(raw_role: str) -> CallerRole | None:
    raise NotImplementedError


def resolve_workspace(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> FactsWorkspace:
    raise NotImplementedError


def _parse_pin_flag(pin_str: str, quote_str: str) -> PinSpec:
    raise NotImplementedError


def _load_stdin_list(stdin_text: str | None, key: str, command_label: str) -> list[object]:
    raise NotImplementedError


def _parse_stdin_pins(raw_pins: object) -> tuple[PinSpec, ...]:
    raise NotImplementedError


def _build_groom_input(product: str, args: argparse.Namespace, stdin_text: str | None) -> GroomInput:
    raise NotImplementedError


def _build_propose_input(product: str, run_id: str, args: argparse.Namespace, stdin_text: str | None) -> ProposeInput:
    raise NotImplementedError


def _build_edit_input(product: str, run_id: str, args: argparse.Namespace, stdin_text: str | None) -> EditInput:
    raise NotImplementedError


def _build_bind_input(product: str, run_id: str | None, args: argparse.Namespace, stdin_text: str | None) -> BindInput:
    raise NotImplementedError


def _snake_to_camel(name: str) -> str:
    raise NotImplementedError


def _normalize_json_value(value: object) -> object:
    raise NotImplementedError


def _camel_dict_factory(pairs: list[tuple[str, object]]) -> dict[str, object]:
    raise NotImplementedError


def _to_json_obj(result: object) -> dict[str, object]:
    raise NotImplementedError


def _format_human(result: object) -> str:
    raise NotImplementedError


def _require_run_id(command: str, args: argparse.Namespace, workspace: FactsWorkspace) -> str:
    raise NotImplementedError


def _run_query_cmd(product: str, ws: FactsWorkspace, args: argparse.Namespace, _stdin: str | None) -> object:
    raise NotImplementedError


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
            run_id=getattr(a, "run_id", None) or ws.run_id,
            force=bool(a.force),
        ),
    ),
    "bind": lambda p, ws, a, s: cmd_bind(ws, _build_bind_input(p, getattr(a, "run_id", None) or ws.run_id, a, s)),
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


def run_cli(
    argv: Sequence[str] | None = None, *, stdin_text: str | None = None, env: Mapping[str, str] | None = None
) -> CliResult:
    raise NotImplementedError


def main(argv: Sequence[str] | None = None) -> int:
    raise NotImplementedError
