"""Atomic file helpers and staged `.git/facts-change.json` serialization."""

from __future__ import annotations

import json
import base64
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import TypeVar

from . import limits
from .git_io import (
    atomic_write_text as atomic_write_text,
    extract_hunks_only,
    iter_porcelain_z,
    load_json_bounded,
    no_index_hunk_patch,
    read_bytes_bounded,
    resolve_safe_repo_path,
    run_git_safe,
)
from .schema import (
    ClaimState,
    FactPort,
    FactState,
    FactsValidationError,
    Pin,
    StagedException as StagedException,
)


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactProposal:
    code: str
    surface: str
    summary: str
    pins: tuple[Pin, ...]
    flag: str | None = None
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactEdit:
    code: str
    prev_state: FactState
    prev_summary: str
    prev_pins: tuple[Pin, ...]
    summary: str
    pins: tuple[Pin, ...]
    affected_claims: tuple[str, ...] = ()
    ports: tuple[FactPort, ...] = ()
    prev_ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimSnapshot:
    claim_id: str
    prev_state: ClaimState
    prev_codes: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactRetirement:
    code: str
    prev_state: FactState
    reason: str
    replaced_by: str | None = None
    unbound_claims: tuple[str, ...] = ()
    prev_surface: str = ""
    prev_kind: str = "fact"
    prev_summary: str = ""
    prev_pins: tuple[Pin, ...] = ()
    prev_flag: str | None = None
    prev_leaf_key: str = ""
    prev_section_key: str = ""
    prev_internal_execution: bool = False
    prev_claims: tuple[StagedClaimSnapshot, ...] = ()
    prev_ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimBinding:
    claim_id: str
    page: str
    line: int
    prev_state: ClaimState
    prev_codes: tuple[str, ...]
    codes: tuple[str, ...] = ()
    prose_ref: str | None = None
    text: str = ""
    existed_before_run: bool = False
    end_line: int | None = None
    why: str | None = None
    structural: bool = False
    rule: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimRemoval:
    """A claim whose text the run deleted from its page, with the reason."""

    claim_id: str
    why: str


@dataclass(frozen=True, kw_only=True, slots=True)
class VerifiedQuoteEntry:
    code: str
    repo: str
    path: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFilePatch:
    path: str
    status: str
    content_b64: str = ""
    patch: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactsChange:
    version: int
    product: str
    run_id: str
    base_sha: str = ""
    source_repository: str | None = None
    source_commit_sha: str | None = None
    branch_outcome: str = "facts_and_docs"
    proposed: tuple[StagedFactProposal, ...] = ()
    updating: tuple[StagedFactEdit, ...] = ()
    retired: tuple[StagedFactRetirement, ...] = ()
    bindings: tuple[StagedClaimBinding, ...] = ()
    contradicted_claims: tuple[str, ...] = ()
    bumped_pins: int = 0
    verified_quotes: tuple[VerifiedQuoteEntry, ...] = ()
    files: tuple[StagedFilePatch, ...] = ()
    removed_claims: tuple[StagedClaimRemoval, ...] = ()
    exceptions: tuple[StagedException, ...] = ()


def staged_runs_dir(facts_root: Path, product: str) -> Path:
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    git_dir = repo_root / ".git"
    return (git_dir if git_dir.is_dir() else facts_root) / "facts-runs" / product


def _strict_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _raw_str(value: object) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def pin_from_dict(raw: dict[str, object]) -> Pin:
    q = raw.get("quote")
    return Pin(
        repo=str(raw.get("repo") or ""),
        path=str(raw.get("path") or ""),
        symbol=str(raw.get("symbol") or ""),
        commit=str(raw.get("commit") or ""),
        md5=str(raw.get("md5") or ""),
        quote=q if isinstance(q, str) else "",
        start_line=_strict_int(raw.get("startLine", raw.get("start_line"))),
        end_line=_strict_int(raw.get("endLine", raw.get("end_line"))),
    )


def _to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _ser_val(val: object) -> object:
    if isinstance(val, (FactState, ClaimState)):
        return val.value
    if isinstance(val, tuple):
        return [_ser_val(x) for x in val]
    if isinstance(val, Pin):
        return pin_to_dict(val)
    if isinstance(val, FactPort):
        return port_to_dict(val)
    if isinstance(val, StagedClaimSnapshot):
        return _dc_camel(val)
    return val


def _dc_camel(obj: object, *, skip_none: tuple[str, ...] = ()) -> dict[str, object]:
    if not is_dataclass(obj) or isinstance(obj, type):
        raise TypeError(f"Expected dataclass instance, got {type(obj).__name__}")
    out: dict[str, object] = {}
    for f in fields(obj):
        val = getattr(obj, f.name)
        if val is None and f.name in skip_none:
            continue
        out[_to_camel(f.name)] = _ser_val(val)
    return out


def pin_to_dict(pin: Pin) -> dict[str, object]:
    return _dc_camel(pin, skip_none=("start_line", "end_line"))


def port_to_dict(port: FactPort) -> dict[str, str]:
    return {"kind": port.kind, "direction": port.direction, "key": port.key}


def _dicts(items: object, req: str = "") -> list[dict[str, object]]:
    return [x for x in items if isinstance(x, dict) and (not req or x.get(req))] if isinstance(items, list) else []


def _ports_from_list(items: object) -> tuple[FactPort, ...]:
    return tuple(
        FactPort(kind=_raw_str(p.get("kind")), direction=_raw_str(p.get("direction")), key=_raw_str(p.get("key")))
        for p in _dicts(items)
    )


def _pins_from_list(items: object) -> tuple[Pin, ...]:
    return tuple(pin_from_dict(p) for p in _dicts(items))


def _strs_from_list(items: object) -> tuple[str, ...]:
    return tuple(str(c) for c in items) if isinstance(items, list) else ()


def _opt_str(value: object) -> str | None:
    return str(value) if isinstance(value, str) and value else None


_EnumT = TypeVar("_EnumT", FactState, ClaimState)


def _parse_enum(cls: type[_EnumT], value: object, default: _EnumT) -> _EnumT:
    try:
        return cls(value) if isinstance(value, str) else default
    except ValueError:
        return default


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    staged_out = {
        "proposed": [_dc_camel(p) for p in change.proposed],
        "updating": [_dc_camel(e) for e in change.updating],
        "retired": [_dc_camel(r) for r in change.retired],
        "bindings": [_dc_camel(b, skip_none=("end_line", "why", "rule")) for b in change.bindings],
        "contradicted_claims": list(change.contradicted_claims),
        "removed_claims": [_dc_camel(r) for r in change.removed_claims],
        "exceptions": [_dc_camel(e) for e in change.exceptions],
    }
    payload = {
        "version": change.version,
        "product": change.product,
        "run_id": change.run_id,
        "base_sha": change.base_sha,
        "source_repository": change.source_repository,
        "source_commit_sha": change.source_commit_sha,
        "branch_outcome": change.branch_outcome,
        "summary": {
            "bumped_pins": change.bumped_pins,
            "updated_facts": [e.code for e in change.updating],
            "retired_facts": [r.code for r in change.retired],
            "minted_facts": [p.code for p in change.proposed],
        },
        "verified_quotes": [_dc_camel(q) for q in change.verified_quotes],
        "staged": staged_out,
        "files": [
            {"path": f.path, "status": f.status, "content_b64": f.content_b64, "patch": f.patch} for f in change.files
        ],
    }
    atomic_write_text(path, json.dumps(payload, separators=(",", ":")) + "\n")


def _parse_staged_proposals(items: object) -> tuple[StagedFactProposal, ...]:
    return tuple(
        StagedFactProposal(
            code=str(r["code"]),
            surface=str(r.get("surface") or "api"),
            summary=str(r.get("summary") or ""),
            pins=_pins_from_list(r.get("pins")),
            flag=_opt_str(r.get("flag")),
            ports=_ports_from_list(r.get("ports")),
        )
        for r in _dicts(items, "code")
    )


def _parse_staged_edits(items: object) -> tuple[StagedFactEdit, ...]:
    return tuple(
        StagedFactEdit(
            code=str(r["code"]),
            prev_state=_parse_enum(FactState, r.get("prevState"), FactState.STALE),
            prev_summary=str(r.get("prevSummary") or ""),
            prev_pins=_pins_from_list(r.get("prevPins")),
            summary=str(r.get("summary") or ""),
            pins=_pins_from_list(r.get("pins")),
            affected_claims=_strs_from_list(r.get("affectedClaims")),
            ports=_ports_from_list(r.get("ports")),
            prev_ports=_ports_from_list(r.get("prevPorts")),
        )
        for r in _dicts(items, "code")
    )


def _parse_claim_snapshots(items: object) -> tuple[StagedClaimSnapshot, ...]:
    return tuple(
        StagedClaimSnapshot(
            claim_id=str(s["claimId"]),
            prev_state=_parse_enum(ClaimState, s.get("prevState"), ClaimState.FRESH),
            prev_codes=_strs_from_list(s.get("prevCodes")),
        )
        for s in _dicts(items, "claimId")
    )


def _parse_staged_retirements(items: object) -> tuple[StagedFactRetirement, ...]:
    return tuple(
        StagedFactRetirement(
            code=str(r["code"]),
            prev_state=_parse_enum(FactState, r.get("prevState"), FactState.GONE),
            reason=_raw_str(r.get("reason")),
            replaced_by=_opt_str(r.get("replacedBy")),
            unbound_claims=_strs_from_list(r.get("unboundClaims")),
            prev_surface=str(r.get("prevSurface") or ""),
            prev_kind=str(r.get("prevKind") or "fact"),
            prev_summary=str(r.get("prevSummary") or ""),
            prev_pins=_pins_from_list(r.get("prevPins")),
            prev_flag=_opt_str(r.get("prevFlag")),
            prev_leaf_key=str(r.get("prevLeafKey") or ""),
            prev_section_key=str(r.get("prevSectionKey") or ""),
            prev_internal_execution=bool(r.get("prevInternalExecution", False)),
            prev_claims=_parse_claim_snapshots(r.get("prevClaims")),
            prev_ports=_ports_from_list(r.get("prevPorts")),
        )
        for r in _dicts(items, "code")
    )


def _parse_staged_bindings(items: object) -> tuple[StagedClaimBinding, ...]:
    return tuple(
        StagedClaimBinding(
            claim_id=str(r["claimId"]),
            page=str(r.get("page") or ""),
            line=ln if (ln := _strict_int(r.get("line"))) is not None else 0,
            prev_state=_parse_enum(ClaimState, r.get("prevState"), ClaimState.UNBOUND),
            prev_codes=_strs_from_list(r.get("prevCodes")),
            codes=_strs_from_list(r.get("codes")),
            prose_ref=_opt_str(r.get("proseRef")),
            text=str(r.get("text") or ""),
            existed_before_run=bool(r.get("existedBeforeRun", False)),
            end_line=_strict_int(r.get("endLine", r.get("end_line"))),
            why=w if isinstance((w := r.get("why")), str) else None,
            structural=bool(r.get("structural", False)),
            rule=_opt_str(r.get("rule")),
        )
        for r in _dicts(items, "claimId")
    )


def _parse_removed_claims(items: object) -> tuple[StagedClaimRemoval, ...]:
    return tuple(
        StagedClaimRemoval(claim_id=str(r["claimId"]), why=_raw_str(r.get("why"))) for r in _dicts(items, "claimId")
    )


def _parse_staged_exceptions(items: object) -> tuple[StagedException, ...]:
    return tuple(
        StagedException(rule=_raw_str(r.get("rule")), target=_raw_str(r.get("target")), why=_raw_str(r.get("why")))
        for r in _dicts(items)
    )


def _parse_verified_quotes(items: object) -> tuple[VerifiedQuoteEntry, ...]:
    return tuple(
        VerifiedQuoteEntry(
            code=str(q.get("code") or ""),
            repo=str(q.get("repo") or ""),
            path=str(q.get("path") or ""),
            quote=_raw_str(q.get("quote")),
        )
        for q in _dicts(items, "code")
    )


def _parse_staged_files(items: object) -> tuple[StagedFilePatch, ...]:
    return tuple(
        StagedFilePatch(
            path=str(f["path"]),
            status=str(f.get("status") or "modified"),
            content_b64=str(f.get("content_b64") or ""),
            patch=str(f.get("patch") or ""),
        )
        for f in _dicts(items, "path")
    )


def _int_or_raise(value: object, default: int, field_name: str) -> int:
    if value is None:
        return default
    parsed = _strict_int(value)
    if parsed is None:
        raise FactsValidationError(f"Staged change field {field_name!r} must be an integer.")
    return parsed


def _check_optional_list(mapping: dict[str, object], key: str) -> object:
    val = mapping.get(key)
    if val is not None and not isinstance(val, list):
        raise FactsValidationError(f"Staged change field {key!r} must be a JSON list.")
    return val


def load_staged_change(path: Path) -> StagedFactsChange:
    if not path.is_file():
        raise FactsValidationError(f"Staged change file not found: {path}")
    raw = load_json_bounded(path, limits.MAX_FACTS_CHANGE_BYTES, label="staged change")
    if not isinstance(raw, dict):
        raise FactsValidationError(f"Staged change root must be a JSON object: {path}")
    sd_raw = raw.get("staged")
    if sd_raw is not None and not isinstance(sd_raw, dict):
        raise FactsValidationError(f"Staged change 'staged' field must be a JSON object: {path}")
    sd: dict[str, object] = sd_raw if isinstance(sd_raw, dict) else {}
    summary = raw.get("summary")
    if summary is not None and not isinstance(summary, dict):
        raise FactsValidationError(f"Staged change 'summary' field must be a JSON object: {path}")
    return StagedFactsChange(
        version=_int_or_raise(raw.get("version"), 1, "version"),
        product=str(raw.get("product") or ""),
        run_id=str(raw.get("run_id") or ""),
        base_sha=str(raw.get("base_sha") or ""),
        source_repository=_opt_str(raw.get("source_repository")),
        source_commit_sha=_opt_str(raw.get("source_commit_sha")),
        branch_outcome=str(raw.get("branch_outcome") or "facts_and_docs"),
        proposed=_parse_staged_proposals(_check_optional_list(sd, "proposed")),
        updating=_parse_staged_edits(_check_optional_list(sd, "updating")),
        retired=_parse_staged_retirements(_check_optional_list(sd, "retired")),
        bindings=_parse_staged_bindings(_check_optional_list(sd, "bindings")),
        contradicted_claims=_strs_from_list(_check_optional_list(sd, "contradicted_claims")),
        bumped_pins=_int_or_raise(summary.get("bumped_pins"), 0, "bumped_pins") if isinstance(summary, dict) else 0,
        verified_quotes=_parse_verified_quotes(_check_optional_list(raw, "verified_quotes")),
        files=_parse_staged_files(_check_optional_list(raw, "files")),
        removed_claims=_parse_removed_claims(_check_optional_list(sd, "removed_claims")),
        exceptions=_parse_staged_exceptions(_check_optional_list(sd, "exceptions")),
    )


def _patch_for_status_line(repo_root: Path, xy: str, rel_path: str) -> StagedFilePatch:
    full_path = resolve_safe_repo_path(repo_root, rel_path)
    if "D" in xy or not full_path.exists():
        return StagedFilePatch(path=rel_path, status="deleted")
    raw_bytes = read_bytes_bounded(full_path, limits.MAX_FACTS_FILE_BYTES, label=f"staged file {rel_path}")
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    if "?" in xy or "A" in xy:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as err:
            raise FactsValidationError(f"Non-UTF-8 staged file {rel_path}: {err}") from err
        return StagedFilePatch(path=rel_path, status="added", content_b64=b64, patch=no_index_hunk_patch("", text))
    diff_out = run_git_safe(
        ("-C", str(repo_root), "diff", "--no-ext-diff", "--no-textconv", "--unified=3", "HEAD", "--", rel_path)
    ).stdout
    return StagedFilePatch(path=rel_path, status="modified", content_b64=b64, patch=extract_hunks_only(diff_out))


def collect_git_staged_files(repo_root: Path, product: str) -> tuple[str, tuple[StagedFilePatch, ...]]:
    if not (repo_root / ".git").exists():
        return "", ()
    rev = run_git_safe(("-C", str(repo_root), "rev-parse", "--verify", "HEAD"))
    if rev.returncode != 0:
        return "", ()
    head_sha = rev.stdout.strip()
    status_proc = run_git_safe(("-C", str(repo_root), "status", "--porcelain", "-uall", "-z", "--", "facts/"))
    if status_proc.returncode != 0:
        return head_sha, ()
    allowed = {
        "facts/repos.yml",
        f"facts/data/{product}.codes.yml",
        f"facts/data/{product}.docsmap.json",
        f"facts/data/{product}.reach.json",
    }
    prefixes = (f"facts/outline/{product}/", f"facts/facts/{product}/")
    patches = [
        _patch_for_status_line(repo_root, xy, rel)
        for xy, rel in iter_porcelain_z(status_proc.stdout)
        if rel in allowed or rel.startswith(prefixes)
    ]
    return head_sha, tuple(patches)
