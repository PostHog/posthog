from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Collection, Mapping
from pathlib import Path

_ASSIGNMENT_RE = re.compile(r"^(?P<prefix>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=(?P<value>.*)$")
_SAFE_VALUE_RE = re.compile(r"[A-Za-z0-9_\-.:/,@+=*]*")
_PEM_VALUE_RE = re.compile(r"-----BEGIN PRIVATE KEY-----(?:\\n[A-Za-z0-9+/=]+)+\\n-----END PRIVATE KEY-----")
_INLINE_COMMENT_RE = re.compile(r"\s+#.*$")


def copy_private(source: Path, target: Path) -> None:
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(source.read_bytes())


def read(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def write(path: Path, text: str) -> None:
    path = path.resolve()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.tmp-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def values(text: str, *, unquote: bool = True) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        match = _ASSIGNMENT_RE.match(line)
        if match:
            raw = match.group("value")
            found.setdefault(match.group("key"), []).append(_unquote(raw) if unquote else raw.rstrip())
    return found


def is_safe_value(value: str) -> bool:
    return _SAFE_VALUE_RE.fullmatch(value) is not None or _PEM_VALUE_RE.fullmatch(value) is not None


def edit(
    text: str,
    *,
    assign: Mapping[str, str],
    disable: Collection[str],
    remove: Collection[str],
    disable_marker: str,
    header: str,
) -> str:
    assert not set(assign) & set(disable)
    assert not set(assign) & set(remove)
    assert not set(disable) & set(remove)
    for value in assign.values():
        assert is_safe_value(value), "values must be plain or an escaped PEM key"

    lines = text.splitlines(keepends=True)
    missing = dict(assign)
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        match = _ASSIGNMENT_RE.match(body)
        if match is None:
            continue
        key = match.group("key")
        if key in remove:
            lines[index] = ""
        elif key in assign:
            lines[index] = f"{match.group('prefix')}{key}={_render(assign[key])}{ending}"
            missing.pop(key, None)
        elif key in disable:
            lines[index] = f"{disable_marker}{body}{ending}"

    if missing:
        newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        if not any(line.rstrip("\r\n") == header for line in lines):
            if lines and lines[-1].strip():
                lines.append(newline)
            lines.append(f"{header}{newline}")
        lines.extend(f"{key}={_render(value)}{newline}" for key, value in missing.items())
    return "".join(lines)


def _render(value: str) -> str:
    return value if _SAFE_VALUE_RE.fullmatch(value) else f'"{value}"'


def _unquote(raw: str) -> str:
    value = raw.strip()
    if value[:1] in ('"', "'"):
        closing = value.find(value[0], 1)
        if closing > 0:
            return value[1:closing]
    return _INLINE_COMMENT_RE.sub("", raw).strip()
