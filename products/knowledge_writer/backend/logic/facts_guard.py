"""Server-side validation and monotonic code guard for untrusted `facts-change.json` artifacts."""

from __future__ import annotations

import re
import json
import base64
import binascii
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import yaml

from ...facts_cli.schema import CODE_RE, STRUCT_CODE_RE, FactsValidationError
from ...facts_cli.staged import (
    STAGED_CHANGE_FORMAT_VERSION,
    SUPPORTED_STAGED_CHANGE_VERSIONS,
    _check_optional_list as _check_staged_optional_list,
)
from . import facts_limits
from .docs_pages import (
    PatchMismatch,
    ancestor_directories,
    changed_file_entry,
    changed_file_status,
    decoded_text,
    is_editable_base_mode,
)

FACTS_CHANGE_ARTIFACT_NAME = "facts-change.json"
MAX_FACTS_CHANGE_BYTES = facts_limits.MAX_FACTS_CHANGE_BYTES
MAX_FACTS_FILE_BYTES = facts_limits.MAX_FACTS_FILE_BYTES
MAX_FACTS_CHANGED_FILES = facts_limits.MAX_FACTS_CHANGED_FILES
MAX_PATH_BYTES = facts_limits.MAX_FACTS_PATH_BYTES
DIRECTORY_MODE = 0o040000

PROTECTED_FACTS_ROOT_FILES = frozenset({"repos.yml", "public-tools.yml"})
VALID_BRANCH_OUTCOMES = frozenset({"pin_bump", "facts_only", "facts_and_docs"})
SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9-]+$")
_STAGED_LIST_KEYS = (
    "proposed",
    "updating",
    "retired",
    "bindings",
    "contradicted_claims",
    "removed_claims",
    "exceptions",
)


class TreeEntryLike(Protocol):
    @property
    def mode(self) -> int: ...

    @property
    def oid(self) -> str: ...


class TreeLike(Protocol):
    @property
    def entries(self) -> Mapping[str, TreeEntryLike | None]: ...

    @property
    def texts(self) -> Mapping[str, str | None]: ...


class FactsChangeRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsVerifiedQuote:
    code: str
    repo: str
    path: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsChangeSummary:
    bumped_pins: int = 0
    updated_facts: tuple[str, ...] = ()
    retired_facts: tuple[str, ...] = ()
    minted_facts: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsChangeManifest:
    version: int
    product: str
    base_sha: str
    source_repository: str | None
    source_commit_sha: str | None
    branch_outcome: str
    summary: FactsChangeSummary
    verified_quotes: tuple[FactsVerifiedQuote, ...]
    written: Mapping[str, bytes]
    deleted: frozenset[str]
    patches: Mapping[str, str]
    run_id: str | None = None
    has_staged_mutations: bool = False

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(self.written) | self.deleted


def validate_safe_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or not SAFE_RUN_ID_RE.fullmatch(run_id):
        raise FactsChangeRefused("invalid_run_id")
    return run_id


def _strict_int(value: object, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise FactsChangeRefused("manifest_unreadable")


def _check_artifact_entry_size(
    artifact_entry: Mapping[str, object] | None,
    max_bytes: int,
    too_large_exc: Callable[[], Exception],
) -> None:
    if artifact_entry is None:
        return
    for key in ("size", "size_bytes"):
        raw_size = artifact_entry.get(key)
        if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > max_bytes:
            raise too_large_exc()


def read_artifact_bytes_bounded(
    run_id: UUID,
    task_id: UUID,
    team_id: int,
    *,
    artifact_entry: Mapping[str, object] | None,
    storage_path: str,
    max_bytes: int,
    too_large_exc: Callable[[], Exception],
) -> bytes:
    """Enforce SeaweedFS artifact byte caps before reading bytes into worker memory."""
    _check_artifact_entry_size(artifact_entry, max_bytes, too_large_exc)

    from posthog.storage import object_storage  # noqa: PLC0415 - keep facts_guard Django-free at import time

    head = object_storage.head_object(storage_path)
    if isinstance(head, dict):
        content_length = head.get("ContentLength")
        if isinstance(content_length, int) and not isinstance(content_length, bool) and content_length > max_bytes:
            raise too_large_exc()

    from products.tasks.backend.facade import api as tasks_facade  # noqa: PLC0415 - keep facts_guard Django-free

    from .server_commit import DocsCommitFailed  # noqa: PLC0415 - keep facts_guard Django-free

    raw_bytes, _, err = tasks_facade.read_task_run_artifact(run_id, task_id, team_id, storage_path=storage_path)
    if raw_bytes is None:
        raise DocsCommitFailed(f"knowledge writer could not read artifact {storage_path}: {err}")
    if len(raw_bytes) > max_bytes:
        raise too_large_exc()
    return raw_bytes


def _is_unsafe_path(path: str) -> bool:
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        return True
    if not path or path.startswith("/") or len(encoded) > facts_limits.MAX_FACTS_PATH_BYTES:
        return True
    if "\\" in path or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return True
    return any(segment in ("", ".", "..") or segment.lower() == ".git" for segment in path.split("/"))


def _has_colliding_paths(paths: list[str]) -> bool:
    return len({path.casefold() for path in paths}) != len(paths)


def protected_facts_paths(product: str) -> frozenset[str]:
    return frozenset(
        {
            "facts/repos.yml",
            "facts/public-tools.yml",
            f"facts/data/{product}.codes.yml",
            f"facts/data/{product}.docsmap.json",
            f"facts/data/{product}.reach.json",
            f"facts/outline/{product}/tool.yml",
        }
    )


def _is_allowed_product_path(path: str, product: str) -> bool:
    if path in (
        "facts/repos.yml",
        f"facts/data/{product}.codes.yml",
        f"facts/data/{product}.docsmap.json",
        f"facts/data/{product}.reach.json",
    ):
        return True
    for prefix, ext in ((f"facts/outline/{product}/", ".yml"), (f"facts/facts/{product}/", ".jsonl")):
        if path.startswith(prefix):
            rem = path[len(prefix) :]
            return bool(rem) and "/" not in rem and rem.endswith(ext)
    return False


class _UniqueKeySafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.YAMLError(f"Duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _strict_yaml_load(text: str) -> object:
    try:
        return yaml.load(text, Loader=_UniqueKeySafeLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as err:
        raise FactsChangeRefused("invalid_facts_schema") from err


def facts_change_artifact(artifacts: list) -> dict | None:
    candidates = [
        artifact
        for artifact in artifacts
        if isinstance(artifact, dict)
        and artifact.get("name") == FACTS_CHANGE_ARTIFACT_NAME
        and artifact.get("type") == "output"
        and artifact.get("source") == "agent_output"
        and isinstance(artifact.get("storage_path"), str)
        and not artifact.get("dismissed_at")
    ]
    return max(candidates, key=lambda artifact: str(artifact.get("uploaded_at", "")), default=None)


def _decode_b64_file(raw_b64: object) -> bytes:
    if not isinstance(raw_b64, str):
        raise FactsChangeRefused("manifest_unreadable")
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as err:
        raise FactsChangeRefused("manifest_unreadable") from err
    if len(decoded) > facts_limits.MAX_FACTS_FILE_BYTES:
        raise FactsChangeRefused("change_too_large")
    return decoded


def _parse_summary(raw_summary: object) -> FactsChangeSummary:
    if raw_summary is None:
        return FactsChangeSummary()
    if not isinstance(raw_summary, dict):
        raise FactsChangeRefused("manifest_unreadable")
    upd = raw_summary.get("updated_facts")
    ret = raw_summary.get("retired_facts")
    mnt = raw_summary.get("minted_facts")
    return FactsChangeSummary(
        bumped_pins=_strict_int(raw_summary.get("bumped_pins"), default=0),
        updated_facts=tuple(str(c) for c in upd) if isinstance(upd, list) else (),
        retired_facts=tuple(str(c) for c in ret) if isinstance(ret, list) else (),
        minted_facts=tuple(str(c) for c in mnt) if isinstance(mnt, list) else (),
    )


def _parse_quotes(raw_quotes: object) -> tuple[FactsVerifiedQuote, ...]:
    if not isinstance(raw_quotes, list):
        return ()
    return tuple(
        FactsVerifiedQuote(
            code=item["code"],
            repo=item["repo"],
            path=item["path"],
            quote=item["quote"],
        )
        for item in raw_quotes
        if isinstance(item, dict)
        and isinstance(item.get("code"), str)
        and isinstance(item.get("repo"), str)
        and isinstance(item.get("path"), str)
        and isinstance(item.get("quote"), str)
    )


@dataclass(frozen=True, kw_only=True, slots=True)
class _ParsedManifestFiles:
    written: dict[str, bytes]
    deleted: frozenset[str]
    patches: dict[str, str]


def _parse_manifest_files(files_raw: list[object]) -> _ParsedManifestFiles:
    if len(files_raw) > facts_limits.MAX_FACTS_CHANGED_FILES:
        raise FactsChangeRefused("too_many_changed_files")
    written: dict[str, bytes] = {}
    deleted: set[str] = set()
    patches: dict[str, str] = {}
    listed_paths: list[str] = []
    for entry in files_raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise FactsChangeRefused("manifest_unreadable")
        path = entry["path"]
        if _is_unsafe_path(path):
            raise FactsChangeRefused("disallowed_facts_path")
        listed_paths.append(path)
        status = str(entry.get("status") or "modified")
        if status == "deleted":
            deleted.add(path)
        elif status in ("added", "modified"):
            written[path] = _decode_b64_file(entry.get("content_b64"))
            patch_val = entry.get("patch")
            if isinstance(patch_val, str):
                patches[path] = patch_val
        else:
            raise FactsChangeRefused("manifest_unreadable")
    if _has_colliding_paths(listed_paths):
        raise FactsChangeRefused("disallowed_facts_path")
    return _ParsedManifestFiles(written=written, deleted=frozenset(deleted), patches=patches)


def _validate_staged_section(staged_raw: object) -> bool:
    if staged_raw is None:
        return False
    if not isinstance(staged_raw, dict):
        raise FactsChangeRefused("manifest_unreadable")
    try:
        for key in _STAGED_LIST_KEYS:
            _check_staged_optional_list(staged_raw, key)
    except FactsValidationError as err:
        raise FactsChangeRefused("manifest_unreadable") from err
    return True


def _resolve_manifest_version(raw_version: object) -> int:
    version = _strict_int(raw_version, default=STAGED_CHANGE_FORMAT_VERSION)
    if version not in SUPPORTED_STAGED_CHANGE_VERSIONS:
        raise FactsChangeRefused("unsupported_manifest_version")
    return version


def parse_facts_change(raw: bytes) -> FactsChangeManifest:
    if len(raw) > facts_limits.MAX_FACTS_CHANGE_BYTES:
        raise FactsChangeRefused("change_too_large")
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as err:
        raise FactsChangeRefused("manifest_unreadable") from err
    if not isinstance(manifest, dict):
        raise FactsChangeRefused("manifest_unreadable")

    version = _resolve_manifest_version(manifest.get("version"))
    raw_outcome = manifest.get("branch_outcome")
    outcome = "facts_and_docs" if raw_outcome is None else raw_outcome
    product = manifest.get("product")
    base_sha = manifest.get("base_sha")
    files_raw = manifest.get("files")
    if (
        not isinstance(outcome, str)
        or outcome not in VALID_BRANCH_OUTCOMES
        or not isinstance(product, str)
        or not product
        or not isinstance(base_sha, str)
        or not isinstance(files_raw, list)
    ):
        raise FactsChangeRefused("manifest_unreadable")

    parsed_files = _parse_manifest_files(files_raw)
    has_staged_mutations = _validate_staged_section(manifest.get("staged"))
    src_repo = manifest.get("source_repository")
    src_sha = manifest.get("source_commit_sha")
    raw_run_id = manifest.get("run_id")
    run_id = validate_safe_run_id(raw_run_id) if raw_run_id is not None else None
    return FactsChangeManifest(
        version=version,
        product=product,
        base_sha=base_sha,
        source_repository=str(src_repo) if isinstance(src_repo, str) else None,
        source_commit_sha=str(src_sha) if isinstance(src_sha, str) else None,
        branch_outcome=outcome,
        summary=_parse_summary(manifest.get("summary")),
        verified_quotes=_parse_quotes(manifest.get("verified_quotes")),
        written=parsed_files.written,
        deleted=parsed_files.deleted,
        patches=parsed_files.patches,
        run_id=run_id,
        has_staged_mutations=has_staged_mutations,
    )


def _is_absent_or_dir(entry: TreeEntryLike | None) -> bool:
    return entry is None or entry.mode == DIRECTORY_MODE


def _validate_repos_yml(text: str) -> None:
    parsed = _strict_yaml_load(text)
    if not isinstance(parsed, dict):
        raise FactsChangeRefused("invalid_facts_schema")
    for k, v in parsed.items():
        if str(k) == "codeReferencedHash":
            if v is not None and not isinstance(v, str):
                raise FactsChangeRefused("invalid_facts_schema")
            continue
        if not isinstance(v, dict) or not isinstance(v.get("repo"), str) or not isinstance(v.get("commit"), str):
            raise FactsChangeRefused("invalid_facts_schema")


def _validate_jsonl_shard(expected_product: str, text: str) -> None:
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as err:
            raise FactsChangeRefused("invalid_facts_schema") from err
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("fact_code"), str)
            or not row["fact_code"]
            or row.get("product") != expected_product
        ):
            raise FactsChangeRefused("invalid_facts_schema")


def _parse_json_dict(text: str) -> dict[object, object]:
    try:
        parsed = json.loads(text)
    except ValueError as err:
        raise FactsChangeRefused("invalid_facts_schema") from err
    if not isinstance(parsed, dict):
        raise FactsChangeRefused("invalid_facts_schema")
    return parsed


def _validate_single_file_schema(expected_product: str, path: str, text: str) -> None:
    codes_rel = f"facts/data/{expected_product}.codes.yml"
    outline_prefix = f"facts/outline/{expected_product}/"
    if path == "facts/repos.yml":
        _validate_repos_yml(text)
    elif path == codes_rel or (path.startswith(outline_prefix) and path.endswith(".yml")):
        if not isinstance(_strict_yaml_load(text), dict):
            raise FactsChangeRefused("invalid_facts_schema")
    elif path == f"facts/data/{expected_product}.docsmap.json":
        if not isinstance(_parse_json_dict(text).get("pages"), list):
            raise FactsChangeRefused("invalid_facts_schema")
    elif path == f"facts/data/{expected_product}.reach.json":
        _parse_json_dict(text)
    elif path.startswith(f"facts/facts/{expected_product}/") and path.endswith(".jsonl"):
        _validate_jsonl_shard(expected_product, text)


def _validate_file_schemas(expected_product: str, head_by_path: Mapping[str, str]) -> None:
    for path, text in head_by_path.items():
        _validate_single_file_schema(expected_product, path, text)


def _extract_codes_sets(
    codes_dict: Mapping[object, object],
) -> tuple[set[str], dict[str, dict[object, object]]]:
    live_struct = codes_dict.get("live")
    live_leaves = codes_dict.get("leaves")
    ret_struct = codes_dict.get("retired")
    ret_leaves = codes_dict.get("retiredLeaves", [])
    if not isinstance(live_struct, dict) or not isinstance(live_leaves, dict):
        raise FactsChangeRefused("invalid_facts_schema")
    if not isinstance(ret_struct, list) or not isinstance(ret_leaves, list):
        raise FactsChangeRefused("invalid_facts_schema")

    live = {str(c) for c in (*live_struct.keys(), *live_leaves.keys())}
    all_retired: dict[str, dict[object, object]] = {}
    for entry in (*ret_struct, *ret_leaves):
        if not isinstance(entry, dict) or not isinstance(entry.get("code"), str) or not entry["code"]:
            raise FactsChangeRefused("invalid_facts_schema")
        all_retired[str(entry["code"])] = entry
    return live, all_retired


def _code_namespace_and_num(code: str, expected_prefix: str) -> tuple[str, int]:
    leaf = CODE_RE.match(code)
    if leaf is not None:
        pref, surf, kind, digits = leaf.groups()
        if pref != expected_prefix:
            raise FactsChangeRefused("non_monotonic_code_mint")
        return f"{pref}-{surf}-{kind}", int(digits)
    struct = STRUCT_CODE_RE.match(code)
    if struct is not None:
        pref, ch_digits, sec_digits = struct.groups()
        if pref != expected_prefix:
            raise FactsChangeRefused("non_monotonic_code_mint")
        if sec_digits is None:
            return f"{pref}-CH", int(ch_digits)
        return f"{pref}-{ch_digits}.SEC", int(sec_digits)
    raise FactsChangeRefused("non_monotonic_code_mint")


def _verify_tombstones_and_drops(
    base_live: set[str],
    base_retired: Mapping[str, Mapping[object, object]],
    head_live: set[str],
    head_retired: Mapping[str, Mapping[object, object]],
) -> None:
    if head_live & set(base_retired) or not (set(base_retired) <= set(head_retired)):
        raise FactsChangeRefused("code_resurrected")
    for code, base_tomb in base_retired.items():
        head_tomb = head_retired[code]
        if base_tomb.get("date") != head_tomb.get("date") or base_tomb.get("op") != head_tomb.get("op"):
            raise FactsChangeRefused("code_resurrected")

    dropped_live = base_live - head_live
    if not (dropped_live <= (set(head_retired) - set(base_retired))):
        raise FactsChangeRefused("silent_code_drop")
    for code in dropped_live:
        tomb = head_retired[code]
        reason = tomb.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise FactsChangeRefused("silent_code_drop")
        to_list = tomb.get("to")
        if isinstance(to_list, list) and any(not isinstance(r, str) or r not in head_live for r in to_list):
            raise FactsChangeRefused("dangling_fact_reference")


def _guard_codes_invariants(
    base_codes_text: str | None,
    head_codes_text: str | None,
    product_prefix: str,
) -> set[str]:
    base_obj = _strict_yaml_load(base_codes_text) if base_codes_text else None
    head_src = head_codes_text if head_codes_text is not None else base_codes_text
    head_obj = _strict_yaml_load(head_src) if head_src else None
    if not isinstance(head_obj, dict):
        return set()

    head_live, head_retired = _extract_codes_sets(head_obj)
    if head_live & set(head_retired):
        raise FactsChangeRefused("code_resurrected")
    if not isinstance(base_obj, dict):
        return head_live

    base_live, base_retired = _extract_codes_sets(base_obj)
    _verify_tombstones_and_drops(base_live, base_retired, head_live, head_retired)

    max_by_ns: dict[str, int] = {}
    for existing in base_live | set(base_retired):
        ns, num = _code_namespace_and_num(existing, product_prefix)
        max_by_ns[ns] = max(max_by_ns.get(ns, -1), num)
    for minted in sorted(head_live - base_live):
        ns, num = _code_namespace_and_num(minted, product_prefix)
        if num <= max_by_ns.get(ns, -1):
            raise FactsChangeRefused("non_monotonic_code_mint")
    return head_live


def _outline_refs_from_chapter(raw_text: str, head_live: set[str]) -> set[str]:
    ch_doc = _strict_yaml_load(raw_text)
    sections = ch_doc.get("sections") if isinstance(ch_doc, dict) else None
    if not isinstance(sections, list):
        return set()
    found: set[str] = set()
    for sec in sections:
        skey = sec.get("key") if isinstance(sec, dict) else None
        refs = sec.get("refs") if isinstance(sec, dict) else None
        if not isinstance(skey, str) or not skey or not isinstance(refs, list):
            continue
        for idx, ref in enumerate(refs):
            if isinstance(ref, dict):
                code = ref.get("code") or ref.get("factCode") or ref.get("id")
                if isinstance(code, str) and code in head_live:
                    found.add(f"{skey}#{idx + 1}")
    return found


def _collect_valid_outline_refs(
    expected_product: str,
    tree_texts: Mapping[str, str | None],
    head_by_path: Mapping[str, str],
    head_live: set[str],
) -> set[str]:
    outline_prefix = f"facts/outline/{expected_product}/"
    all_paths = sorted(
        {
            p
            for p in (*tree_texts.keys(), *head_by_path.keys())
            if p.startswith(outline_prefix) and p.endswith(".yml") and p != f"{outline_prefix}tool.yml"
        }
    )
    valid_refs: set[str] = set()
    for path in all_paths:
        raw_text = head_by_path.get(path, tree_texts.get(path))
        if raw_text:
            valid_refs.update(_outline_refs_from_chapter(raw_text, head_live))
    return valid_refs


def _guard_piece_refs(piece: Mapping[object, object], valid_fact_refs: set[str], seam_codes: frozenset[str]) -> None:
    facts_raw = piece.get("facts")
    for code in facts_raw if isinstance(facts_raw, list) else ():
        if str(code) not in valid_fact_refs:
            raise FactsChangeRefused("dangling_fact_reference")
    if seam_codes:
        cross_raw = piece.get("crossFacts")
        for cross in cross_raw if isinstance(cross_raw, list) else ():
            if str(cross) not in seam_codes:
                raise FactsChangeRefused("dangling_fact_reference")


def _guard_referential_integrity(
    docsmap_text: str | None,
    valid_fact_refs: set[str],
    seam_codes: frozenset[str],
) -> None:
    if not docsmap_text or not valid_fact_refs:
        return
    parsed = _parse_json_dict(docsmap_text)
    pages = parsed.get("pages")
    if not isinstance(pages, list):
        raise FactsChangeRefused("invalid_facts_schema")
    for page_obj in pages:
        pieces = page_obj.get("pieces") if isinstance(page_obj, dict) else None
        for piece in pieces if isinstance(pieces, list) else ():
            if isinstance(piece, dict):
                _guard_piece_refs(piece, valid_fact_refs, seam_codes)


def _check_manifest_boundaries(
    manifest: FactsChangeManifest,
    *,
    expected_product: str,
    tree: TreeLike,
    has_writer_change: bool,
) -> None:
    if manifest.product != expected_product:
        raise FactsChangeRefused("disallowed_facts_path")
    if manifest.run_id is not None:
        validate_safe_run_id(manifest.run_id)
    protected = protected_facts_paths(expected_product)
    if any(d_path in protected for d_path in manifest.deleted):
        raise FactsChangeRefused("protected_facts_root_deleted")
    if any(_is_unsafe_path(p) or not _is_allowed_product_path(p, expected_product) for p in manifest.paths):
        raise FactsChangeRefused("disallowed_facts_path")
    if manifest.branch_outcome != "facts_and_docs" and has_writer_change:
        raise FactsChangeRefused("manifest_outcome_mismatch")
    if manifest.branch_outcome == "facts_and_docs" and not has_writer_change and not manifest.has_staged_mutations:
        raise FactsChangeRefused("manifest_outcome_mismatch")
    ancestors = {d for path in manifest.paths for d in ancestor_directories(path) if d}
    if any(not _is_absent_or_dir(tree.entries.get(d)) for d in ancestors):
        raise FactsChangeRefused("disallowed_facts_path")


def _build_changed_files(
    manifest: FactsChangeManifest,
    tree: TreeLike,
    head_by_path: Mapping[str, str],
) -> list[dict]:
    changed_files: list[dict] = []
    for path in sorted(manifest.paths):
        base_entry = tree.entries.get(path)
        if not is_editable_base_mode(None if base_entry is None else base_entry.mode):
            raise FactsChangeRefused("disallowed_facts_path")
        if base_entry is None and path in manifest.deleted:
            raise FactsChangeRefused("facts_patch_mismatch")
        base_text = tree.texts.get(path) if base_entry is not None else ""
        head_text = head_by_path.get(path, "")
        status = changed_file_status(is_in_base=base_entry is not None, is_deleted=path in manifest.deleted)
        try:
            changed_files.append(changed_file_entry(path, status, base_text, head_text, manifest.patches.get(path)))
        except PatchMismatch as mismatch:
            raise FactsChangeRefused("facts_patch_mismatch") from mismatch
    return changed_files


def guard_facts_change(
    manifest: FactsChangeManifest,
    *,
    expected_product: str,
    product_prefix: str,
    tree: TreeLike,
    seam_codes: frozenset[str] = frozenset(),
    has_writer_change: bool = False,
) -> list[dict]:
    _check_manifest_boundaries(
        manifest,
        expected_product=expected_product,
        tree=tree,
        has_writer_change=has_writer_change,
    )
    head_by_path: dict[str, str] = {}
    for path, raw_bytes in manifest.written.items():
        text = decoded_text(raw_bytes)
        if text is None:
            raise FactsChangeRefused("facts_patch_mismatch")
        head_by_path[path] = text

    changed_files = _build_changed_files(manifest, tree, head_by_path)
    _validate_file_schemas(expected_product, head_by_path)

    codes_rel = f"facts/data/{expected_product}.codes.yml"
    head_live = _guard_codes_invariants(tree.texts.get(codes_rel), head_by_path.get(codes_rel), product_prefix)
    docsmap_rel = f"facts/data/{expected_product}.docsmap.json"
    docsmap_effective = head_by_path.get(docsmap_rel, tree.texts.get(docsmap_rel))
    valid_refs = head_live | _collect_valid_outline_refs(expected_product, tree.texts, head_by_path, head_live)
    _guard_referential_integrity(docsmap_effective, valid_refs, seam_codes)
    return changed_files
