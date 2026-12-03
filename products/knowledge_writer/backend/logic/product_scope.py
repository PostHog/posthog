"""Product path-scope matching and feature-flag gating for derived-knowledge runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from posthog.dataclasses import frozen
from posthog.models.team import Team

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
    raise NotImplementedError


def facts_branch_from_env() -> str:
    raise NotImplementedError


def is_derived_knowledge_enabled(team: Team | object | None, *, facts_repository: str | None = None) -> bool:
    raise NotImplementedError


def _extract_prefix_code(loaded: Mapping[str, object]) -> str:
    raise NotImplementedError


def _extract_docs_roots(loaded: Mapping[str, object]) -> tuple[str, ...]:
    raise NotImplementedError


def parse_registered_product(slug: str, raw_yaml: str) -> RegisteredProduct:
    raise NotImplementedError


def parse_repos_map(raw_yaml: str) -> dict[str, str]:
    raise NotImplementedError


def resolve_repo_key_from_map(repos_map: Mapping[str, str], repository: str) -> str:
    raise NotImplementedError


def _scope_slugs_for_tool(tool_entry: Mapping[str, object]) -> list[str]:
    raise NotImplementedError


def parse_public_tools_scopes(
    raw_yaml: str, repo_keys: Sequence[str] = ("posthog",)
) -> dict[str, dict[str, tuple[str, ...]]]:
    raise NotImplementedError


def _derive_prefixes_from_reach(reach_path: Path) -> dict[str, tuple[str, ...]]:
    raise NotImplementedError


def load_registered_products(facts_dir: Path) -> tuple[RegisteredProduct, ...]:
    raise NotImplementedError


def is_path_in_product_scope(repository: str, path: str, product: RegisteredProduct) -> bool:
    raise NotImplementedError


def match_registered_product(
    repository: str, changed_paths: Sequence[str], products: Sequence[RegisteredProduct]
) -> RegisteredProduct | None:
    raise NotImplementedError
