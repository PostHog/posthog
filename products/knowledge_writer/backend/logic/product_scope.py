"""Product path-scope matching and feature-flag gating for derived-knowledge runs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

import yaml
import structlog

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.settings.utils import get_from_env

from ...facts_cli.codes import YAML_LOADER, resolve_facts_root
from .. import feature_flags
from ..feature_flags import DERIVED_KNOWLEDGE_FLAG

logger = structlog.get_logger(__name__)

DEFAULT_FACTS_BRANCH = "main"
FACTS_REPOSITORY_ENV = "KNOWLEDGE_WRITER_FACTS_REPOSITORY"
FACTS_BRANCH_ENV = "KNOWLEDGE_WRITER_FACTS_BRANCH"


@frozen
class RegisteredProduct:
    slug: str
    prefix: str
    docs_roots: tuple[str, ...]
    repo_prefixes: Mapping[str, tuple[str, ...]]
    required_seams: tuple[str, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


def facts_repository_from_env() -> str | None:
    raw = get_from_env(FACTS_REPOSITORY_ENV, optional=True)
    if not raw or not raw.strip():
        return None
    return raw.strip()


def facts_branch_from_env() -> str:
    raw = get_from_env(FACTS_BRANCH_ENV, optional=True)
    if not raw or not raw.strip():
        return DEFAULT_FACTS_BRANCH
    return raw.strip()


def is_derived_knowledge_enabled(
    team: Team | object | None,
    *,
    facts_repository: str | None = None,
) -> bool:
    if team is None:
        return False
    resolved_repo = facts_repository if facts_repository is not None else facts_repository_from_env()
    if not resolved_repo or not resolved_repo.strip():
        return False
    return feature_flags.team_flag_state(DERIVED_KNOWLEDGE_FLAG, cast(Team, team)) is True


def _extract_prefix_code(loaded: Mapping[str, object]) -> str:
    tool_val = loaded.get("tool")
    if isinstance(tool_val, dict) and isinstance(tool_val.get("code"), str):
        return str(tool_val["code"])
    if isinstance(tool_val, str) and tool_val:
        return tool_val
    return str(loaded.get("prefix") or "FACT")


def _extract_docs_roots(loaded: Mapping[str, object]) -> tuple[str, ...]:
    docs_raw = loaded.get("docs_roots")
    docs_path = loaded.get("docs_path")
    if isinstance(docs_raw, list) and docs_raw:
        return tuple(str(r) for r in docs_raw)
    if isinstance(docs_path, str) and docs_path.strip("/"):
        return (f"contents/{docs_path.strip('/')}",)
    return ("contents/docs",)


def parse_registered_product(slug: str, raw_yaml: str) -> RegisteredProduct:
    try:
        loaded = yaml.load(raw_yaml, Loader=YAML_LOADER)
    except yaml.YAMLError as err:
        raise ValueError(f"Invalid YAML in tool.yml for {slug!r}: {err}") from err
    if not isinstance(loaded, dict):
        raise ValueError(f"Product YAML for {slug!r} must be a mapping.")

    raw_prefixes = loaded.get("repo_prefixes")
    repo_prefixes: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_prefixes, dict):
        for repo_key, paths in raw_prefixes.items():
            if isinstance(paths, list):
                repo_prefixes[str(repo_key)] = tuple(str(p) for p in paths)

    seams_raw = loaded.get("required_seams")
    seams = tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else ()
    excl_raw = loaded.get("excluded_patterns")
    excluded = tuple(str(e) for e in excl_raw) if isinstance(excl_raw, list) else ()
    return RegisteredProduct(
        slug=str(loaded.get("product") or slug),
        prefix=_extract_prefix_code(loaded),
        docs_roots=_extract_docs_roots(loaded),
        repo_prefixes=repo_prefixes,
        required_seams=seams,
        excluded_patterns=excluded,
    )


def parse_repos_map(raw_yaml: str) -> dict[str, str]:
    try:
        loaded = yaml.load(raw_yaml, Loader=YAML_LOADER)
    except yaml.YAMLError:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        str(key): str(val["repo"])
        for key, val in loaded.items()
        if isinstance(val, dict) and isinstance(val.get("repo"), str) and val["repo"]
    }


def resolve_repo_key_from_map(repos_map: Mapping[str, str], repository: str) -> str:
    target = repository.lower()
    for key, repo_full in repos_map.items():
        if repo_full.lower() == target:
            return key
    return repository.rsplit("/", 1)[-1]


def _scope_slugs_for_tool(tool_entry: Mapping[str, object]) -> list[str]:
    scopes_raw = tool_entry.get("scopes")
    if not isinstance(scopes_raw, list):
        return []
    slugs: list[str] = []
    for item in scopes_raw:
        if isinstance(item, dict) and isinstance(item.get("slug"), str) and item["slug"]:
            slugs.append(str(item["slug"]))
        elif isinstance(item, str) and item:
            slugs.append(item)
    return slugs


def parse_public_tools_scopes(
    raw_yaml: str,
    repo_keys: Sequence[str] = ("posthog",),
) -> dict[str, dict[str, tuple[str, ...]]]:
    try:
        loaded = yaml.load(raw_yaml, Loader=YAML_LOADER)
    except yaml.YAMLError:
        return {}
    tools = loaded.get("tools") if isinstance(loaded, dict) else None
    if not isinstance(tools, list):
        return {}
    target_keys = tuple(dict.fromkeys(k for k in repo_keys if k)) or ("posthog",)
    result: dict[str, dict[str, tuple[str, ...]]] = {}
    for entry in tools:
        if not isinstance(entry, dict) or not isinstance(entry.get("slug"), str):
            continue
        scope_prefixes: list[str] = []
        for scope_slug in _scope_slugs_for_tool(entry):
            underscored = f"products/{scope_slug.replace('-', '_')}/"
            if underscored not in scope_prefixes:
                scope_prefixes.append(underscored)
            hyphenated = f"products/{scope_slug}/"
            if hyphenated not in scope_prefixes:
                scope_prefixes.append(hyphenated)
        if scope_prefixes:
            prefix_tuple = tuple(scope_prefixes)
            result[str(entry["slug"])] = dict.fromkeys(target_keys, prefix_tuple)
    return result


def _derive_prefixes_from_reach(reach_path: Path) -> dict[str, tuple[str, ...]]:
    if not reach_path.is_file():
        return {}
    try:
        raw = json.loads(reach_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("files"), list):
        return {}

    grouped: dict[str, set[str]] = {}
    for entry in raw["files"]:
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "").strip()
        f_path = str(entry.get("path") or "").strip("/")
        if not repo or not f_path:
            continue
        parts = f_path.split("/")
        prefix = "/".join(parts[:2]) + "/" if len(parts) >= 3 else f_path
        grouped.setdefault(repo, set()).add(prefix)
    return {repo: tuple(sorted(prefixes)) for repo, prefixes in sorted(grouped.items())}


def _safe_read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _merge_repo_prefixes(*sources: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    merged: dict[str, list[str]] = {}
    for source in sources:
        for repo, prefixes in source.items():
            bucket = merged.setdefault(repo, [])
            for prefix in prefixes:
                if prefix not in bucket:
                    bucket.append(prefix)
    return {repo: tuple(prefixes) for repo, prefixes in sorted(merged.items())}


def _load_single_product(
    facts_root: Path,
    prod_dir: Path,
    pub_scopes: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> RegisteredProduct | None:
    tool_file = prod_dir / "tool.yml"
    if not prod_dir.is_dir() or not tool_file.is_file():
        return None
    try:
        parsed = parse_registered_product(prod_dir.name, tool_file.read_text(encoding="utf-8"))
    except (ValueError, OSError, UnicodeDecodeError):
        logger.warning("knowledge_writer_invalid_product_tool_yml", product=prod_dir.name, exc_info=True)
        return None
    reach_prefixes = _derive_prefixes_from_reach(facts_root / "data" / f"{prod_dir.name}.reach.json")
    if parsed.repo_prefixes:
        merged = _merge_repo_prefixes(parsed.repo_prefixes, reach_prefixes) if reach_prefixes else parsed.repo_prefixes
    else:
        merged = _merge_repo_prefixes(pub_scopes.get(parsed.slug) or {}, reach_prefixes)
    if merged:
        parsed = replace(parsed, repo_prefixes=merged)
    return parsed


def load_registered_products(facts_dir: Path) -> tuple[RegisteredProduct, ...]:
    facts_root = resolve_facts_root(facts_dir)
    outline_root = facts_root / "outline"
    if not outline_root.is_dir():
        return ()

    repos_map = parse_repos_map(_safe_read_text(facts_root / "repos.yml"))
    primary_keys = tuple(k for k in repos_map if not k.endswith("com") and k != "docs") or ("posthog",)
    pub_text = _safe_read_text(facts_root / "public-tools.yml")
    pub_scopes = parse_public_tools_scopes(pub_text, primary_keys) if pub_text else {}

    products: list[RegisteredProduct] = []
    for prod_dir in sorted(outline_root.iterdir()):
        loaded = _load_single_product(facts_root, prod_dir, pub_scopes)
        if loaded is not None:
            products.append(loaded)
    return tuple(products)


def is_path_in_product_scope(
    repository: str,
    path: str,
    product: RegisteredProduct,
) -> bool:
    norm_path = path.lstrip("/")
    short_repo = repository.rsplit("/", 1)[-1]
    for key, prefixes in product.repo_prefixes.items():
        if key.lower() in (repository.lower(), short_repo.lower()):
            if any(norm_path == pref or norm_path.startswith(pref) for pref in prefixes):
                return True
    return False


def match_registered_products(
    repository: str,
    changed_paths: Sequence[str],
    products: Sequence[RegisteredProduct],
) -> tuple[RegisteredProduct, ...]:
    return tuple(
        product
        for product in products
        if any(is_path_in_product_scope(repository, path, product) for path in changed_paths)
    )


def match_registered_product(
    repository: str,
    changed_paths: Sequence[str],
    products: Sequence[RegisteredProduct],
) -> RegisteredProduct | None:
    matched = match_registered_products(repository, changed_paths, products)
    return matched[0] if matched else None
