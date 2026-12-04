"""Bounded file I/O, repo-relative path validation, and hardened `git` subprocess helpers."""

from __future__ import annotations

import os
import re
import json
import fcntl
import base64
import tempfile
import subprocess
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from . import limits
from .schema import FactsValidationError

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_LOCK_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CLEAN_GIT_ENV_KEYS = ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE")
_HELD_REGISTER_LOCKS: dict[tuple[int, Path], int] = {}


class PorcelainEntry(NamedTuple):
    xy: str
    path: str


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFilePatch:
    path: str
    status: str
    content_b64: str = ""
    patch: str = ""


class RegisterLock:
    """Re-entrant per-process `fcntl.flock` context manager for a product register."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._fd: int | None = None
        self._key: tuple[int, Path] | None = None

    def __enter__(self) -> RegisterLock:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        resolved = self._lock_path.resolve()
        key = (os.getpid(), resolved)
        if _HELD_REGISTER_LOCKS.get(key, 0) > 0:
            _HELD_REGISTER_LOCKS[key] += 1
            self._key = key
            self._fd = None
            return self
        fd = os.open(resolved, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        _HELD_REGISTER_LOCKS[key] = 1
        self._key = key
        self._fd = fd
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._key is None:
            return
        remaining = _HELD_REGISTER_LOCKS.get(self._key, 1) - 1
        if remaining > 0:
            _HELD_REGISTER_LOCKS[self._key] = remaining
            self._key = None
            return
        _HELD_REGISTER_LOCKS.pop(self._key, None)
        self._key = None
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def make_register_lock(lock_dir: Path, product: str) -> RegisterLock:
    safe_prod = _SAFE_LOCK_NAME_RE.sub("_", product.strip()) or "register"
    return RegisterLock(lock_dir / f".{safe_prod}.lock")


def yaml_load(text: str) -> object:
    try:
        return yaml.load(text, Loader=YAML_LOADER)
    except yaml.YAMLError as err:
        raise FactsValidationError(f"Malformed YAML: {err}") from err


def yaml_dump(data: object, *, allow_unicode: bool = False) -> str:
    return yaml.dump(data, Dumper=YAML_DUMPER, sort_keys=False, allow_unicode=allow_unicode)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def resolve_safe_repo_path(root: Path, rel_path: str) -> Path:
    if (
        not rel_path
        or "\\" in rel_path
        or any(ord(ch) < 32 for ch in rel_path)
        or any(seg in ("", ".", "..") for seg in rel_path.split("/"))
    ):
        raise FactsValidationError(f"Unsafe repository path: {rel_path!r}")
    rel = Path(rel_path)
    if rel.is_absolute():
        raise FactsValidationError(f"Unsafe repository path: {rel_path!r}")
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise FactsValidationError(f"Symlink repository path rejected: {rel_path!r}")
    try:
        root_resolved = root.resolve()
        candidate = (root / rel).resolve()
        candidate.relative_to(root_resolved)
    except (OSError, ValueError) as err:
        raise FactsValidationError(f"Repository path escapes root {root}: {rel_path!r}") from err
    return candidate


def read_bytes_bounded(path: Path, max_bytes: int, *, label: str = "file") -> bytes:
    try:
        stat = path.stat()
    except OSError as err:
        raise FactsValidationError(f"Unable to read {label} {path}: {err}") from err
    if stat.st_size > max_bytes:
        raise FactsValidationError(f"{label} {path} exceeds {max_bytes} bytes ({stat.st_size} bytes).")
    try:
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as err:
        raise FactsValidationError(f"Unable to read {label} {path}: {err}") from err
    if len(data) > max_bytes:
        raise FactsValidationError(f"{label} {path} exceeds {max_bytes} bytes.")
    return data


def read_text_bounded(path: Path, max_bytes: int, *, label: str = "file") -> str:
    raw = read_bytes_bounded(path, max_bytes, label=label)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise FactsValidationError(f"Invalid UTF-8 in {label} {path}: {err}") from err


def load_json_bounded(path: Path, max_bytes: int, *, label: str = "JSON file") -> object:
    text = read_text_bounded(path, max_bytes, label=label)
    try:
        return json.loads(text)
    except ValueError as err:
        raise FactsValidationError(f"Malformed JSON in {label} {path}: {err}") from err


def load_yaml_bounded(path: Path, max_bytes: int, *, label: str = "YAML file") -> object:
    text = read_text_bounded(path, max_bytes, label=label)
    try:
        return yaml.load(text, Loader=YAML_LOADER)
    except yaml.YAMLError as err:
        raise FactsValidationError(f"Malformed YAML in {label} {path}: {err}") from err


def load_yaml_if_exists(path: Path, max_bytes: int, *, label: str = "YAML file") -> object:
    return load_yaml_bounded(path, max_bytes, label=label) if path.is_file() else None


def run_git_safe(
    args: Sequence[str],
    *,
    clean_git_env: bool = False,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    base_env = (
        {k: v for k, v in os.environ.items() if k not in _CLEAN_GIT_ENV_KEYS} if clean_git_env else dict(os.environ)
    )
    base_env["GIT_TERMINAL_PROMPT"] = "0"
    limit = timeout if timeout is not None else limits.GIT_SUBPROCESS_TIMEOUT_SECONDS
    try:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=limit,
            env=base_env,
        )
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError) as err:
        raise FactsValidationError(f"git command failed: {err}") from err


def resolve_git_commit_sha(repo_dir: Path, ref: str, *, label: str = "docs-base-present") -> str:
    cleaned = ref.strip() if isinstance(ref, str) else ""
    if not cleaned or cleaned.startswith("-") or any(ord(ch) < 32 for ch in cleaned):
        raise FactsValidationError(f"{label}: invalid commit {ref!r}.")
    proc = run_git_safe(
        ("-C", str(repo_dir), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{cleaned}^{{commit}}"),
        clean_git_env=True,
    )
    sha = proc.stdout.strip()
    if proc.returncode != 0 or _HEX40_RE.fullmatch(sha) is None:
        raise FactsValidationError(f"{label}: invalid commit {ref!r}.")
    return sha


def extract_hunks_only(diff_stdout: str) -> str:
    lines = diff_stdout.splitlines(keepends=True)
    return "".join(lines[next((idx for idx, line in enumerate(lines) if line.startswith("@@ ")), len(lines)) :])


def no_index_hunk_patch(base_text: str, head_text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        b_path, h_path = Path(tmp, "base"), Path(tmp, "head")
        b_path.write_text(base_text, encoding="utf-8")
        h_path.write_text(head_text, encoding="utf-8")
        proc = run_git_safe(
            ("diff", "--no-index", "--no-ext-diff", "--no-textconv", "--unified=3", str(b_path), str(h_path)),
            clean_git_env=True,
        )
        return extract_hunks_only(proc.stdout)


def iter_porcelain_z(raw_stdout: str) -> list[PorcelainEntry]:
    entries: list[PorcelainEntry] = []
    tokens = raw_stdout.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        xy, rel = entry[:2], entry[3:]
        if "R" in xy or "C" in xy:
            idx += 1
        entries.append(PorcelainEntry(xy=xy, path=rel))
    return entries


def collect_changed_doc_paths(docs_dir: Path, resolved_sha: str) -> list[str]:
    paths: set[str] = set()
    diff_proc = run_git_safe(
        (
            "-C",
            str(docs_dir),
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-status",
            "--no-renames",
            "-z",
            resolved_sha,
        ),
        clean_git_env=True,
    )
    if diff_proc.returncode == 0 and diff_proc.stdout:
        tokens = [t for t in diff_proc.stdout.split("\0") if t]
        paths.update(tokens[i] for i in range(1, len(tokens), 2) if tokens[i].lower().endswith((".md", ".mdx")))
    untracked = run_git_safe(
        ("-C", str(docs_dir), "ls-files", "--others", "--exclude-standard", "-z"), clean_git_env=True
    )
    if untracked.returncode == 0 and untracked.stdout:
        paths.update(r for r in untracked.stdout.split("\0") if r and r.lower().endswith((".md", ".mdx")))
    return sorted(paths)


def _is_atomic_tmp(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return name.startswith(".") and name.endswith(".tmp")


def _patch_for_status_line(repo_root: Path, xy: str, rel_path: str) -> StagedFilePatch:
    full_path = resolve_safe_repo_path(repo_root, rel_path)
    if "D" in xy or not full_path.exists():
        return StagedFilePatch(path=rel_path, status="deleted")
    raw_bytes = read_bytes_bounded(full_path, limits.MAX_FACTS_FILE_BYTES, label=f"staged file {rel_path}")
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    if "?" in xy or "A" in xy:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as err:
            raise FactsValidationError(f"Non-UTF-8 staged file {rel_path}: {err}") from err
        return StagedFilePatch(path=rel_path, status="added", content_b64=b64, patch=no_index_hunk_patch("", text))
    diff_out = run_git_safe(
        ("-C", str(repo_root), "diff", "--no-ext-diff", "--no-textconv", "--unified=3", "HEAD", "--", rel_path),
        clean_git_env=True,
    ).stdout
    return StagedFilePatch(path=rel_path, status="modified", content_b64=b64, patch=extract_hunks_only(diff_out))


def collect_git_staged_files(repo_root: Path, product: str) -> tuple[str, tuple[StagedFilePatch, ...]]:
    if not (repo_root / ".git").exists():
        return "", ()
    rev = run_git_safe(("-C", str(repo_root), "rev-parse", "--verify", "HEAD"), clean_git_env=True)
    if rev.returncode != 0:
        return "", ()
    head_sha = rev.stdout.strip()
    status_proc = run_git_safe(
        ("-C", str(repo_root), "status", "--porcelain", "-uall", "-z", "--", "facts/"), clean_git_env=True
    )
    if status_proc.returncode != 0:
        return head_sha, ()
    allowed = {
        "facts/repos.yml",
        f"facts/data/{product}.codes.yml",
        f"facts/data/{product}.docsmap.json",
        f"facts/data/{product}.reach.json",
    }
    prefixes = (f"facts/outline/{product}/", f"facts/facts/{product}/")
    patches = [
        _patch_for_status_line(repo_root, entry.xy, entry.path)
        for entry in iter_porcelain_z(status_proc.stdout)
        if not _is_atomic_tmp(entry.path) and (entry.path in allowed or entry.path.startswith(prefixes))
    ]
    return head_sha, tuple(patches)


def _greedy_exact_match(a: Sequence[str], b: Sequence[str], prefix: int, matched: set[int]) -> set[int]:
    positions: dict[str, deque[int]] = {}
    for idx, text in enumerate(a):
        positions.setdefault(text, deque()).append(idx)
    cursor = -1
    for j, text in enumerate(b):
        queue = positions.get(text)
        while queue and queue[0] <= cursor:
            queue.popleft()
        if queue:
            cursor = queue.popleft()
            matched.add(prefix + j)
    return matched


def lcs_matched_target_indices(base_texts: Sequence[str], curr_texts: Sequence[str]) -> set[int]:
    prefix, limit = 0, min(len(base_texts), len(curr_texts))
    while prefix < limit and base_texts[prefix] == curr_texts[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and base_texts[-1 - suffix] == curr_texts[-1 - suffix]:
        suffix += 1
    matched = set(range(prefix)) | set(range(len(curr_texts) - suffix, len(curr_texts)))
    a, b = base_texts[prefix : len(base_texts) - suffix], curr_texts[prefix : len(curr_texts) - suffix]
    m, n = len(a), len(b)
    if m == 0 or n == 0:
        return matched
    if m * n > limits.MAX_MDX_LCS_CELLS:
        return _greedy_exact_match(a, b, prefix, matched)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        row, nxt, ai = dp[i], dp[i + 1], a[i]
        for j in range(n - 1, -1, -1):
            row[j] = nxt[j + 1] + 1 if ai == b[j] else (nxt[j] if nxt[j] >= row[j + 1] else row[j + 1])
    i = j = 0
    while i < m and j < n:
        if a[i] == b[j]:
            matched.add(prefix + j)
            i, j = i + 1, j + 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return matched
