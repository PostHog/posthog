"""Argument parser and help text definitions for `facts`."""

from __future__ import annotations

import io
import argparse
from pathlib import Path
from typing import NoReturn

from .cli_inputs import (
    _build_bind_input as _build_bind_input,
    _build_edit_input as _build_edit_input,
    _build_groom_input as _build_groom_input,
    _build_propose_input as _build_propose_input,
)
from .schema import FactState, FactsUsageError

_STAGE_EPILOG = (
    "FACTS_STAGE permissions (env-only):\n"
    "  none:   query, impact\n"
    "  writer: query, impact, propose, edit, retire, bind, contest, export\n"
    "  judge:  query, impact, check, judge, groom\n"
    "  server: verify, settle"
)


_TOP_VALUE_FLAGS: frozenset[str] = frozenset(
    {"--product", "--facts-dir", "--docs-dir", "--source-dir", "--repo-dir", "--run-id"}
)
_TOP_BOOL_FLAGS: frozenset[str] = frozenset({"--json", "-h", "--help"})


class _HelpRequested(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def reject_unknown_leading_flags(argv: list[str]) -> None:
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--" or not tok.startswith("-"):
            return
        name = tok.split("=", 1)[0]
        if name in _TOP_BOOL_FLAGS:
            idx += 1
        elif name in _TOP_VALUE_FLAGS:
            idx += 1 if "=" in tok else 2
        else:
            raise FactsUsageError(f"unrecognized arguments: {tok}")


class _FactsParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise FactsUsageError(message)

    def print_help(self, file: object = None) -> None:
        buf = io.StringIO()
        super().print_help(buf)
        raise _HelpRequested(buf.getvalue())


def _add_subparser(
    subs: argparse._SubParsersAction[_FactsParser],
    name: str,
    *,
    help: str,
    description: str,
) -> _FactsParser:
    sub = subs.add_parser(
        name,
        help=help,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )
    return sub


def _add_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--run",
        "--run-id",
        dest="run_id",
        default=argparse.SUPPRESS,
        help="Run ID for staging (or set FACTS_RUN_ID).",
    )


def _add_verdict_flags(parser: argparse.ArgumentParser, *, required: bool) -> None:
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("--clear", action="store_true", help="Mark the claim accurate.")
    group.add_argument("--contradicted", action="store_true", help="Mark the claim contradicted.")


def _add_pin_quote_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pin",
        action="append",
        dest="pins",
        default=[],
        metavar="REPO:PATH#SYMBOL",
        help="Source pin as <repo>:<path>#<symbol> (repeatable; pair 1:1 with --quote).",
    )
    parser.add_argument(
        "--quote",
        action="append",
        dest="quotes",
        default=[],
        help="Verbatim source quote inside the pinned symbol (repeatable; pair 1:1 with --pin).",
    )


def _register_read_and_judge_parsers(subs: argparse._SubParsersAction[_FactsParser]) -> None:
    chk = _add_subparser(
        subs,
        "check",
        help="[judge] Check facts and claims against source or docs changes.",
        description="Check facts and claims against source or docs changes (FACTS_STAGE=judge).",
    )
    chk.add_argument("--repo", default=None, help="Repository key or slug to check.")
    chk.add_argument("--commit", default=None, help="Commit SHA to record for this product.")
    chk.add_argument("--diff", type=Path, default=None, help="Unified diff path.")
    chk.add_argument("--title", default="", help="Optional change title.")

    qry = _add_subparser(
        subs,
        "query",
        help="[writer/judge/none] Search product facts via BM25.",
        description="Search product facts via BM25 (allowed in writer, judge, or unset FACTS_STAGE).",
    )
    qry.add_argument("text", help="Search terms to match against summaries, paths, symbols, and quotes.")
    qry.add_argument("--surface", action="append", dest="surfaces", default=[], help="Filter by surface (repeatable).")
    qry.add_argument(
        "--state",
        action="append",
        dest="states",
        default=[],
        choices=[s.value for s in FactState],
        help="Filter by fact state (repeatable).",
    )
    qry.add_argument("--limit", type=int, default=20, help="Maximum matches to return (1-200).")

    imp = _add_subparser(
        subs,
        "impact",
        help="[writer/judge/none] Compute downstream, upstream, and procedure impact.",
        description=(
            "Compute affected claims, seams, procedures, and use cases for fact codes "
            "(allowed in writer, judge, or unset FACTS_STAGE)."
        ),
    )
    imp.add_argument("codes", nargs="+", help="One or more fact codes.")

    jdg = _add_subparser(
        subs,
        "judge",
        help="[judge] Record judge verdict on a stale or fresh claim.",
        description="Record a clear or contradicted verdict on a claim (FACTS_STAGE=judge).",
    )
    jdg.add_argument("claim_id", help="Claim ID or piece ID.")
    _add_verdict_flags(jdg, required=True)
    jdg.add_argument("--reason", required=True, help="Required reason for the verdict.")

    grm = _add_subparser(
        subs,
        "groom",
        help="[judge] Record groom verdict on human-edited claims.",
        description="Record clear or contradicted verdicts on unverified_human claims (FACTS_STAGE=judge).",
    )
    grm.add_argument("claim_id", nargs="?", default=None, help="Claim ID (omit when using --stdin).")
    _add_verdict_flags(grm, required=False)
    grm.add_argument("--reason", default=None, help="Reason for the verdict.")
    grm.add_argument("--stdin", action="store_true", help="Read batch JSON {'verdicts': [...]} from stdin.")


def _register_writer_and_server_parsers(subs: argparse._SubParsersAction[_FactsParser]) -> None:
    prop = _add_subparser(
        subs,
        "propose",
        help="[writer] Stage net-new fact proposals.",
        description=(
            "Stage net-new fact proposals for newly added code (FACTS_STAGE=writer).\n"
            "Pass --pin <repo>:<path>#<symbol> paired 1:1 with --quote <verbatim-text>."
        ),
    )
    prop.add_argument("--surface", default=None, help="Surface name (e.g. api, py, ui).")
    prop.add_argument("--summary", default=None, help="Concise factual summary.")
    prop.add_argument("--flag", default=None, help="Optional feature flag key.")
    _add_pin_quote_flags(prop)
    prop.add_argument("--port", action="append", dest="ports", default=[], help="Port spec <kind>:<dir>:<key>.")
    prop.add_argument("--diff", type=Path, default=None, help="Source unified diff path (or set FACTS_DIFF).")
    _add_run_flag(prop)
    prop.add_argument("--stdin", action="store_true", help="Read batch JSON {'facts': [...]} from stdin.")

    edt = _add_subparser(
        subs,
        "edit",
        help="[writer] Stage updates to invalidated facts.",
        description=(
            "Stage updates to recheck, stale, or gone facts (FACTS_STAGE=writer).\n"
            "When updating pins, pass --pin <repo>:<path>#<symbol> paired 1:1 with --quote <verbatim-text>."
        ),
    )
    edt.add_argument("code", nargs="?", default=None, help="Fact code to edit (omit when using --stdin).")
    edt.add_argument("--summary", default=None, help="Updated factual summary.")
    _add_pin_quote_flags(edt)
    edt.add_argument("--port", action="append", dest="ports", default=None, help="Replace ports (<kind>:<dir>:<key>).")
    edt.add_argument("--diff", type=Path, default=None, help="Source unified diff path (or set FACTS_DIFF).")
    _add_run_flag(edt)
    edt.add_argument("--stdin", action="store_true", help="Read batch JSON {'edits': [...]} from stdin.")

    ret = _add_subparser(
        subs,
        "retire",
        help="[writer] Stage retirement of a fact whose quote is absent.",
        description="Stage retirement of a fact whose pinned code/quote is gone at HEAD (FACTS_STAGE=writer).",
    )
    ret.add_argument("code", help="Fact code to retire.")
    ret.add_argument("--reason", required=True, help="Required explanation for retiring this fact.")
    ret.add_argument("--replaced-by", default=None, help="Optional replacement fact code.")
    _add_run_flag(ret)
    ret.add_argument("--force", action="store_true", help="Deprecated flag retained for CLI compatibility.")

    bnd = _add_subparser(
        subs,
        "bind",
        help="[writer] Attribute docs pieces to facts, prose, structural, or removal.",
        description=(
            "Bind a docs piece to --codes, --prose, --structural, or --removed (FACTS_STAGE=writer).\n"
            "--why is required on every bind call (and every --stdin entry)."
        ),
    )
    bnd.add_argument("page", help="Docs page path (e.g. contents/docs/<product>/page.mdx) or /docs/... URL.")
    bnd.add_argument("--line", type=int, default=None, help="1-based line number of the piece on the page.")
    bnd.add_argument("--claim", dest="claim_id", default=None, help="Existing claim ID or piece ID.")
    bnd.add_argument("--codes", default=None, help="Comma-separated fact codes backing this piece.")
    bnd.add_argument("--prose", default=None, help="Prose reference backing this piece.")
    bnd.add_argument("--why", default=None, help="Required explanation for writing, updating, or removing this piece.")
    bnd.add_argument("--structural", action="store_true", help="Declare the piece structural (headings, transitions).")
    bnd.add_argument("--rule", default=None, help="Optional structural rule tag.")
    bnd.add_argument("--removed", action="store_true", help="Declare an existing --claim deleted from the page.")
    _add_run_flag(bnd)
    bnd.add_argument("--stdin", action="store_true", help="Read batch JSON {'bindings': [...]} from stdin.")

    cnt = _add_subparser(
        subs,
        "contest",
        help="[writer] Stage or withdraw a SHOULD-rule exception.",
        description="Stage or withdraw a SHOULD-rule exception for a target (FACTS_STAGE=writer).",
    )
    cnt.add_argument(
        "rule", help="Contestable rule id (claim-unchanged, no-fact, outside-roots, structural-over-facts)."
    )
    cnt.add_argument("--target", required=True, help="Claim ID or page path targeted by the exception.")
    cnt.add_argument("--why", default="", help="Required reason when staging an exception.")
    cnt.add_argument("--withdraw", action="store_true", help="Withdraw an existing staged exception.")
    _add_run_flag(cnt)

    exp = _add_subparser(
        subs,
        "export",
        help="[writer] Validate and export staged run changes.",
        description=(
            "Validate staged fact and docs changes and export JSON (FACTS_STAGE=writer).\n"
            "Relative --out paths resolve against the current working directory."
        ),
    )
    exp.add_argument("--out", type=Path, required=True, help="Output JSON path (relative paths resolve from cwd).")
    _add_run_flag(exp)
    exp.add_argument("--docs-base", default=None, help="Docs base commit SHA (or set FACTS_DOCS_BASE).")
    exp.add_argument("--diff", type=Path, default=None, help="Source unified diff path (or set FACTS_DIFF).")

    ver = _add_subparser(
        subs,
        "verify",
        help="[server] Server zero-trust verification of a staged form.",
        description="Zero-trust server verification of a staged form; writes nothing (FACTS_STAGE=server).",
    )
    ver.add_argument("run_id", help="Run ID matching the staged form.")
    ver.add_argument("--staged", type=Path, required=True, help="Path to exported facts-change.json.")
    ver.add_argument("--docs-base", default=None, help="Docs base commit SHA (or set FACTS_DOCS_BASE).")
    ver.add_argument("--diff", type=Path, default=None, help="Source unified diff path (or set FACTS_DIFF).")

    stl = _add_subparser(
        subs,
        "settle",
        help="[server] Server settlement of a merged or closed run.",
        description="Settle a merged or closed run into the register (FACTS_STAGE=server).",
    )
    stl.add_argument("run_id", help="Run ID matching the staged form.")
    stl.add_argument("--pr", type=int, required=True, help="Pull request number.")
    outcome = stl.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--merged", action="store_true", help="Apply valid staged operations for a merged PR.")
    outcome.add_argument("--closed", action="store_true", help="Record a closed PR without changing register facts.")
    stl.add_argument("--staged", type=Path, required=True, help="Path to exported facts-change.json.")
    stl.add_argument("--diff", type=Path, default=None, help="Source unified diff path (or set FACTS_DIFF).")


def build_parser() -> argparse.ArgumentParser:
    parser = _FactsParser(
        prog="facts",
        description="Standalone PostHog derived-knowledge register CLI.",
        epilog=_STAGE_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON output (valid before or after subcommand)."
    )
    parser.add_argument("--product", default=None, help="Product slug (or set FACTS_PRODUCT).")
    parser.add_argument(
        "--facts-dir", type=Path, default=None, help="Facts register repo or facts/ dir (or FACTS_REPO_DIR)."
    )
    parser.add_argument("--docs-dir", type=Path, default=None, help="Docs repo dir (or DOCS_REPO_DIR).")
    parser.add_argument("--source-dir", type=Path, default=None, help="Primary source repo dir (or SOURCE_REPO_DIR).")
    parser.add_argument(
        "--repo-dir", action="append", default=[], metavar="REPO=PATH", help="Map repo key to local checkout."
    )
    parser.add_argument("--run-id", default=None, help="Run ID for writer commands (or set FACTS_RUN_ID).")
    subs = parser.add_subparsers(dest="command")
    _register_read_and_judge_parsers(subs)
    _register_writer_and_server_parsers(subs)
    return parser
