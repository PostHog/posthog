"""JSONL fact shard reading, hydration, targeted seam lookup, and atomic shard writes."""

from __future__ import annotations

import json
import hashlib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from . import limits
from .git_io import load_yaml_bounded, read_text_bounded
from .schema import CODE_RE, Fact, FactPort, FactsRegister, FactState, FactsValidationError, Pin, SeamFact
from .staged import atomic_write_text, pin_from_dict, pin_to_dict

REGISTER_ROW_KEYS: tuple[str, ...] = (
    "product",
    "fact_idx",
    "fact_code",
    "leaf_key",
    "def_id",
    "repo",
    "path",
    "symbol",
    "surface",
    "section_key",
    "fact_type",
    "claim",
    "quote",
    "port_kind",
    "port_dir",
    "port_key",
    "feature_flags",
    "feature_flags_json",
    "lines",
    "pin",
    "pin_json",
)


def short_sha256(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def format_leaf_key(surface: str, pin: Pin, kind: str = "fact") -> str:
    return f"f3:{surface.lower()}:{pin.repo}:{pin.path}#{pin.symbol}:{kind}:{short_sha256(pin.quote)}"


def parse_lines_range(lines_val: object) -> tuple[int | None, int | None]:
    if (
        isinstance(lines_val, list)
        and len(lines_val) >= 2
        and isinstance(lines_val[0], int)
        and isinstance(lines_val[1], int)
    ):
        return lines_val[0], lines_val[1]
    if isinstance(lines_val, str) and lines_val.strip():
        parts = lines_val.strip().split("-")
        try:
            return int(parts[0]), int(parts[-1])
        except ValueError:
            return None, None
    return None, None


def _pin_meta_from_json(pin_json_raw: str) -> tuple[str, str, int | None, int | None]:
    try:
        parsed_pin = json.loads(pin_json_raw)
    except ValueError:
        return "", "", None, None
    if not isinstance(parsed_pin, dict):
        return "", "", None, None
    commit = str(parsed_pin.get("commit") or "")
    md5_hex = str(parsed_pin.get("code_hash") or parsed_pin.get("codeHash") or "")
    own_runs = parsed_pin.get("own_runs")
    start_line = end_line = None
    if isinstance(own_runs, list) and own_runs:
        f_run, l_run = own_runs[0], own_runs[-1]
        start_line = f_run[0] if isinstance(f_run, list) and f_run and isinstance(f_run[0], int) else None
        end_line = l_run[1] if isinstance(l_run, list) and len(l_run) >= 2 and isinstance(l_run[1], int) else None
    return commit, md5_hex, start_line, end_line


def parse_pin_row(row: Mapping[str, object]) -> Pin:
    start_line, end_line = parse_lines_range(row.get("lines"))
    commit = md5_hex = ""
    pin_str = row.get("pin")
    if isinstance(pin_str, str) and (dash_idx := pin_str.rfind("-")) > 0:
        commit, md5_hex = pin_str[:dash_idx], pin_str[dash_idx + 1 :]
    if not commit or not md5_hex or start_line is None:
        pin_json_raw = row.get("pin_json")
        if isinstance(pin_json_raw, str) and pin_json_raw.strip():
            j_commit, j_md5, j_start, j_end = _pin_meta_from_json(pin_json_raw)
            commit, md5_hex = commit or j_commit, md5_hex or j_md5
            if start_line is None:
                start_line, end_line = j_start, j_end
    return Pin(
        repo=str(row.get("repo") or ""),
        path=str(row.get("path") or ""),
        symbol=str(row.get("symbol") or ""),
        commit=commit,
        md5=md5_hex,
        quote=str(row.get("quote") or ""),
        start_line=start_line,
        end_line=end_line,
    )


def _extract_flag_from_row(row: Mapping[str, object]) -> str | None:
    if isinstance((ff := row.get("feature_flags")), str) and ff.strip():
        return ff.strip().split()[0]
    ff_json = row.get("feature_flags_json")
    if not isinstance(ff_json, str) or not ff_json.strip() or ff_json == "[]":
        return None
    try:
        parsed = json.loads(ff_json)
    except ValueError:
        return None
    if not isinstance(parsed, list) or not parsed:
        return None
    first = parsed[0]
    if isinstance(first, str) and first:
        return first
    return (
        str(first["flag"]) if isinstance(first, dict) and isinstance(first.get("flag"), str) and first["flag"] else None
    )


def _opt_str(row: Mapping[str, object], key: str) -> str | None:
    val = row.get(key)
    return str(val) if isinstance(val, str) and val else None


def _extract_ports_from_rows(rows: Sequence[Mapping[str, object]]) -> tuple[FactPort, ...]:
    seen: set[tuple[str, str, str]] = set()
    ports: list[FactPort] = []
    for row in rows:
        sig = (str(row.get("port_kind") or ""), str(row.get("port_dir") or ""), str(row.get("port_key") or ""))
        if any(sig) and sig not in seen:
            seen.add(sig)
            ports.append(FactPort(kind=sig[0], direction=sig[1], key=sig[2]))
    return tuple(ports)


def _dedup_pins_from_rows(rows: Sequence[Mapping[str, object]]) -> tuple[Pin, ...]:
    seen: set[tuple[str, str, str, str]] = set()
    pins: list[Pin] = []
    for row in rows:
        pin = parse_pin_row(row)
        key = (pin.repo, pin.path, pin.symbol, pin.quote)
        if key not in seen:
            seen.add(key)
            pins.append(pin)
    return tuple(pins)


def _parse_fact_state(raw: str | None, *, default: FactState | None, code: str) -> FactState | None:
    if not raw:
        return default
    try:
        return FactState(raw)
    except ValueError as err:
        raise FactsValidationError(f"Invalid fact state {raw!r} on {code}.") from err


def fact_from_rows(code: str, rows: list[dict[str, object]]) -> Fact:
    first, prev_pins_raw = rows[0], rows[0].get("prev_pins")
    prev_pins = (
        tuple(pin_from_dict(i) for i in prev_pins_raw if isinstance(i, dict)) if isinstance(prev_pins_raw, list) else ()
    )
    parsed_state = _parse_fact_state(_opt_str(first, "state"), default=FactState.FRESH, code=code)
    assert parsed_state is not None
    prev_claim = first.get("prev_claim")
    return Fact(
        code=code,
        state=parsed_state,
        surface=str(first.get("surface") or "API").lower(),
        summary=str(first.get("claim") or ""),
        pins=_dedup_pins_from_rows(rows),
        flag=_extract_flag_from_row(first),
        kind=str(first.get("fact_type") or "fact"),
        run_id=_opt_str(first, "run_id"),
        prev_state=_parse_fact_state(_opt_str(first, "prev_state"), default=None, code=code),
        prev_summary=str(prev_claim) if isinstance(prev_claim, str) else None,
        prev_pins=prev_pins,
        replaced_by=_opt_str(first, "replaced_by"),
        retire_reason=_opt_str(first, "retire_reason"),
        internal_execution=bool(first.get("internal_execution", False)),
        leaf_key=str(first.get("leaf_key") or code),
        section_key=str(first.get("section_key") or ""),
        raw_rows=tuple(rows),
        ports=_extract_ports_from_rows(rows),
    )


def _format_pin_fields(pin: Pin, prev_pin_json: object = None) -> tuple[str, str, str | None]:
    if pin.start_line is not None:
        end_ln = pin.end_line if pin.end_line is not None else pin.start_line
        lines_str = f"{pin.start_line}-{end_ln}"
    else:
        lines_str = ""
    pin_str = f"{pin.commit}-{pin.md5}" if pin.commit and pin.md5 else (pin.commit or "")
    own_runs = _resolve_own_runs(pin, prev_pin_json)
    if prev_pin_json is None and not own_runs and not pin.commit:
        return lines_str, pin_str, None
    pin_obj: dict[str, object] = {"commit": pin.commit, "code_hash": pin.md5}
    if own_runs:
        pin_obj["own_runs"] = own_runs
    return lines_str, pin_str, json.dumps(pin_obj, separators=(",", ":"))


def _resolve_own_runs(pin: Pin, prev_pin_json: object) -> list[list[int]]:
    if pin.start_line is not None:
        return [[pin.start_line, pin.end_line if pin.end_line is not None else pin.start_line]]
    if not isinstance(prev_pin_json, str) or not prev_pin_json.strip():
        return []
    try:
        old_obj = json.loads(prev_pin_json)
    except ValueError:
        return []
    return old_obj["own_runs"] if isinstance(old_obj, dict) and isinstance(old_obj.get("own_runs"), list) else []


def _attach_lifecycle_fields(row: dict[str, object], fact: Fact) -> dict[str, object]:
    out = {k: row[k] for k in REGISTER_ROW_KEYS if k in row}
    extras: tuple[tuple[str, object], ...] = (
        ("state", fact.state.value if fact.state != FactState.FRESH else None),
        ("run_id", fact.run_id),
        ("prev_state", fact.prev_state.value if fact.prev_state is not None else None),
        ("prev_claim", fact.prev_summary),
        ("prev_pins", [pin_to_dict(p) for p in fact.prev_pins] if fact.prev_pins else None),
        ("replaced_by", fact.replaced_by),
        ("retire_reason", fact.retire_reason),
        ("internal_execution", True if fact.internal_execution else None),
    )
    for k, v in extras:
        if v is not None:
            out[k] = v
    return out


def is_untouched_fact(fact: Fact) -> bool:
    if not fact.raw_rows or fact.state != FactState.FRESH or fact.run_id is not None:
        return False
    if fact.prev_state is not None or fact.prev_summary is not None or fact.prev_pins:
        return False
    if fact.replaced_by is not None or fact.retire_reason is not None:
        return False
    first = fact.raw_rows[0]
    if any(k in first for k in ("state", "run_id", "prev_state", "prev_claim", "prev_pins")):
        return False
    if str(first.get("claim") or "") != fact.summary or fact.internal_execution != bool(
        first.get("internal_execution", False)
    ):
        return False
    return _dedup_pins_from_rows(fact.raw_rows) == fact.pins and _extract_ports_from_rows(fact.raw_rows) == fact.ports


def _update_single_pin_rows(product: str, fact: Fact) -> list[dict[str, object]]:
    pin, surf_up = fact.pins[0], fact.surface.upper()
    updated_rows: list[dict[str, object]] = []
    for row in fact.raw_rows:
        base = dict(row)
        lines_str, pin_str, pin_json_str = _format_pin_fields(pin, base.get("pin_json"))
        base.update(
            {
                "product": product,
                "fact_code": fact.code,
                "def_id": f"{pin.repo}:{pin.path}#{pin.symbol}",
                "repo": pin.repo,
                "path": pin.path,
                "symbol": pin.symbol,
                "surface": surf_up,
                "fact_type": fact.kind,
                "claim": fact.summary,
                "quote": pin.quote,
                "lines": lines_str or str(base.get("lines") or ""),
                "pin": pin_str,
                "pin_json": pin_json_str if base.get("pin_json") is not None else None,
            }
        )
        updated_rows.append(_attach_lifecycle_fields(base, fact))
    return updated_rows


def _row_idx_for_offset(raw_rows: Sequence[Mapping[str, object]], offset: int, start_idx: int) -> int:
    if offset < len(raw_rows) and isinstance((existing := raw_rows[offset].get("fact_idx")), int):
        return existing
    return start_idx + max(0, offset - len(raw_rows))


def fact_to_rows(product: str, fact: Fact, *, start_idx: int = 0) -> list[dict[str, object]]:
    if is_untouched_fact(fact):
        return [dict(r) for r in fact.raw_rows]
    if fact.raw_rows and len(fact.pins) == 1 and _extract_ports_from_rows(fact.raw_rows) == fact.ports:
        return _update_single_pin_rows(product, fact)

    surf_up, surf_low = fact.surface.upper(), fact.surface.lower()
    flags_json = json.dumps([fact.flag] if fact.flag else [])
    pins_to_emit = fact.pins or (Pin(repo="posthog", path="", symbol="", commit="", md5="", quote=""),)
    row_count = max(len(pins_to_emit), max(1, len(fact.ports)))
    empty_port = FactPort(kind="", direction="", key="")
    built: list[dict[str, object]] = []
    for offset in range(row_count):
        pin = pins_to_emit[offset] if offset < len(pins_to_emit) else pins_to_emit[0]
        port = fact.ports[offset] if offset < len(fact.ports) else empty_port
        leaf_key = fact.leaf_key or format_leaf_key(surf_low, pin, fact.kind)
        lines_str, pin_str, pin_json_str = _format_pin_fields(pin, "{}")
        raw_row: dict[str, object] = {
            "product": product,
            "fact_idx": _row_idx_for_offset(fact.raw_rows, offset, start_idx),
            "fact_code": fact.code,
            "leaf_key": leaf_key if offset == 0 else f"{leaf_key}:{offset}",
            "def_id": f"{pin.repo}:{pin.path}#{pin.symbol}",
            "repo": pin.repo,
            "path": pin.path,
            "symbol": pin.symbol,
            "surface": surf_up,
            "section_key": fact.section_key,
            "fact_type": fact.kind,
            "claim": fact.summary,
            "quote": pin.quote,
            "port_kind": port.kind,
            "port_dir": port.direction,
            "port_key": port.key,
            "feature_flags": fact.flag or "",
            "feature_flags_json": flags_json,
            "lines": lines_str,
            "pin": pin_str,
            "pin_json": pin_json_str,
        }
        built.append(_attach_lifecycle_fields(raw_row, fact))
    return built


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


def load_product_rows(shards_dir: Path) -> tuple[list[dict[str, object]], dict[str, list[dict[str, object]]]]:
    all_rows: list[dict[str, object]] = []
    rows_by_code: dict[str, list[dict[str, object]]] = {}
    if not shards_dir.is_dir():
        return all_rows, rows_by_code
    for shard in sorted(shards_dir.glob("*.jsonl")):
        for row in read_jsonl_shard(shard):
            code = str(row["fact_code"])
            all_rows.append(row)
            rows_by_code.setdefault(code, []).append(row)
    return all_rows, rows_by_code


def _prefix_from_tool_yml(tool_yml: Path) -> str | None:
    try:
        doc = load_yaml_bounded(tool_yml, limits.MAX_YAML_FILE_BYTES, label=f"tool.yml {tool_yml.parent.name}")
    except FactsValidationError:
        return None
    if not isinstance(doc, dict):
        return None
    tf = doc.get("tool")
    if isinstance(tf, dict) and isinstance(tf.get("code"), str):
        return str(tf["code"])
    return tf if isinstance(tf, str) and tf else None


def _load_known_product_prefixes(facts_root: Path) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    pub_file = facts_root / "public-tools.yml"
    if pub_file.is_file():
        pub_doc = load_yaml_bounded(pub_file, limits.MAX_YAML_FILE_BYTES, label="public-tools.yml")
        tools = pub_doc.get("tools") if isinstance(pub_doc, dict) else None
        if isinstance(tools, list):
            prefixes.update(
                {
                    str(e["slug"]): str(e["code"])
                    for e in tools
                    if isinstance(e, dict) and e.get("slug") and e.get("code")
                }
            )
    outline_root = facts_root / "outline"
    if outline_root.is_dir():
        for tool_yml in sorted(outline_root.glob("*/tool.yml")):
            if tool_yml.parent.name not in prefixes and (code := _prefix_from_tool_yml(tool_yml)):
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


def _append_fact_rows(by_surface: dict[str, list[dict[str, object]]], product: str, fact: Fact, start_idx: int) -> int:
    rows = fact_to_rows(product, fact, start_idx=start_idx)
    for row in rows:
        by_surface.setdefault(str(row.get("surface") or fact.surface).lower(), []).append(row)
    return max(0, len(rows) - len(fact.raw_rows))


def save_product_shards(shards_dir: Path, register: FactsRegister) -> None:
    shards_dir.mkdir(parents=True, exist_ok=True)
    by_surface: dict[str, list[dict[str, object]]] = {}
    next_idx = (
        max((int(r["fact_idx"]) for r in register.fact_rows if isinstance(r.get("fact_idx"), int)), default=-1) + 1
    )
    emitted: set[str] = set()
    for orig_row in register.fact_rows:
        code = str(orig_row.get("fact_code") or "")
        if code and code not in emitted and code in register.facts:
            emitted.add(code)
            next_idx += _append_fact_rows(by_surface, register.product, register.facts[code], next_idx)
    for code in sorted(register.facts):
        if code not in emitted:
            next_idx += _append_fact_rows(by_surface, register.product, register.facts[code], next_idx)
    for surf, shard_path in {p.stem: p for p in shards_dir.glob("*.jsonl")}.items():
        if surf not in by_surface:
            shard_path.unlink()
    for surf, surf_rows in sorted(by_surface.items()):
        surf_rows.sort(
            key=lambda r: (
                int(r["fact_idx"]) if isinstance(r.get("fact_idx"), int) else 0,
                str(r.get("fact_code") or ""),
            )
        )
        lines = [json.dumps(r, ensure_ascii=False) for r in surf_rows]
        atomic_write_text(shards_dir / f"{surf}.jsonl", "\n".join(lines) + ("\n" if lines else ""))
