"""Shared CLI file path validation and source-repo resolution helpers."""

from __future__ import annotations

from pathlib import Path

from . import limits
from .codes import normalize_repo_key, resolve_facts_root
from .git_io import read_text_bounded, resolve_safe_repo_path
from .schema import FactsRegister, FactsValidationError, FactsWorkspace
from .staged import StagedFactsChange
from .validate import FormValidationResult, RuleViolation, raise_if_invalid


def repo_root_for_workspace(workspace: FactsWorkspace) -> Path:
    facts_root = resolve_facts_root(workspace.facts_dir)
    return facts_root.parent if facts_root.name == "facts" else facts_root


def resolve_cli_file_path(
    raw_path: Path,
    *,
    repo_root: Path,
    allow_existing_local: bool = False,
    must_exist: bool = False,
    label: str = "file",
) -> Path:
    raw_str = str(raw_path)
    if not raw_str or any(ord(ch) < 32 for ch in raw_str):
        raise FactsValidationError(f"Unsafe {label} path: {raw_str!r}")
    if raw_path.is_absolute():
        if raw_path.is_symlink():
            raise FactsValidationError(f"Symlink {label} rejected: {raw_path}")
        resolved = raw_path
    elif allow_existing_local and "\\" not in raw_str and ".." not in raw_path.parts:
        local = Path.cwd() / raw_path
        resolved = resolve_safe_repo_path(Path.cwd() if (local.exists() or local.is_symlink()) else repo_root, raw_str)
    else:
        resolved = resolve_safe_repo_path(repo_root, raw_str)
    if must_exist and not resolved.is_file():
        raise FactsValidationError(f"{label} not found: {raw_path}")
    return resolved


def validate_optional_diff(workspace: FactsWorkspace, diff_path: Path | None) -> Path | None:
    if diff_path is None:
        return None
    resolved = resolve_cli_file_path(
        diff_path,
        repo_root=repo_root_for_workspace(workspace),
        allow_existing_local=True,
        must_exist=True,
        label="diff file",
    )
    read_text_bounded(resolved, limits.MAX_DIFF_FILE_BYTES, label="diff file")
    return resolved


def read_validated_diff_text(workspace: FactsWorkspace, diff_path: Path) -> str:
    resolved = resolve_cli_file_path(
        diff_path,
        repo_root=repo_root_for_workspace(workspace),
        allow_existing_local=True,
        must_exist=True,
        label="diff file",
    )
    return read_text_bounded(resolved, limits.MAX_DIFF_FILE_BYTES, label="diff file")


def is_docs_repo(repo: str) -> bool:
    return repo.strip().rsplit("/", 1)[-1].lower() in ("docs", "posthog.com", "posthog-com")


def source_dir_for_repo(workspace: FactsWorkspace, repo: str) -> Path | None:
    if not repo:
        return None
    for key in (repo, normalize_repo_key(repo), repo.strip().rsplit("/", 1)[-1]):
        if (cand := workspace.source_dirs.get(key)) is not None and cand.is_dir():
            return cand
    return workspace.docs_dir if is_docs_repo(repo) and workspace.docs_dir.is_dir() else None


def primary_source_repo_key(register: FactsRegister) -> str | None:
    if "posthog" in register.repos:
        return "posthog"
    return next((rk for rk in register.repos if not is_docs_repo(rk)), None)


def is_path_in_scope(repo: str, path: str, register: FactsRegister) -> bool:
    if register.scope is None or not register.scope.repo_prefixes:
        return True
    prefixes = next(
        (
            v
            for k in (repo, normalize_repo_key(repo, register.repos), repo.strip().rsplit("/", 1)[-1])
            if (v := register.scope.repo_prefixes.get(k)) is not None
        ),
        (),
    )
    if not prefixes:
        return True
    norm = path.strip("/")
    return any(norm == s or norm.startswith(f"{s}/") for p in prefixes if (s := p.strip("/")))


def read_safe_source(
    source_dir: Path | None, rel_path: str, file_cache: dict[str, str | None] | None = None
) -> str | None:
    if source_dir is None:
        return None
    if file_cache is not None and rel_path in file_cache:
        return file_cache[rel_path]
    full = resolve_safe_repo_path(source_dir, rel_path)
    text = read_text_bounded(full, limits.MAX_SOURCE_FILE_BYTES, label=f"source {rel_path}") if full.is_file() else None
    if file_cache is not None:
        file_cache[rel_path] = text
    return text


def raise_if_staged_invalid(result: FormValidationResult, register: FactsRegister, staged: StagedFactsChange) -> None:
    extra: list[RuleViolation] = []
    seen: set[str] = set()
    allowed_repl = (set(register.facts) | {p.code for p in staged.proposed}) - {r.code for r in staged.retired}
    for ret in staged.retired:
        if ret.code in seen:
            extra.append(
                RuleViolation(
                    rule_id="duplicate",
                    target=ret.code,
                    detail=f"duplicate retirement for {ret.code}",
                    op_kind="retire",
                    op_id=ret.code,
                )
            )
        else:
            seen.add(ret.code)
        if ret.replaced_by is not None and ret.replaced_by not in allowed_repl:
            extra.append(
                RuleViolation(
                    rule_id="unknown-fact",
                    target=ret.replaced_by,
                    detail=ret.replaced_by,
                    op_kind="retire",
                    op_id=ret.code,
                )
            )
    if not extra:
        raise_if_invalid(result)
        return
    raise_if_invalid(
        FormValidationResult(
            ok=False,
            violations=(*result.violations, *extra),
            granted_exceptions=result.granted_exceptions,
            claim_exceptions=result.claim_exceptions,
        )
    )
