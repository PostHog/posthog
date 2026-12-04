"""Shared zero-trust workspace builders for server `cmd_verify` (publish) and `cmd_settle --merged` (settle)."""

from __future__ import annotations

import json
import base64
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import yaml
from pydantic import TypeAdapter

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration

from ...facts_cli.author_cmd import (
    BindDraftInput,
    BindInput,
    BindOutput,
    ContestInput,
    EditDraftInput,
    EditInput,
    ProposeBatchOutput,
    ProposeDraftInput,
    ProposeInput,
    RetireInput,
    cmd_bind,
    cmd_contest,
    cmd_edit,
    cmd_propose,
    cmd_retire,
)
from ...facts_cli.cli import check_caller_role
from ...facts_cli.codes import load_register, resolve_facts_root
from ...facts_cli.docsmap import normalize_bind_page, resolve_claim_id
from ...facts_cli.git_io import atomic_write_text, load_yaml_if_exists, resolve_safe_repo_path, run_git_safe, yaml_dump
from ...facts_cli.schema import (
    CallerRole,
    ClaimState,
    FactsError,
    FactsRegister,
    FactsWorkspace,
    PinSpec,
    VerifyInput,
    VerifyOutput,
)
from ...facts_cli.settle_cmd import cmd_verify
from ...facts_cli.staged import StagedFactsChange, dump_staged_change, load_staged_change, staged_runs_dir
from ...merge_check.sources import LandedChange, read_diff_by_path
from ..facade.contracts import TriagedFactsState
from . import facts_limits
from .facts_github import diff_facts_files, materialize_product_workspace, read_source_files_at_commit
from .facts_guard import FactsChangeManifest, FactsChangeRefused, validate_safe_run_id
from .product_scope import resolve_repo_key_from_map
from .records import SourceChange
from .server_commit import DocsCommitFailed, base_tree, docs_branch_head
from .writer_change import WriterChange, is_unsafe_path

_triaged_facts_adapter = TypeAdapter(TriagedFactsState)
_DOC_EXTENSIONS = (".md", ".mdx")


@frozen
class VerifiedFactsChange:
    verify_output: VerifyOutput
    rebuilt_change: WriterChange | None = None


def _write_bounded_bytes(root: Path, rel_path: str, raw: bytes, written_total: list[int]) -> None:
    norm = rel_path.lstrip("/")
    if not norm or is_unsafe_path(norm):
        return
    written_total[0] += len(raw)
    if written_total[0] > facts_limits.MAX_MATERIALIZED_WORKSPACE_BYTES:
        raise DocsCommitFailed("materialized facts workspace exceeds MAX_MATERIALIZED_WORKSPACE_BYTES")
    dest = root / norm
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)


def _stamp_product_docsmap_pin(facts_dir: Path, product_slug: str, repo_key: str, source_commit_sha: str) -> None:
    docsmap_file = facts_dir / "data" / f"{product_slug}.docsmap.json"
    if not docsmap_file.is_file():
        return
    try:
        parsed = json.loads(docsmap_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return
    if not isinstance(parsed, dict):
        return
    pins = dict(parsed["pins"]) if isinstance(parsed.get("pins"), dict) else {}
    pins[repo_key] = source_commit_sha
    parsed["pins"] = pins
    atomic_write_text(docsmap_file, json.dumps(parsed, indent=2, ensure_ascii=False) + "\n")


def stamp_server_source_commit(
    facts_dir: Path,
    source_repository: str | None,
    source_commit_sha: str | None,
    *,
    product_slug: str | None = None,
) -> str | None:
    if not source_repository or not source_commit_sha:
        return None
    repos_file = facts_dir / "repos.yml"
    loaded = load_yaml_if_exists(repos_file, facts_limits.MAX_FACTS_BLOB_BYTES, label="repos.yml")
    repos_raw: dict[str, object] = dict(loaded) if isinstance(loaded, dict) else {}
    repos_map = {
        str(k): str(v["repo"])
        for k, v in repos_raw.items()
        if isinstance(v, dict) and isinstance(v.get("repo"), str) and v["repo"]
    }
    repo_key = resolve_repo_key_from_map(repos_map, source_repository)
    existing = repos_raw.get(repo_key)
    repo_slug = (
        str(existing["repo"])
        if isinstance(existing, dict) and isinstance(existing.get("repo"), str) and existing["repo"]
        else source_repository
    )
    repos_raw[repo_key] = {"repo": repo_slug, "commit": source_commit_sha}
    atomic_write_text(repos_file, yaml_dump(repos_raw))
    if product_slug:
        _stamp_product_docsmap_pin(facts_dir, product_slug, repo_key, source_commit_sha)
    return repo_key


def _format_unified_diff(diff_by_path: Mapping[str, str]) -> str:
    chunks: list[str] = []
    for rel_path, patch_text in diff_by_path.items():
        norm_rel = rel_path.lstrip("/")
        if not norm_rel or is_unsafe_path(norm_rel):
            continue
        body = patch_text if patch_text.endswith("\n") else f"{patch_text}\n"
        chunks.append(body if body.startswith("diff --git ") else f"diff --git a/{norm_rel} b/{norm_rel}\n{body}")
    return "".join(chunks)


def _explicit_staged_pin_paths(register: FactsRegister, staged: StagedFactsChange) -> list[str]:
    explicit: list[str] = []
    for prop in staged.proposed:
        explicit.extend(pin.path for pin in prop.pins)
    for edit in staged.updating:
        explicit.extend(pin.path for pin in (*edit.pins, *edit.prev_pins))
        if (live := register.facts.get(edit.code)) is not None:
            explicit.extend(pin.path for pin in live.pins)
    for ret in staged.retired:
        explicit.extend(pin.path for pin in ret.prev_pins)
        if (live := register.facts.get(ret.code)) is not None:
            explicit.extend(pin.path for pin in live.pins)
    return explicit


def _collect_staged_source_paths(
    register: FactsRegister,
    staged: StagedFactsChange,
    diff_by_path: Mapping[str, str],
) -> tuple[str, ...]:
    explicit_pins = _explicit_staged_pin_paths(register, staged)
    register_pinned = {
        norm
        for fact in register.facts.values()
        for pin in fact.pins
        if (norm := pin.path.lstrip("/")) and not is_unsafe_path(norm)
    }
    prefixes_map = register.scope.repo_prefixes if register.scope is not None and register.scope.repo_prefixes else {}
    product_prefixes = tuple(
        prefix.lstrip("/") for prefixes in prefixes_map.values() for prefix in prefixes if prefix.lstrip("/")
    )
    scoped_diff_paths = [
        norm
        for raw in diff_by_path
        if (norm := raw.lstrip("/"))
        and not is_unsafe_path(norm)
        and (
            not product_prefixes
            or norm in register_pinned
            or any(norm.startswith(prefix) for prefix in product_prefixes)
        )
    ]
    ordered = [*explicit_pins, *scoped_diff_paths]
    deduped = list(dict.fromkeys(norm for raw in ordered if (norm := raw.lstrip("/")) and not is_unsafe_path(norm)))
    return tuple(deduped[: facts_limits.MAX_PRECHECK_SOURCE_FILES])


def _materialize_source_and_diff(
    tmp_root: Path,
    *,
    source_gh: GitHubIntegration | None,
    source_repository: str | None,
    source_commit_sha: str | None,
    repo_key: str | None,
    register: FactsRegister,
    staged: StagedFactsChange,
    written_total: list[int],
) -> tuple[dict[str, Path], Path | None]:
    if source_gh is None or not source_repository or not source_commit_sha:
        return {}, None
    landed = LandedChange(repository=source_repository, after=source_commit_sha, pull_request_number=0)
    diff_by_path = read_diff_by_path(source_gh, landed, max_diff_bytes=facts_limits.MAX_PRECHECK_DIFF_BYTES)
    diff_path = tmp_root / "source.patch"
    diff_path.write_text(_format_unified_diff(diff_by_path), encoding="utf-8")

    wanted_paths = _collect_staged_source_paths(register, staged, diff_by_path)
    source_texts = read_source_files_at_commit(
        source_gh,
        source_repository,
        source_commit_sha,
        wanted_paths,
        max_text_bytes=facts_limits.MAX_SOURCE_FILE_BYTES,
    )
    source_dir = tmp_root / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, text in sorted(source_texts.items()):
        _write_bounded_bytes(source_dir, rel_path, text.encode("utf-8"), written_total)

    short_repo = source_repository.rsplit("/", 1)[-1]
    source_dirs: dict[str, Path] = {source_repository: source_dir, short_repo: source_dir}
    if repo_key:
        source_dirs[repo_key] = source_dir
    return source_dirs, diff_path


def _collect_docs_paths(
    register: FactsRegister,
    staged: StagedFactsChange,
    writer_change: WriterChange | None,
    *,
    include_contradicted: bool,
) -> frozenset[str]:
    paths: set[str] = set()
    if writer_change is not None:
        paths.update(p for p in writer_change.paths if p.lower().endswith(_DOC_EXTENSIONS))
    for binding in staged.bindings:
        if binding.page:
            norm_page, _ = normalize_bind_page(register, binding.page)
            paths.add(norm_page)
    for rem in staged.removed_claims:
        if (cid := resolve_claim_id(register, rem.claim_id)) is not None and register.claims[cid].page:
            paths.add(register.claims[cid].page)
    if include_contradicted:
        for claim in register.claims.values():
            if claim.state == ClaimState.CONTRADICTED and claim.page:
                paths.add(claim.page)
    return frozenset(norm for raw in paths if (norm := raw.lstrip("/")) and not is_unsafe_path(norm))


def _init_base_docs_commit(docs_dir: Path) -> str:
    commands = (
        ("-C", str(docs_dir), "init", "-q"),
        ("-C", str(docs_dir), "add", "-A"),
        (
            "-C",
            str(docs_dir),
            "-c",
            "user.name=kw",
            "-c",
            "user.email=kw@posthog.local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--no-gpg-sign",
            "--allow-empty",
            "-m",
            "base",
        ),
        ("-C", str(docs_dir), "rev-parse", "HEAD"),
    )
    last_stdout = ""
    for args in commands:
        proc = run_git_safe(args, clean_git_env=True)
        if proc.returncode != 0:
            raise DocsCommitFailed(f"knowledge writer failed to initialize server verify docs commit: {proc.stderr}")
        last_stdout = proc.stdout.strip()
    return last_stdout


def _materialize_verify_docs_dir(
    tmp_root: Path,
    *,
    docs_gh: GitHubIntegration,
    docs_repository: str,
    docs_base_sha: str,
    doc_paths: frozenset[str],
    writer_change: WriterChange | None,
    written_total: list[int],
) -> tuple[Path, str]:
    docs_dir = tmp_root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    if doc_paths:
        tree = base_tree(
            docs_gh,
            docs_repository,
            docs_base_sha,
            doc_paths,
            max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
        )
        for rel_path, text in sorted(tree.texts.items()):
            if text is not None:
                _write_bounded_bytes(docs_dir, rel_path, text.encode("utf-8"), written_total)

    local_docs_base_sha = _init_base_docs_commit(docs_dir)
    if writer_change is not None:
        for rel_path, raw in sorted(writer_change.written.items()):
            if rel_path.lower().endswith(_DOC_EXTENSIONS):
                _write_bounded_bytes(docs_dir, rel_path, raw, written_total)
        for rel_path in sorted(writer_change.deleted):
            norm = rel_path.lstrip("/")
            if norm.lower().endswith(_DOC_EXTENSIONS) and not is_unsafe_path(norm):
                (docs_dir / norm).unlink(missing_ok=True)
    return docs_dir, local_docs_base_sha


def _replay_fact_mutations(
    rebuild_ws: FactsWorkspace,
    staged: StagedFactsChange,
    product_slug: str,
    run_id: str,
    diff_path: Path | None,
) -> None:
    if staged.updating:
        cmd_edit(
            rebuild_ws,
            EditInput(
                product=product_slug,
                run_id=run_id,
                edits=tuple(
                    EditDraftInput(
                        code=edit.code,
                        summary=edit.summary,
                        pins=tuple(
                            PinSpec(repo=p.repo, path=p.path, symbol=p.symbol, quote=p.quote) for p in edit.pins
                        ),
                        ports=edit.ports,
                    )
                    for edit in staged.updating
                ),
                diff_path=diff_path,
                batch=True,
            ),
        )
    if staged.proposed:
        prop_res = cmd_propose(
            rebuild_ws,
            ProposeInput(
                product=product_slug,
                run_id=run_id,
                facts=tuple(
                    ProposeDraftInput(
                        surface=prop.surface,
                        summary=prop.summary,
                        pins=tuple(
                            PinSpec(repo=p.repo, path=p.path, symbol=p.symbol, quote=p.quote) for p in prop.pins
                        ),
                        flag=prop.flag,
                        ports=prop.ports,
                    )
                    for prop in staged.proposed
                ),
                diff_path=diff_path,
                batch=True,
            ),
        )
        if not isinstance(prop_res, ProposeBatchOutput) or [f.code for f in prop_res.facts] != [
            p.code for p in staged.proposed
        ]:
            raise FactsChangeRefused("tampered_facts_files")
    for ret in staged.retired:
        cmd_retire(
            rebuild_ws,
            RetireInput(
                product=product_slug,
                code=ret.code,
                reason=ret.reason,
                replaced_by=ret.replaced_by,
                run_id=run_id,
            ),
        )


def _replay_claim_mutations(
    rebuild_ws: FactsWorkspace,
    staged: StagedFactsChange,
    product_slug: str,
    run_id: str,
) -> None:
    for exc in staged.exceptions:
        cmd_contest(
            rebuild_ws,
            ContestInput(product=product_slug, run_id=run_id, rule=exc.rule, target=exc.target, why=exc.why),
        )
    for rem in staged.removed_claims:
        cmd_bind(
            rebuild_ws,
            BindInput(
                product=product_slug,
                page="",
                run_id=run_id,
                bindings=(BindDraftInput(claim_id=rem.claim_id, removed=True, why=rem.why),),
            ),
        )
    for binding in staged.bindings:
        bind_res = cmd_bind(
            rebuild_ws,
            BindInput(
                product=product_slug,
                page=binding.page,
                run_id=run_id,
                bindings=(
                    BindDraftInput(
                        line=binding.line,
                        claim_id=binding.claim_id if binding.existed_before_run else None,
                        codes=binding.codes,
                        prose=binding.prose_ref,
                        why=binding.why,
                        structural=binding.structural,
                        rule=binding.rule,
                    ),
                ),
            ),
        )
        if isinstance(bind_res, BindOutput) and bind_res.claim_id != binding.claim_id:
            raise FactsChangeRefused("tampered_facts_files")


def _rebuild_verified_facts_change(
    tmp_root: Path,
    *,
    before_files: Mapping[str, bytes],
    staged: StagedFactsChange,
    product_slug: str,
    run_id: str,
    docs_dir: Path,
    source_dirs: Mapping[str, Path],
    diff_path: Path | None,
    server_triaged_json: str | None,
) -> WriterChange | None:
    has_mutations = bool(
        staged.updating
        or staged.proposed
        or staged.retired
        or staged.exceptions
        or staged.removed_claims
        or staged.bindings
    )
    if not has_mutations:
        return None
    rebuild_dir = tmp_root / "rebuild"
    rebuild_dir.mkdir(parents=True, exist_ok=True)
    written_total = [0]
    for rel_path, content in sorted(before_files.items()):
        _write_bounded_bytes(rebuild_dir, rel_path, content, written_total)
    rebuild_ws = FactsWorkspace(
        facts_dir=resolve_facts_root(rebuild_dir),
        docs_dir=docs_dir,
        source_dirs=source_dirs,
        role=CallerRole.WRITER,
        run_id=run_id,
        triaged_state_json=server_triaged_json,
    )
    try:
        _replay_fact_mutations(rebuild_ws, staged, product_slug, run_id, diff_path)
        _replay_claim_mutations(rebuild_ws, staged, product_slug, run_id)
    except FactsError as err:
        raise FactsChangeRefused("tampered_facts_files") from err
    return diff_facts_files(rebuild_dir, before_files)


def _normalize_codes_retire_dates(raw_bytes: bytes, retired_codes: frozenset[str]) -> object:
    try:
        parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(parsed, dict):
        return None
    retired_leaves = parsed.get("retiredLeaves")
    if isinstance(retired_leaves, list):
        for entry in retired_leaves:
            if isinstance(entry, dict) and entry.get("code") in retired_codes and "date" in entry:
                entry["date"] = "<normalized>"
    return parsed


def _assert_manifest_files_match_rebuilt(
    manifest: FactsChangeManifest | None,
    staged: StagedFactsChange,
    rebuilt: WriterChange | None,
    product_slug: str,
) -> None:
    if manifest is not None:
        manifest_written: Mapping[str, bytes] = manifest.written
        manifest_deleted = manifest.deleted
    else:
        manifest_written = {f.path: base64.b64decode(f.content_b64) for f in staged.files if f.status != "deleted"}
        manifest_deleted = frozenset(f.path for f in staged.files if f.status == "deleted")
    expected_written = dict(rebuilt.written) if rebuilt is not None else {}
    expected_deleted = rebuilt.deleted if rebuilt is not None else frozenset()
    if manifest_deleted != expected_deleted or set(manifest_written) != set(expected_written):
        raise FactsChangeRefused("tampered_facts_files")
    codes_rel = f"facts/data/{product_slug}.codes.yml"
    retired_codes = frozenset(r.code for r in staged.retired)
    for path, expected_bytes in expected_written.items():
        actual_bytes = manifest_written[path]
        if actual_bytes == expected_bytes:
            continue
        if (
            path == codes_rel
            and retired_codes
            and _normalize_codes_retire_dates(actual_bytes, retired_codes)
            == _normalize_codes_retire_dates(expected_bytes, retired_codes)
        ):
            continue
        raise FactsChangeRefused("tampered_facts_files")


def verify_two_repo_staged_change(
    *,
    raw_facts: bytes,
    writer_change: WriterChange | None,
    facts_github: GitHubIntegration,
    docs_gh: GitHubIntegration,
    source_gh: GitHubIntegration | None,
    facts_repository: str,
    docs_repository: str,
    product_slug: str,
    run_id: str,
    facts_base_sha: str,
    docs_base_sha: str | None,
    source_change: SourceChange,
    triaged_facts: TriagedFactsState | None,
    manifest: FactsChangeManifest | None = None,
) -> VerifiedFactsChange:
    safe_run_id = validate_safe_run_id(run_id)
    if not docs_base_sha:
        raise FactsChangeRefused("must:docs-base-present")
    with tempfile.TemporaryDirectory(prefix="kw-facts-verify-") as tmp:
        tmp_root = Path(tmp)
        staged_path = tmp_root / "facts-change.json"
        staged_path.write_bytes(raw_facts)
        try:
            staged = load_staged_change(staged_path)
        except FactsError as err:
            raise FactsChangeRefused(f"verify_refused:{err}") from err

        written_total = [0]
        with materialize_product_workspace(
            facts_github,
            facts_repository,
            facts_base_sha,
            product_slug,
            include_codes=True,
        ) as (facts_repo_dir, before_files):
            facts_dir = resolve_facts_root(facts_repo_dir)
            repo_key = stamp_server_source_commit(
                facts_dir, source_change.repository, source_change.commit_sha, product_slug=product_slug
            )
            server_triaged_json = (
                _triaged_facts_adapter.dump_json(triaged_facts).decode("utf-8") if triaged_facts is not None else None
            )
            try:
                register = load_register(
                    facts_dir,
                    product_slug,
                    include_codes=True,
                    include_claims=True,
                    triaged_state_json=server_triaged_json,
                )
            except FactsError as err:
                raise FactsChangeRefused(f"verify_refused:{err}") from err

            source_dirs, diff_path = _materialize_source_and_diff(
                tmp_root,
                source_gh=source_gh,
                source_repository=source_change.repository,
                source_commit_sha=source_change.commit_sha,
                repo_key=repo_key,
                register=register,
                staged=staged,
                written_total=written_total,
            )
            doc_paths = _collect_docs_paths(register, staged, writer_change, include_contradicted=True)
            docs_dir, local_docs_base_sha = _materialize_verify_docs_dir(
                tmp_root,
                docs_gh=docs_gh,
                docs_repository=docs_repository,
                docs_base_sha=docs_base_sha,
                doc_paths=doc_paths,
                writer_change=writer_change,
                written_total=written_total,
            )
            workspace = FactsWorkspace(
                facts_dir=facts_dir,
                docs_dir=docs_dir,
                source_dirs=source_dirs,
                role=CallerRole.SERVER,
                run_id=safe_run_id,
                triaged_state_json=server_triaged_json,
            )
            try:
                check_caller_role(workspace.role, "verify")
                verify_out = cmd_verify(
                    workspace,
                    VerifyInput(
                        product=product_slug,
                        run_id=safe_run_id,
                        staged_path=staged_path,
                        diff_path=diff_path,
                        docs_base=local_docs_base_sha,
                    ),
                )
            except FactsError as err:
                raise FactsChangeRefused(f"verify_refused:{err}") from err

            rebuilt = _rebuild_verified_facts_change(
                tmp_root,
                before_files=before_files,
                staged=staged,
                product_slug=product_slug,
                run_id=safe_run_id,
                docs_dir=docs_dir,
                source_dirs=source_dirs,
                diff_path=diff_path,
                server_triaged_json=server_triaged_json,
            )
            _assert_manifest_files_match_rebuilt(manifest, staged, rebuilt, product_slug)
            return VerifiedFactsChange(verify_output=verify_out, rebuilt_change=rebuilt)


def conflict_aware_triaged_json(
    live_register: FactsRegister,
    staged: StagedFactsChange,
    triaged_facts: TriagedFactsState | None,
) -> str | None:
    if triaged_facts is None:
        return None
    conflicting: set[str] = set()
    for edit in staged.updating:
        if not edit.prev_pins or (live := live_register.facts.get(edit.code)) is None:
            continue
        live_pins = live.prev_pins if (live.run_id == staged.run_id and live.prev_pins) else live.pins
        if live_pins != edit.prev_pins:
            conflicting.add(edit.code)
    effective = (
        replace(
            triaged_facts,
            recheck_facts=tuple(c for c in triaged_facts.recheck_facts if c not in conflicting),
            stale_facts=tuple(c for c in triaged_facts.stale_facts if c not in conflicting),
            gone_facts=tuple(c for c in triaged_facts.gone_facts if c not in conflicting),
        )
        if conflicting
        else triaged_facts
    )
    return _triaged_facts_adapter.dump_json(effective).decode("utf-8")


@contextmanager
def prepare_merged_settle_workspace(
    *,
    facts_dir: Path,
    staged: StagedFactsChange,
    product_slug: str,
    run_id: str,
    docs_gh: GitHubIntegration | None,
    docs_repository: str,
    merge_commit_sha: str | None,
    source_gh: GitHubIntegration | None,
    source_repository: str | None,
    source_commit_sha: str | None,
    triaged_facts: TriagedFactsState | None,
) -> Iterator[tuple[FactsWorkspace, Path | None]]:
    safe_run_id = validate_safe_run_id(run_id)
    runs_dir = staged_runs_dir(facts_dir, product_slug)
    runs_dir.mkdir(parents=True, exist_ok=True)
    staged_run_file = resolve_safe_repo_path(runs_dir, f"{safe_run_id}.json")
    dump_staged_change(staged, staged_run_file)
    try:
        live_register = load_register(facts_dir, product_slug, include_codes=True, include_claims=True)
        server_triaged_json = conflict_aware_triaged_json(live_register, staged, triaged_facts)
        repo_key = stamp_server_source_commit(
            facts_dir, source_repository, source_commit_sha, product_slug=product_slug
        )

        with tempfile.TemporaryDirectory(prefix="kw-facts-settle-merged-") as tmp:
            tmp_root = Path(tmp)
            written_total = [0]
            docs_dir = tmp_root / "docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            doc_paths = _collect_docs_paths(live_register, staged, None, include_contradicted=False)
            if doc_paths and docs_gh is not None:
                merged_docs_sha = merge_commit_sha or docs_branch_head(docs_gh, docs_repository)
                if merged_docs_sha:
                    tree = base_tree(
                        docs_gh,
                        docs_repository,
                        merged_docs_sha,
                        doc_paths,
                        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
                    )
                    for rel_path, text in sorted(tree.texts.items()):
                        if text is not None:
                            _write_bounded_bytes(docs_dir, rel_path, text.encode("utf-8"), written_total)

            source_dirs, diff_path = _materialize_source_and_diff(
                tmp_root,
                source_gh=source_gh,
                source_repository=source_repository,
                source_commit_sha=source_commit_sha,
                repo_key=repo_key,
                register=live_register,
                staged=staged,
                written_total=written_total,
            )
            yield (
                FactsWorkspace(
                    facts_dir=facts_dir,
                    docs_dir=docs_dir,
                    source_dirs=source_dirs,
                    role=CallerRole.SERVER,
                    run_id=safe_run_id,
                    triaged_state_json=server_triaged_json,
                ),
                diff_path,
            )
    finally:
        staged_run_file.unlink(missing_ok=True)
