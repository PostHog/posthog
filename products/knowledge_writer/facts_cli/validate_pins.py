"""Fail-closed source reading, Python/YAML syntax guards, pin slicing, and port flag validation."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from . import limits
from .codes import normalize_repo_key
from .git_io import YAML_LOADER, read_text_bounded, resolve_safe_repo_path
from .rules import format_refusal
from .schema import FactPort, FactsRegister, FactState, FactsValidationError, FactsWorkspace, Pin
from .slicing import SymbolSlice, slice_symbol
from .staged import StagedFactEdit, StagedFactRetirement, StagedFactsChange

VALID_PORT_DIRECTIONS: frozenset[str] = frozenset({"emit", "handle", "read", "write", "guard"})


class PinSigKey(NamedTuple):
    repo: str
    path: str
    symbol: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SourceFileRead:
    text: str | None
    error: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class PinSliceCheck:
    text: str | None
    sliced: SymbolSlice | None
    error: str | None = None


def validate_port_spec(port: FactPort) -> bool:
    return (
        bool(port.kind.strip())
        and ":" not in port.kind
        and port.direction in VALID_PORT_DIRECTIONS
        and bool(port.key.strip())
    )


def parse_port_flag(raw: str) -> FactPort:
    parts = raw.split(":", 2)
    if len(parts) != 3:
        raise FactsValidationError(format_refusal("port-format", raw))
    port = FactPort(kind=parts[0], direction=parts[1], key=parts[2])
    if not validate_port_spec(port):
        raise FactsValidationError(format_refusal("port-format", raw))
    return port


def resolve_source_dir(workspace: FactsWorkspace, repo: str) -> Path | None:
    direct = workspace.source_dirs.get(repo)
    if direct is not None and direct.is_dir():
        return direct
    norm = workspace.source_dirs.get(normalize_repo_key(repo))
    return norm if norm is not None and norm.is_dir() else None


def read_source_file(
    workspace: FactsWorkspace, repo: str, rel_path: str, cache: dict[tuple[str, str], SourceFileRead]
) -> SourceFileRead:
    key = (normalize_repo_key(repo), rel_path)
    if key not in cache:
        repo_dir = resolve_source_dir(workspace, repo)
        if repo_dir is None:
            cache[key] = SourceFileRead(text=None, error=None)
        else:
            try:
                full = resolve_safe_repo_path(repo_dir, rel_path)
            except FactsValidationError as err:
                cache[key] = SourceFileRead(text=None, error=str(err))
            else:
                if not full.is_file():
                    cache[key] = SourceFileRead(text=None, error=None)
                else:
                    try:
                        text = read_text_bounded(full, limits.MAX_SOURCE_FILE_BYTES, label=f"source {rel_path}")
                        cache[key] = SourceFileRead(text=text, error=None)
                    except FactsValidationError as err:
                        cache[key] = SourceFileRead(text=None, error=str(err))
    return cache[key]


def _check_structured_syntax(path: str, text: str) -> str | None:
    low = path.lower()
    if low.endswith(".py"):
        try:
            ast.parse(text)
        except SyntaxError as err:
            return f"Python syntax error in {path}: {err.msg} (line {err.lineno})"
    elif low.endswith((".yml", ".yaml")):
        try:
            yaml.compose(text, Loader=YAML_LOADER)
        except yaml.YAMLError as err:
            return f"YAML syntax error in {path}: {err}"
    return None


def slice_pin_source(
    workspace: FactsWorkspace, pin: Pin, cache: dict[tuple[str, str], SourceFileRead]
) -> PinSliceCheck:
    read = read_source_file(workspace, pin.repo, pin.path, cache)
    if read.error is not None:
        return PinSliceCheck(text=None, sliced=None, error=read.error)
    if read.text is None:
        return PinSliceCheck(text=None, sliced=None, error=None)
    if pin.symbol not in ("*", "<module>"):
        if (syntax_err := _check_structured_syntax(pin.path, read.text)) is not None:
            return PinSliceCheck(text=read.text, sliced=None, error=syntax_err)
    return PinSliceCheck(text=read.text, sliced=slice_symbol(pin.repo, pin.path, read.text, pin.symbol), error=None)


def has_gone_pin(workspace: FactsWorkspace, pins: Sequence[Pin], cache: dict[tuple[str, str], SourceFileRead]) -> bool:
    for pin in pins:
        chk = slice_pin_source(workspace, pin, cache)
        if chk.error is not None:
            continue
        if chk.text is None or chk.sliced is None:
            return True
    return False


def _server_commit_for_pin(register: FactsRegister, pin: Pin, is_export: bool) -> str:
    norm = normalize_repo_key(pin.repo, register.repos)
    commit = register.repos.get(norm) or register.repos.get(pin.repo) or register.code_referenced_hash or ""
    return commit or (pin.commit if is_export else "")


def recompute_pin(
    workspace: FactsWorkspace,
    register: FactsRegister,
    pin: Pin,
    is_export: bool,
    cache: dict[tuple[str, str], SourceFileRead],
) -> tuple[Pin | None, SymbolSlice | None]:
    if not pin.quote.strip():
        return None, None
    chk = slice_pin_source(workspace, pin, cache)
    if chk.error is not None or chk.sliced is None or pin.quote not in chk.sliced.text:
        return None, None
    recomputed = Pin(
        repo=pin.repo,
        path=pin.path,
        symbol=pin.symbol,
        commit=_server_commit_for_pin(register, pin, is_export),
        md5=chk.sliced.md5,
        quote=pin.quote,
        start_line=chk.sliced.start_line,
        end_line=chk.sliced.end_line,
    )
    return recomputed, chk.sliced


def orig_pins_for_edit(register: FactsRegister, edit: StagedFactEdit, run_id: str, is_export: bool) -> tuple[Pin, ...]:
    live = register.facts.get(edit.code)
    if live is None:
        return ()
    if is_export and live.state == FactState.UPDATING and live.run_id == run_id:
        return live.prev_pins or edit.prev_pins or live.pins
    return live.pins


def orig_pins_for_retire(
    register: FactsRegister, ret: StagedFactRetirement, run_id: str, is_export: bool
) -> tuple[Pin, ...] | None:
    if (live := register.facts.get(ret.code)) is not None:
        return live.pins
    if is_export and ret.code in register.retired and register.retired[ret.code].run_id == run_id:
        return ret.prev_pins
    return None


def collect_touched_repos(register: FactsRegister, staged: StagedFactsChange, is_export: bool) -> tuple[str, ...]:
    repos: list[str] = []
    seen: set[str] = set()
    all_pins: list[Pin] = [p for prop in staged.proposed for p in prop.pins]
    for edit in staged.updating:
        all_pins.extend((*edit.pins, *orig_pins_for_edit(register, edit, staged.run_id, is_export)))
    for ret in staged.retired:
        all_pins.extend(orig_pins_for_retire(register, ret, staged.run_id, is_export) or ())
    for pin in all_pins:
        if (norm := normalize_repo_key(pin.repo)) and norm not in seen:
            seen.add(norm)
            repos.append(pin.repo)
    return tuple(repos)


def build_live_pin_sigs(register: FactsRegister, run_id: str, is_export: bool) -> dict[PinSigKey, str]:
    sigs: dict[PinSigKey, str] = {}
    for code, fact in sorted(register.facts.items()):
        if fact.state == FactState.RETIRED or (
            is_export and fact.state == FactState.PROPOSED and fact.run_id == run_id
        ):
            continue
        for pin in fact.pins:
            sigs.setdefault(
                PinSigKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol, quote=pin.quote), code
            )
    return sigs
