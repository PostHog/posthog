"""Source symbol slicing via Python `ast`, `yaml.compose` marks, brace scanning, and diff hunks."""

from __future__ import annotations

import re
import ast
import fnmatch
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

import yaml

from . import limits
from .schema import CheckSymbolRef, Fact, FactState, Pin, PinDeltaKind

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

BRACE_DECL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "const",
        re.compile(
            r"^\s*(?:pub(?:\([^)\n]*\))?\s+|export\s+|public\s+|private\s+|internal\s+|fileprivate\s+|protected\s+)?"
            r"(?:(?:final|override)\s+)?(?:(?:static\s+)?(?:const|let|val|var)|static)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:pub(?:\([^)\n]*\))?\s+|export\s+|public\s+|private\s+|internal\s+|fileprivate\s+|protected\s+)?"
            r"(?:(?:override|final|static|mutating|factory|async|suspend)\s+)*"
            r"(?:fn|function|func|fun|def)\s+(?:\([^)\n]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "class",
        re.compile(
            r"^\s*(?:pub(?:\([^)\n]*\))?\s+|export\s+|public\s+|private\s+|internal\s+|fileprivate\s+|protected\s+)?"
            r"(?:(?:abstract|open|data|sealed|final)\s+)*"
            r"(?:class|struct|enum|interface|type|object|protocol|extension|actor)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
)

_RUST_LIFETIME_RE = re.compile(r"^'[A-Za-z_][A-Za-z0-9_]*(?!')")
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+) b/(.+)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DEPTH_DELTAS: dict[str, tuple[int, int, int]] = {
    "{": (1, 0, 0),
    "}": (-1, 0, 0),
    "[": (0, 1, 0),
    "]": (0, -1, 0),
    "(": (0, 0, 1),
    ")": (0, 0, -1),
}


@dataclass(frozen=True, kw_only=True, slots=True)
class SymbolSlice:
    repo: str
    path: str
    symbol: str
    kind: str
    start_line: int
    end_line: int
    text: str
    md5: str


@dataclass(frozen=True, kw_only=True, slots=True)
class PinClassification:
    kind: PinDeltaKind
    pin: Pin
    updated_pin: Pin | None = None
    relocated_from: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class FileDiffHunks:
    path: str
    old_path: str
    is_new_file: bool
    is_deleted_file: bool
    added_lines: frozenset[int]


@dataclass(frozen=True, kw_only=True, slots=True)
class ParsedDiff:
    touched_paths: tuple[str, ...]
    files: Mapping[str, FileDiffHunks]


def compute_slice_md5(slice_text: str) -> str:
    return hashlib.md5(slice_text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").encode("utf-8")).hexdigest()


def _expand_glob_variants(pattern: str) -> tuple[str, ...]:
    if not (cleaned := pattern.strip().lstrip("/")):
        return ()
    variants: set[str] = {cleaned}
    for item in (cleaned, cleaned[3:] if cleaned.startswith("**/") else cleaned):
        variants.add(item)
        if item.endswith("/**"):
            variants.add(f"{item[:-3]}/*")
    for item in list(variants):
        if "/**/" in item:
            variants.update((item.replace("/**/", "/"), item.replace("/**/", "/*/")))
    return tuple(variants)


def _matches_glob(norm_path: str, pattern: str) -> bool:
    if not (cleaned := pattern.strip().lstrip("/")):
        return False
    if "/" not in cleaned and fnmatch.fnmatchcase(norm_path.rsplit("/", 1)[-1], cleaned):
        return True
    return any(fnmatch.fnmatchcase(norm_path, cand) for cand in _expand_glob_variants(cleaned))


def is_excluded_source_path(repo: str, path: str, excluded_patterns: tuple[str, ...] = ()) -> bool:
    _ = repo
    return bool(excluded_patterns) and any(_matches_glob(path.strip("/"), p) for p in excluded_patterns)


def _python_node_start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", ())
    return min(int(getattr(d, "lineno", 1)) for d in decorators) if decorators else int(getattr(node, "lineno", 1))


def _slice_from_lines(
    repo: str, path: str, symbol: str, kind: str, lines: list[str], start_line: int, end_line: int
) -> SymbolSlice:
    snippet = "\n".join(lines[start_line - 1 : end_line]).rstrip("\n")
    return SymbolSlice(
        repo=repo,
        path=path,
        symbol=symbol,
        kind=kind,
        start_line=start_line,
        end_line=end_line,
        text=snippet,
        md5=compute_slice_md5(snippet),
    )


def _python_node_slices(repo: str, path: str, lines: list[str], node: ast.stmt) -> list[SymbolSlice]:
    end = int(getattr(node, "end_lineno", getattr(node, "lineno", 1)))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [_slice_from_lines(repo, path, node.name, "function", lines, _python_node_start(node), end)]
    if isinstance(node, ast.ClassDef):
        methods = [
            _slice_from_lines(
                repo,
                path,
                f"{node.name}.{c.name}",
                "method",
                lines,
                _python_node_start(c),
                int(getattr(c, "end_lineno", c.lineno)),
            )
            for c in node.body
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        return [_slice_from_lines(repo, path, node.name, "class", lines, _python_node_start(node), end), *methods]
    if isinstance(node, ast.Assign):
        return [
            _slice_from_lines(repo, path, t.id, "const", lines, node.lineno, end)
            for t in node.targets
            if isinstance(t, ast.Name)
        ]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [_slice_from_lines(repo, path, node.target.id, "const", lines, node.lineno, end)]
    return []


def _index_python_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return ()
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return tuple(sl for node in tree.body for sl in _python_node_slices(repo, path, lines, node))


def _scan_quoted(text: str, position: int, *, multiline: bool) -> int:
    quote_ch, cursor = text[position], position + 1
    while cursor < len(text):
        ch = text[cursor]
        if ch == "\\":
            cursor += 2
            continue
        if ch == quote_ch:
            return cursor + 1
        if ch == "\n" and not multiline:
            return position + 1
        cursor += 1
    return len(text) if multiline else position + 1


def _is_rust_lifetime(text: str, position: int) -> bool:
    if _RUST_LIFETIME_RE.match(text[position:]) is None:
        return False
    prev_idx = position - 1
    while prev_idx >= 0 and text[prev_idx] in (" ", "\t"):
        prev_idx -= 1
    return prev_idx >= 0 and text[prev_idx] in ("<", "&", "+", ",")


def _literal_end(text: str, position: int) -> int:
    ch = text[position]
    if ch in ('"', "`"):
        return _scan_quoted(text, position, multiline=True)
    if ch == "'":
        return position + 1 if _is_rust_lifetime(text, position) else _scan_quoted(text, position, multiline=False)
    if text.startswith("//", position):
        nl = text.find("\n", position + 2)
        return len(text) if nl == -1 else nl
    if text.startswith("/*", position):
        end = text.find("*/", position + 2)
        return len(text) if end == -1 else end + 2
    return position + 1


def _scan_statement_end(text: str, start_pos: int, start_idx: int) -> int:
    bd = kd = pd = line_offset = 0
    saw_open, pos, max_lines = False, start_pos, limits.MAX_SYMBOL_SCAN_LINES
    while pos < len(text) and line_offset < max_lines:
        span_end = _literal_end(text, pos)
        if span_end > pos + 1:
            line_offset += text.count("\n", pos, span_end)
            pos = span_end
            continue
        ch = text[pos]
        if ch == "\n":
            line_offset += 1
        elif ch in _DEPTH_DELTAS:
            db, dk, dp = _DEPTH_DELTAS[ch]
            saw_open = saw_open or (pd == 0 and (db > 0 or (dk > 0 and bd == 0)))
            bd, kd, pd = max(0, bd + db), max(0, kd + dk), max(0, pd + dp)
            if saw_open and bd == kd == pd == 0:
                return start_idx + line_offset + 1
        elif ch == ";" and not saw_open and pd == 0:
            return start_idx + line_offset + 1
        pos += 1
    return start_idx + 1


def _index_brace_or_line_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm_text.split("\n")
    results: list[SymbolSlice] = []
    pos = 0
    for idx, line in enumerate(lines):
        for kind, pattern in BRACE_DECL_PATTERNS:
            if (match := pattern.match(line)) is not None:
                end_ln = _scan_statement_end(norm_text, pos, idx)
                results.append(_slice_from_lines(repo, path, match.group(1), kind, lines, idx + 1, end_ln))
                break
        pos += len(line) + 1
    return tuple(results)


def _yaml_node_span(lines: list[str], key_node: yaml.Node, val_node: yaml.Node) -> tuple[int, int]:
    start_line = key_node.start_mark.line + 1
    at_col0 = val_node.end_mark.column == 0 and val_node.end_mark.line > key_node.start_mark.line
    end_line = min(len(lines), max(start_line, val_node.end_mark.line + (0 if at_col0 else 1)))
    while end_line > start_line and not lines[end_line - 1].strip():
        end_line -= 1
    return start_line, end_line


def _index_yaml_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    try:
        root = yaml.compose(text, Loader=YAML_LOADER)
    except yaml.YAMLError:
        return ()
    if not isinstance(root, yaml.MappingNode):
        return ()
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    results: list[SymbolSlice] = []
    for k_node, v_node in root.value:
        if not isinstance(k_node, yaml.ScalarNode) or not k_node.value:
            continue
        results.append(
            _slice_from_lines(repo, path, k_node.value, "config", lines, *_yaml_node_span(lines, k_node, v_node))
        )
        if isinstance(v_node, yaml.MappingNode):
            for ck, cv in v_node.value:
                if isinstance(ck, yaml.ScalarNode) and ck.value:
                    cs, ce = _yaml_node_span(lines, ck, cv)
                    results.append(_slice_from_lines(repo, path, ck.value, "config", lines, cs, ce))
                    results.append(_slice_from_lines(repo, path, f"{k_node.value}.{ck.value}", "config", lines, cs, ce))
    return tuple(results)


def index_source_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    norm = path.lower()
    if norm.endswith(".py"):
        return _index_python_symbols(repo, path, text)
    if norm.endswith((".yml", ".yaml")):
        return _index_yaml_symbols(repo, path, text)
    return _index_brace_or_line_symbols(repo, path, text)


def _slice_from_indexed(indexed: Sequence[SymbolSlice], symbol: str) -> SymbolSlice | None:
    if (exact := next((item for item in indexed if item.symbol == symbol), None)) is not None:
        return exact
    if "." in symbol:
        parent, member = symbol.split(".", 1)
        for item in indexed:
            if item.symbol == parent and member in item.text:
                return replace(item, symbol=symbol, kind="method")
    return None


def slice_symbol(repo: str, path: str, text: str, symbol: str) -> SymbolSlice | None:
    if symbol in ("*", "<module>"):
        lines = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").split("\n")
        return _slice_from_lines(repo, path, symbol, "file", lines, 1, max(1, len(lines)))
    return _slice_from_indexed(index_source_symbols(repo, path, text), symbol)


def _cached_slice(
    repo: str, path: str, text: str, symbol: str, cache: dict[tuple[str, str], tuple[SymbolSlice, ...]]
) -> SymbolSlice | None:
    if symbol in ("*", "<module>"):
        return slice_symbol(repo, path, text, symbol)
    return _slice_from_indexed(cache.setdefault((repo, path), index_source_symbols(repo, path, text)), symbol)


def _pin_from_slice(pin: Pin, path: str, head_commit: str, sl: SymbolSlice) -> Pin:
    return replace(pin, path=path, commit=head_commit, md5=sl.md5, start_line=sl.start_line, end_line=sl.end_line)


def classify_pin(
    pin: Pin,
    *,
    head_commit: str,
    file_text: str | None,
    repo_files: Mapping[str, str] | None = None,
    excluded_patterns: tuple[str, ...] = (),
    symbol_cache: dict[tuple[str, str], tuple[SymbolSlice, ...]] | None = None,
) -> PinClassification:
    cache = symbol_cache if symbol_cache is not None else {}
    sliced = _cached_slice(pin.repo, pin.path, file_text, pin.symbol, cache) if file_text is not None else None
    if sliced is not None:
        kind = (
            PinDeltaKind.SAME
            if sliced.md5 == pin.md5
            else (PinDeltaKind.RECHECK if pin.quote in sliced.text else PinDeltaKind.STALE)
        )
        return PinClassification(kind=kind, pin=pin, updated_pin=_pin_from_slice(pin, pin.path, head_commit, sliced))
    for idx, (cand_path, cand_text) in enumerate(sorted(repo_files.items()) if repo_files else ()):
        if idx >= limits.MAX_REPO_SCAN_FILES:
            break
        if cand_path == pin.path or is_excluded_source_path(pin.repo, cand_path, excluded_patterns):
            continue
        cand = _cached_slice(pin.repo, cand_path, cand_text, pin.symbol, cache)
        if cand is not None and (cand.md5 == pin.md5 or pin.quote in cand.text):
            return PinClassification(
                kind=PinDeltaKind.RELOCATED,
                pin=pin,
                updated_pin=_pin_from_slice(pin, cand_path, head_commit, cand),
                relocated_from=pin.path,
            )
    return PinClassification(kind=PinDeltaKind.GONE, pin=pin)


def aggregate_pin_classifications(classifications: Sequence[PinClassification]) -> PinDeltaKind:
    if not classifications:
        return PinDeltaKind.SAME
    kinds = {c.kind for c in classifications}
    if kinds == {PinDeltaKind.GONE}:
        return PinDeltaKind.GONE
    if kinds & {PinDeltaKind.STALE, PinDeltaKind.GONE}:
        return PinDeltaKind.STALE
    if PinDeltaKind.RECHECK in kinds:
        return PinDeltaKind.RECHECK
    return PinDeltaKind.RELOCATED if PinDeltaKind.RELOCATED in kinds else PinDeltaKind.SAME


def _clean_diff_path(raw: str) -> str:
    cleaned = raw.strip().split("\t", 1)[0].strip().strip('"')
    return "" if cleaned == "/dev/null" else (cleaned[2:] if cleaned.startswith(("a/", "b/")) else cleaned)


def _finalize_diff_entry(
    old_path: str,
    path: str,
    is_new: bool,
    is_del: bool,
    added: set[int],
    touched: list[str],
    files: dict[str, FileDiffHunks],
) -> None:
    if not path and not old_path:
        return
    hunk = FileDiffHunks(
        path=path or old_path,
        old_path=old_path or path,
        is_new_file=is_new,
        is_deleted_file=is_del,
        added_lines=frozenset(added),
    )
    for key in (old_path, path):
        if key and key not in touched:
            touched.append(key)
    if path:
        files[path] = hunk
    if old_path and old_path not in files:
        files[old_path] = hunk


def parse_unified_diff(diff_text: str) -> ParsedDiff:
    touched: list[str] = []
    files: dict[str, FileDiffHunks] = {}
    old_path = path = ""
    is_new = is_del = False
    added: set[int] = set()
    cur: int | None = None
    for line in diff_text.splitlines():
        if (gm := _DIFF_GIT_RE.match(line)) is not None:
            _finalize_diff_entry(old_path, path, is_new, is_del, added, touched, files)
            old_path, path, is_new, is_del, added, cur = (
                gm.group(1).strip('"'),
                gm.group(2).strip('"'),
                False,
                False,
                set(),
                None,
            )
        elif line.startswith("new file mode"):
            is_new = True
        elif line.startswith("deleted file mode"):
            is_del = True
        elif line.startswith("--- "):
            cleaned = _clean_diff_path(line[4:])
            is_new, old_path = (True, old_path) if not cleaned else (is_new, cleaned)
        elif line.startswith("+++ "):
            cleaned = _clean_diff_path(line[4:])
            is_del, path = (True, path) if not cleaned else (is_del, cleaned)
        elif (hm := _HUNK_HEADER_RE.match(line)) is not None:
            cur = int(hm.group(1))
        elif cur is not None and line.startswith("+"):
            added.add(cur)
            cur += 1
        elif cur is not None and line.startswith(" "):
            cur += 1
    _finalize_diff_entry(old_path, path, is_new, is_del, added, touched, files)
    return ParsedDiff(touched_paths=tuple(touched), files=files)


def quote_lies_on_added_line(sliced: SymbolSlice, quote: str, parsed_diff: ParsedDiff) -> bool:
    file_hunks = parsed_diff.files.get(sliced.path)
    if file_hunks is None or not file_hunks.added_lines or not quote:
        return False
    start = 0
    while (idx := sliced.text.find(quote, start)) != -1:
        occ_start = sliced.start_line + sliced.text.count("\n", 0, idx)
        occ_end = occ_start + quote.count("\n")
        if any(ln in file_hunks.added_lines for ln in range(occ_start, occ_end + 1)):
            return True
        start = idx + 1
    return False


def find_unmapped_symbols(
    repo: str,
    parsed_diff: ParsedDiff,
    source_files: Mapping[str, str],
    live_facts: Iterable[Fact],
    excluded_patterns: tuple[str, ...] = (),
) -> tuple[CheckSymbolRef, ...]:
    pinned = {(p.path, p.symbol) for f in live_facts if f.state != FactState.RETIRED for p in f.pins if p.repo == repo}
    found: list[CheckSymbolRef] = []
    seen: set[tuple[str, str]] = set()
    for rel_path in parsed_diff.touched_paths:
        if is_excluded_source_path(repo, rel_path, excluded_patterns):
            continue
        hunks, text = parsed_diff.files.get(rel_path), source_files.get(rel_path)
        if (
            hunks is None
            or hunks.is_deleted_file
            or not hunks.added_lines
            or text is None
            or (rel_path, "*") in pinned
            or (rel_path, "<module>") in pinned
        ):
            continue
        for sl in index_source_symbols(repo, rel_path, text):
            key = (rel_path, sl.symbol)
            if (
                key not in pinned
                and key not in seen
                and any(sl.start_line <= ln <= sl.end_line for ln in hunks.added_lines)
            ):
                seen.add(key)
                found.append(CheckSymbolRef(repo=repo, path=rel_path, symbol=sl.symbol))
    return tuple(found)
