"""Product prefix ownership resolution, bounded JSONL shard reading, and targeted seam lookup."""

from __future__ import annotations

import json
from collections.abc import Collection
from pathlib import Path

from . import limits
from .git_io import load_yaml_bounded, read_text_bounded
from .schema import CODE_RE, FactsValidationError, SeamFact


def read_jsonl_shard(shard_path: Path) -> list[dict[str, object]]:
    text = read_text_bounded(shard_path, limits.MAX_JSONL_SHARD_BYTES, label=f"shard {shard_path.name}")
    rows: list[dict[str, object]] = []
    line_count = 0
    for line in text.splitlines():
        if not (stripped := line.strip()):
            continue
        line_count += 1
        if line_count > limits.MAX_JSONL_LINES:
            raise FactsValidationError(f"Shard {shard_path.name} exceeds {limits.MAX_JSONL_LINES} lines.")
        try:
            parsed = json.loads(stripped)
        except ValueError as err:
            raise FactsValidationError(f"Malformed JSON in shard {shard_path.name}: {err}") from err
        if isinstance(parsed, dict) and parsed.get("fact_code"):
            rows.append(parsed)
    return rows


def prefix_from_tool_doc(doc: object) -> str | None:
    if not isinstance(doc, dict):
        return None
    tf = doc.get("tool")
    if isinstance(tf, dict) and isinstance((code := tf.get("code")), str) and code.strip():
        return code.strip()
    if isinstance(tf, str) and tf.strip():
        return tf.strip()
    pref = doc.get("prefix")
    return pref.strip() if isinstance(pref, str) and pref.strip() else None


def prefix_from_tool_yml(tool_yml: Path) -> str | None:
    if not tool_yml.is_file():
        return None
    try:
        doc = load_yaml_bounded(tool_yml, limits.MAX_YAML_FILE_BYTES, label=f"tool.yml {tool_yml.parent.name}")
    except FactsValidationError:
        return None
    return prefix_from_tool_doc(doc)


def load_public_tools_prefixes(facts_root: Path) -> dict[str, str]:
    pub_file = facts_root / "public-tools.yml"
    if not pub_file.is_file():
        return {}
    pub_doc = load_yaml_bounded(pub_file, limits.MAX_YAML_FILE_BYTES, label="public-tools.yml")
    tools = pub_doc.get("tools") if isinstance(pub_doc, dict) else None
    if not isinstance(tools, list):
        return {}
    return {
        str(e["slug"]): str(e["code"]).strip()
        for e in tools
        if isinstance(e, dict) and e.get("slug") and isinstance(e.get("code"), str) and str(e["code"]).strip()
    }


def resolve_product_prefix(facts_root: Path, product: str) -> str | None:
    """Resolve a product's prefix: `outline/<product>/tool.yml` wins, falling back to `public-tools.yml`."""
    tool_prefix = prefix_from_tool_yml(facts_root / "outline" / product / "tool.yml")
    if tool_prefix is not None:
        return tool_prefix
    return load_public_tools_prefixes(facts_root).get(product)


def prefix_mismatch_error(facts_root: Path, product: str) -> str | None:
    tool_prefix = prefix_from_tool_yml(facts_root / "outline" / product / "tool.yml")
    if tool_prefix is None:
        return None
    pub_prefix = load_public_tools_prefixes(facts_root).get(product)
    if pub_prefix is not None and pub_prefix != tool_prefix:
        return (
            f"Prefix mismatch for {product!r}: outline/{product}/tool.yml declares {tool_prefix!r} "
            f"while public-tools.yml declares {pub_prefix!r}."
        )
    return None


def _load_known_product_prefixes(facts_root: Path) -> dict[str, str]:
    prefixes = load_public_tools_prefixes(facts_root)
    outline_root = facts_root / "outline"
    if outline_root.is_dir():
        for tool_yml in sorted(outline_root.glob("*/tool.yml")):
            if (code := prefix_from_tool_yml(tool_yml)) is not None:
                prefixes[tool_yml.parent.name] = code
    return prefixes


def _peek_product_prefix(prod_dir: Path) -> str | None:
    for shard in sorted(prod_dir.glob("*.jsonl")):
        try:
            with shard.open(encoding="utf-8") as handle:
                for line in handle:
                    if not (stripped := line.strip()):
                        continue
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict) and (m := CODE_RE.match(str(parsed.get("fact_code") or ""))):
                        return m.group(1)
                    break
        except (OSError, UnicodeDecodeError, ValueError):
            return None
    return None


def _read_product_seam_facts(prod_dir: Path) -> tuple[SeamFact, ...]:
    seen_codes: set[str] = set()
    merged: list[SeamFact] = []
    for shard in sorted(prod_dir.glob("*.jsonl")):
        for row in read_jsonl_shard(shard):
            code = str(row.get("fact_code") or "")
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            merged.append(
                SeamFact(
                    product=str(row.get("product") or prod_dir.name),
                    code=code,
                    summary=str(row.get("claim") or ""),
                    surface=str(row.get("surface") or "API").lower(),
                    repo=str(row.get("repo") or ""),
                    path=str(row.get("path") or ""),
                    symbol=str(row.get("symbol") or ""),
                )
            )
    return tuple(merged)


def load_seam_facts_for_codes(
    facts_root: Path, current_product: str, target_codes: Collection[str]
) -> dict[str, tuple[SeamFact, ...]]:
    facts_parent = facts_root / "facts"
    if not target_codes or not facts_parent.is_dir():
        return {}
    wanted = {m.group(1) for code in target_codes if (m := CODE_RE.match(code)) is not None}
    known_prefixes = _load_known_product_prefixes(facts_root)
    seams: dict[str, tuple[SeamFact, ...]] = {}
    for prod_dir in sorted(facts_parent.iterdir()):
        if not prod_dir.is_dir() or prod_dir.name == current_product:
            continue
        pref = known_prefixes.get(prod_dir.name) or _peek_product_prefix(prod_dir)
        if wanted and pref not in wanted:
            continue
        if merged := _read_product_seam_facts(prod_dir):
            seams[prod_dir.name] = merged
    return seams
