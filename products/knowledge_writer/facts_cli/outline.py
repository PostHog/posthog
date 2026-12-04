"""Single-pass outline YAML (`tool.yml`, chapter `*.yml`) and `*.links.jsonl` readers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import limits
from .git_io import load_yaml_bounded, read_text_bounded
from .schema import FactsValidationError


@dataclass(frozen=True, kw_only=True, slots=True)
class OutlineProcedure:
    product: str
    code: str
    id: str
    section_key: str
    goal: str
    facts: tuple[str, ...]
    section_code: str = ""
    bridge_facts: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class OutlineUseCase:
    product: str
    code: str
    key: str
    goal: str
    home: str
    path: tuple[str, ...]
    live_doc_pages: tuple[str, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ProductOutline:
    product: str
    section_refs: Mapping[str, str]
    procedures: tuple[OutlineProcedure, ...]
    use_cases: tuple[OutlineUseCase, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class StoredLink:
    dependent: str
    depends_on: str
    kind: str
    key: str
    source: str = "tool"
    commit: str = ""
    product: str = ""


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str) and item)


def _extract_use_cases(product: str, tool_doc: Mapping[str, object]) -> tuple[OutlineUseCase, ...]:
    raw_ucs = tool_doc.get("use_cases")
    if not isinstance(raw_ucs, list):
        return ()
    use_cases: list[OutlineUseCase] = []
    for entry in raw_ucs:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code") or "")
        if not code:
            continue
        use_cases.append(
            OutlineUseCase(
                product=product,
                code=code,
                key=str(entry.get("key") or ""),
                goal=str(entry.get("goal") or ""),
                home=str(entry.get("home") or ""),
                path=_str_tuple(entry.get("path")),
                live_doc_pages=_str_tuple(entry.get("live_doc_pages")),
            )
        )
    return tuple(use_cases)


def _collect_procedure_facts(proc: Mapping[str, object]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    raw_facts = proc.get("facts")
    if isinstance(raw_facts, list):
        for item in raw_facts:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                out.append(item)
    raw_steps = proc.get("steps")
    if isinstance(raw_steps, list):
        for step in raw_steps:
            step_facts = step.get("facts") if isinstance(step, dict) else None
            if not isinstance(step_facts, list):
                continue
            for item in step_facts:
                if isinstance(item, str) and item and item not in seen:
                    seen.add(item)
                    out.append(item)
    return tuple(out)


def _extract_section_refs(skey: str, refs: object, ref_map: dict[str, str]) -> None:
    if not skey or not isinstance(refs, list):
        return
    for idx, ref in enumerate(refs):
        if not isinstance(ref, dict):
            continue
        code = ref.get("code") or ref.get("factCode") or ref.get("id")
        if isinstance(code, str) and code:
            ref_map[f"{skey}#{idx + 1}"] = code


def _extract_section_procedures(
    product: str,
    skey: str,
    sec_code: str,
    procs_raw: object,
    procedures: list[OutlineProcedure],
) -> None:
    if not isinstance(procs_raw, list):
        return
    for proc in procs_raw:
        if not isinstance(proc, dict):
            continue
        code = str(proc.get("code") or "")
        if not code:
            continue
        procedures.append(
            OutlineProcedure(
                product=product,
                code=code,
                id=str(proc.get("id") or ""),
                section_key=skey,
                section_code=sec_code,
                goal=str(proc.get("goal") or ""),
                facts=_collect_procedure_facts(proc),
                bridge_facts=_str_tuple(proc.get("bridge_facts")),
            )
        )


def _chapter_paths(outline_dir: Path, tool_doc: Mapping[str, object]) -> list[Path]:
    chapters = tool_doc.get("chapters")
    if isinstance(chapters, list) and chapters:
        return [outline_dir / f"{ch_key}.yml" for ch_key in chapters if isinstance(ch_key, str)]
    return [p for p in sorted(outline_dir.glob("*.yml")) if p.name != "tool.yml"]


def load_product_outline(facts_root: Path, product: str) -> ProductOutline:
    outline_dir = facts_root / "outline" / product
    tool_file = outline_dir / "tool.yml"
    if not outline_dir.is_dir():
        return ProductOutline(product=product, section_refs={}, procedures=(), use_cases=())

    tool_raw = load_yaml_bounded(tool_file, limits.MAX_YAML_FILE_BYTES, label="tool.yml") if tool_file.is_file() else {}
    tool_doc: Mapping[str, object] = tool_raw if isinstance(tool_raw, dict) else {}
    use_cases = _extract_use_cases(product, tool_doc)
    section_refs: dict[str, str] = {}
    procedures: list[OutlineProcedure] = []

    for ch_path in _chapter_paths(outline_dir, tool_doc):
        if not ch_path.is_file():
            continue
        ch_doc = load_yaml_bounded(ch_path, limits.MAX_YAML_FILE_BYTES, label=f"outline {ch_path.name}")
        sections = ch_doc.get("sections") if isinstance(ch_doc, dict) else None
        if not isinstance(sections, list):
            continue
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            skey = str(sec.get("key") or "")
            sec_code = str(sec.get("code") or "")
            _extract_section_refs(skey, sec.get("refs"), section_refs)
            _extract_section_procedures(product, skey, sec_code, sec.get("procedures"), procedures)

    return ProductOutline(
        product=product,
        section_refs=section_refs,
        procedures=tuple(procedures),
        use_cases=use_cases,
    )


def _read_links_file(links_path: Path, *, max_edges: int, product: str = "") -> list[StoredLink]:
    text = read_text_bounded(links_path, limits.MAX_LINKS_FILE_BYTES, label=f"links file {links_path.name}")
    out: list[StoredLink] = []
    line_count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        line_count += 1
        if line_count > limits.MAX_JSONL_LINES:
            raise FactsValidationError(f"Links file {links_path.name} exceeds {limits.MAX_JSONL_LINES} lines.")
        try:
            parsed = json.loads(stripped)
        except ValueError as err:
            raise FactsValidationError(f"Malformed JSON in links file {links_path.name}: {err}") from err
        if not isinstance(parsed, dict):
            continue
        dep = str(parsed.get("dependent") or "")
        dep_on = str(parsed.get("dependsOn") or parsed.get("depends_on") or "")
        if not dep or not dep_on:
            continue
        if len(out) >= max_edges:
            raise FactsValidationError(f"Links corpus exceeds {limits.MAX_LINKS_TOTAL_EDGES} total edges.")
        out.append(
            StoredLink(
                dependent=dep,
                depends_on=dep_on,
                kind=str(parsed.get("kind") or ""),
                key=str(parsed.get("key") or ""),
                source=str(parsed.get("source") or "tool"),
                commit=str(parsed.get("commit") or ""),
                product=product,
            )
        )
    return out


def load_product_links(facts_root: Path, product: str) -> tuple[StoredLink, ...]:
    links_path = facts_root / "data" / f"{product}.links.jsonl"
    if not links_path.is_file():
        return ()
    return tuple(_read_links_file(links_path, max_edges=limits.MAX_LINKS_TOTAL_EDGES, product=product))


def load_all_links(facts_root: Path) -> tuple[tuple[StoredLink, ...], bool]:
    data_dir = facts_root / "data"
    if not data_dir.is_dir():
        return (), False
    files = sorted(data_dir.glob("*.links.jsonl"))
    if not files:
        return (), False
    links: list[StoredLink] = []
    total_bytes = 0
    for links_path in files:
        try:
            fsize = links_path.stat().st_size
        except OSError as err:
            raise FactsValidationError(f"Unable to stat links file {links_path}: {err}") from err
        if fsize > limits.MAX_LINKS_FILE_BYTES:
            raise FactsValidationError(
                f"Links file {links_path.name} exceeds {limits.MAX_LINKS_FILE_BYTES} bytes ({fsize} bytes)."
            )
        total_bytes += fsize
        if total_bytes > limits.MAX_LINKS_TOTAL_BYTES:
            raise FactsValidationError(f"Links files exceed {limits.MAX_LINKS_TOTAL_BYTES} total bytes.")
        remaining_edges = limits.MAX_LINKS_TOTAL_EDGES - len(links)
        prod_name = links_path.name.removesuffix(".links.jsonl")
        links.extend(_read_links_file(links_path, max_edges=remaining_edges, product=prod_name))
    return tuple(links), True
