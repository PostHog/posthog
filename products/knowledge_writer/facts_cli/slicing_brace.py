"""Brace-language declaration and class/struct/impl method slicing helpers."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from . import limits


class _MemberMatch(NamedTuple):
    name: str
    scan_kind: str


class _BraceStep(NamedTuple):
    depth: int
    next_idx: int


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

_TYPE_ALIAS_RE = re.compile(r"^\s*(?:export\s+|pub(?:\([^)\n]*\))?\s+)?type\s+[A-Za-z_][A-Za-z0-9_]*")
_RUST_IMPL_RE = re.compile(
    r"^\s*(?:unsafe\s+)?impl(?:\s*<[^>\n]*>)?\s+"
    r"(?:[A-Za-z_][A-Za-z0-9_:<>]*\s+for\s+)?([A-Za-z_][A-Za-z0-9_]*)"
)
_GO_RECV_RE = re.compile(
    r"^\s*func\s+\(\s*[A-Za-z_][A-Za-z0-9_]*\s+\*?([A-Za-z_][A-Za-z0-9_]*)\s*\)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_CLASS_METHOD_RE = re.compile(
    r"^\s*(?:(?:pub(?:\([^)\n]*\))?|export|public|private|protected|internal|fileprivate|"
    r"static|readonly|override|final|abstract|async|mutating|factory|virtual|open|suspend|"
    r"inline|get|set)\s+)*"
    r"(?:[A-Za-z_$][A-Za-z0-9_$]*\.)?([A-Za-z_$][A-Za-z0-9_$]*)(?:\s*<[^>\n]*>)?\s*\("
)
_CLASS_ARROW_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|readonly|override)\s+)*"
    r"([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]+)?=\s*(?:async\s+)?"
    r"(?:\([^)\n]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]+)?=>"
)
_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "throw",
        "new",
        "await",
        "typeof",
        "delete",
        "else",
        "do",
        "try",
        "finally",
        "case",
        "super",
        "this",
        "where",
    }
)
_RUST_LIFETIME_RE = re.compile(r"^'[A-Za-z_][A-Za-z0-9_]*(?!')")
_DEPTH_DELTAS: dict[str, tuple[int, int, int]] = {
    "{": (1, 0, 0),
    "}": (-1, 0, 0),
    "[": (0, 1, 0),
    "]": (0, -1, 0),
    "(": (0, 0, 1),
    ")": (0, 0, -1),
}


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


def _is_assign_eq(text: str, pos: int) -> bool:
    prev_ch = text[pos - 1] if pos > 0 else ""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""
    return prev_ch not in ("=", "!", "<", ">") and next_ch not in ("=", ">")


def _continues_after_close(text: str, pos: int, close_ch: str) -> bool:
    cursor = pos
    while cursor < len(text) and text[cursor] in (" ", "\t"):
        cursor += 1
    if cursor >= len(text):
        return False
    if close_ch == "}":
        return text[cursor] == "{"
    if close_ch == "]":
        return text[cursor] in ("{", "[") or text.startswith("=>", cursor)
    return False


@dataclass(frozen=False, kw_only=True, slots=True)
class _ScanState:
    bd: int = 0
    kd: int = 0
    pd: int = 0
    line_offset: int = 0
    saw_open: bool = False
    saw_eq: bool = False


def _apply_depth_char(text: str, pos: int, ch: str, st: _ScanState, allow_bracket: bool) -> bool:
    db, dk, dp = _DEPTH_DELTAS[ch]
    if st.pd == 0 and (db > 0 or (dk > 0 and st.bd == 0 and allow_bracket and st.saw_eq)):
        st.saw_open = True
    st.bd, st.kd, st.pd = max(0, st.bd + db), max(0, st.kd + dk), max(0, st.pd + dp)
    if not (st.saw_open and st.bd == st.kd == st.pd == 0):
        return False
    if _continues_after_close(text, pos + 1, ch):
        st.saw_open = False
        return False
    return True


def _scan_statement_end(
    text: str, start_pos: int, start_idx: int, *, kind: str = "const", max_end_line: int | None = None
) -> int:
    allow_bracket = kind in ("const", "type")
    st = _ScanState()
    pos, max_lines = start_pos, limits.MAX_SYMBOL_SCAN_LINES
    while pos < len(text) and st.line_offset < max_lines:
        if max_end_line is not None and start_idx + st.line_offset + 1 > max_end_line:
            return max_end_line
        if (span_end := _literal_end(text, pos)) > pos + 1:
            st.line_offset += text.count("\n", pos, span_end)
            pos = span_end
            continue
        ch = text[pos]
        if ch == "\n":
            st.line_offset += 1
        elif ch == "=" and st.bd == st.kd == st.pd == 0 and _is_assign_eq(text, pos):
            st.saw_eq = True
        elif ch == "}" and st.bd == 0 and not st.saw_open:
            return max(start_idx + 1, start_idx + st.line_offset)
        elif ch in _DEPTH_DELTAS and _apply_depth_char(text, pos, ch, st, allow_bracket):
            return start_idx + st.line_offset + 1
        elif ch == ";" and not st.saw_open and st.pd == 0:
            return start_idx + st.line_offset + 1
        pos += 1
    return start_idx + 1


def _find_container_body_start(text: str, start_pos: int, end_pos: int) -> int | None:
    pd = 0
    pos = start_pos
    while pos < end_pos:
        if (span_end := _literal_end(text, pos)) > pos + 1:
            pos = span_end
            continue
        ch = text[pos]
        if ch == "(":
            pd += 1
        elif ch == ")":
            pd = max(0, pd - 1)
        elif ch == "{" and pd == 0:
            return pos + 1
        pos += 1
    return None


def _match_member_header(line: str) -> _MemberMatch | None:
    if (fn_m := BRACE_DECL_PATTERNS[1][1].match(line)) is not None:
        return _MemberMatch(name=fn_m.group(1), scan_kind="method")
    if (m := _CLASS_METHOD_RE.match(line)) is not None:
        name = m.group(1)
        if name not in _CONTROL_KEYWORDS:
            return _MemberMatch(name=name, scan_kind="method")
    if (am := _CLASS_ARROW_RE.match(line)) is not None:
        name = am.group(1)
        if name not in _CONTROL_KEYWORDS:
            return _MemberMatch(name=name, scan_kind="const")
    return None


def _line_offsets(lines: list[str]) -> list[int]:
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    return offsets


def _advance_line_brace_depth(text: str, pos: int, line_end: int, depth: int, line_idx: int) -> _BraceStep:
    """Scan from `pos` through `line_end` (jumping past multi-line comments/strings); return `(depth, next_idx)`."""
    while pos < line_end:
        if (span_end := _literal_end(text, pos)) > pos + 1:
            if span_end > line_end:
                return _BraceStep(depth=depth, next_idx=line_idx + text.count("\n", pos, span_end) + 1)
            pos = span_end
            continue
        ch = text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        pos += 1
    return _BraceStep(depth=depth, next_idx=line_idx + 1)


def _scan_container_methods(
    norm_text: str,
    lines: list[str],
    offsets: list[int],
    owner: str,
    start_idx: int,
    end_ln: int,
    emit: Callable[[str, str, int, int], None],
) -> None:
    end_pos = offsets[end_ln - 1] + len(lines[end_ln - 1]) if end_ln <= len(lines) else len(norm_text)
    body_pos = _find_container_body_start(norm_text, offsets[start_idx], end_pos)
    if body_pos is None:
        return
    body_line = norm_text.count("\n", 0, body_pos)
    depth, idx = _advance_line_brace_depth(
        norm_text, body_pos, offsets[body_line] + len(lines[body_line]), 1, body_line
    )
    while idx < end_ln and depth > 0:
        if depth == 1 and (matched := _match_member_header(lines[idx])) is not None:
            member_name, scan_kind = matched
            m_end = _scan_statement_end(norm_text, offsets[idx], idx, kind=scan_kind, max_end_line=end_ln - 1)
            emit(f"{owner}.{member_name}", "method", idx + 1, m_end)
            idx = max(idx + 1, m_end)
            continue
        depth, idx = _advance_line_brace_depth(norm_text, offsets[idx], offsets[idx] + len(lines[idx]), depth, idx)


def index_brace_symbols_with_emit(
    text: str,
    emit: Callable[[str, str, int, int], None],
) -> None:
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm_text.split("\n")
    offsets = _line_offsets(lines)
    for idx, line in enumerate(lines):
        pos = offsets[idx]
        if (go_m := _GO_RECV_RE.match(line)) is not None:
            end_ln = _scan_statement_end(norm_text, pos, idx, kind="function")
            emit(go_m.group(2), "function", idx + 1, end_ln)
            emit(f"{go_m.group(1)}.{go_m.group(2)}", "method", idx + 1, end_ln)
            continue
        if (impl_m := _RUST_IMPL_RE.match(line)) is not None:
            end_ln = _scan_statement_end(norm_text, pos, idx, kind="class")
            _scan_container_methods(norm_text, lines, offsets, impl_m.group(1), idx, end_ln, emit)
            continue
        for kind, pattern in BRACE_DECL_PATTERNS:
            if (match := pattern.match(line)) is not None:
                scan_kind = "type" if kind == "class" and _TYPE_ALIAS_RE.match(line) else kind
                end_ln = _scan_statement_end(norm_text, pos, idx, kind=scan_kind)
                emit(match.group(1), kind, idx + 1, end_ln)
                if kind == "class" and scan_kind != "type":
                    _scan_container_methods(norm_text, lines, offsets, match.group(1), idx, end_ln, emit)
                break
