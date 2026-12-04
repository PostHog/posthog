"""Shared CLI file path validation and source-repo resolution helpers."""

from __future__ import annotations

from pathlib import Path

from . import limits
from .codes import load_register, normalize_repo_key, resolve_facts_root
from .git_io import read_text_bounded, resolve_safe_repo_path
from .schema import STAGED_CHANGE_FORMAT_VERSION, FactsRegister, FactsValidationError, FactsWorkspace
from .staged import StagedFactsChange
from .validate import FormValidationResult, RuleViolation, raise_if_invalid


def ensure_staged_run(register: FactsRegister, run_id: str) -> StagedFactsChange:
    existing = register.staged_runs.get(run_id)
    if isinstance(existing, StagedFactsChange):
        return existing
    primary = primary_source_repo_key(register)
    staged = StagedFactsChange(
        version=STAGED_CHANGE_FORMAT_VERSION,
        product=register.product,
        run_id=run_id,
        source_repository=register.repo_slugs.get(primary) if primary else None,
        source_commit_sha=register.repos.get(primary) if primary else None,
    )
    register.staged_runs[run_id] = staged
    return staged


def load_writer_register(workspace: FactsWorkspace, product: str) -> FactsRegister:
    return load_register(
        workspace.facts_dir,
        product,
        include_codes=True,
        include_claims=True,
        triaged_state_json=workspace.triaged_state_json,
    )


def load_check_register(workspace: FactsWorkspace, product: str) -> FactsRegister:
    return load_register(
        workspace.facts_dir,
        product,
        include_codes=False,
        include_claims=True,
        include_seams=False,
        triaged_state_json=workspace.triaged_state_json,
    )


def product_repo_commit(register: FactsRegister, repo: str) -> str:
    pins_raw = register.docsmap_meta.get("pins")
    if not isinstance(pins_raw, dict):
        return ""
    repo_key = normalize_repo_key(repo, register.repos)
    for key in (repo_key, repo):
        val = pins_raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def record_product_commit(register: FactsRegister, repo_key: str, commit: str) -> bool:
    if not repo_key or not commit:
        return False
    changed = register.repos.get(repo_key) != commit
    register.repos[repo_key] = commit
    raw_pins = register.docsmap_meta.get("pins")
    pins_dict: dict[str, object] = dict(raw_pins) if isinstance(raw_pins, dict) else {}
    if pins_dict.get(repo_key) != commit:
        pins_dict[repo_key] = commit
        register.docsmap_meta["pins"] = pins_dict
        changed = True
    return changed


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
    # PR 2's validate_facts catches duplicate retirements and unknown/self replaced_by,
    # while chained retirement targets (replaced_by also retired in the same form) still need a check here.
    retiring_codes = {r.code for r in staged.retired}
    extra: list[RuleViolation] = []
    for ret in staged.retired:
        if (
            ret.replaced_by is not None
            and ret.replaced_by != ret.code
            and ret.replaced_by in retiring_codes
            and ret.replaced_by in register.facts
        ):
            extra.append(
                RuleViolation(
                    rule_id="unknown-fact",
                    target=ret.code,
                    detail=f"{ret.code} replaced_by retiring fact {ret.replaced_by}",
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
