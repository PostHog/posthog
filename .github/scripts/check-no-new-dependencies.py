#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Fail when a branch adds a third-party dependency without human approval.

Every new dependency is code we do not review and a new way for a compromised release to reach
us, so this repo takes no new ones. The check reads the dependency manifests of every ecosystem
in the repo at the merge base and at HEAD, and fails on a name that HEAD declares and no
manifest declared before. Moving a dependency between manifests, bumping a version, and using
a library that is already declared elsewhere in the repo all pass.

A person approves a new dependency by adding `<ecosystem>:<name>` to `EXEMPT` below, which
shows up in review. Ecosystems: npm, python, go, cargo.

    check-no-new-dependencies.py --against origin/master [--head HEAD]
"""

from __future__ import annotations

import re
import sys
import json
import tomllib
import argparse
import subprocess
from collections import defaultdict
from pathlib import PurePosixPath

# Approved new dependencies, one exact `<ecosystem>:<name>` each, added by hand after a human
# agreed in the pull request. Python names are normalized (lowercase, `-` for `_` and `.`).
EXEMPT: frozenset[str] = frozenset()

# Manifests that no shipped artifact installs from: eval fixtures are sample projects for agents to read.
IGNORED_PREFIXES: tuple[str, ...] = ("hog/evals/fixtures/",)

NPM_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
NPM_LOCAL_SPECS = ("workspace:", "link:", "file:")
CARGO_SECTIONS = ("dependencies", "dev-dependencies", "build-dependencies")

# name -> declared names / names of packages this repo owns, for one manifest
Parsed = tuple[set[str], set[str]]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _python_name(requirement: str) -> str | None:
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else None


def _parse_package_json(text: str) -> Parsed:
    data = json.loads(text)
    deps: set[str] = set()
    internal = {data["name"]} if isinstance(data.get("name"), str) else set()
    for section in NPM_SECTIONS:
        for name, spec in (data.get(section) or {}).items():
            spec = str(spec)
            if spec.startswith(NPM_LOCAL_SPECS):
                internal.add(name)
            elif spec.startswith("npm:"):
                # An alias installs the package named after `npm:`, whatever the key says.
                deps.add(spec[len("npm:") :].rsplit("@", 1)[0] or name)
            else:
                deps.add(name)
    return deps, internal


def _parse_pyproject(text: str) -> Parsed:
    data = tomllib.loads(text)
    requirements: list[object] = []
    requirements += data.get("build-system", {}).get("requires", [])
    requirements += data.get("project", {}).get("dependencies", [])
    for group in data.get("project", {}).get("optional-dependencies", {}).values():
        requirements += group
    for group in data.get("dependency-groups", {}).values():
        requirements += group
    requirements += data.get("tool", {}).get("uv", {}).get("dev-dependencies", [])

    # `{include-group = ...}` entries are dicts that name no package.
    deps = {name for req in requirements if isinstance(req, str) and (name := _python_name(req))}
    internal = {name for name in [_python_name(data.get("project", {}).get("name", ""))] if name}
    for source, spec in data.get("tool", {}).get("uv", {}).get("sources", {}).items():
        if isinstance(spec, dict) and (spec.get("workspace") or "path" in spec):
            internal.add(_python_name(source) or source)
    return deps, internal


def _parse_requirements_txt(text: str) -> Parsed:
    deps = set()
    for line in text.splitlines():
        line = line.split(" #")[0].strip()
        if line and not line.startswith(("#", "-")):
            if name := _python_name(line):
                deps.add(name)
    return deps, set()


def _parse_go_mod(text: str) -> Parsed:
    deps: set[str] = set()
    internal: set[str] = set()
    in_require = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("module "):
            internal.add(line.split()[1])
        elif line.startswith("require ("):
            in_require = True
        elif in_require and line == ")":
            in_require = False
        else:
            entry = line[len("require ") :] if line.startswith("require ") else line if in_require else ""
            # `// indirect` marks a transitive module, which `go mod tidy` manages and the build graph decides.
            if entry and not entry.startswith("//") and "// indirect" not in entry:
                deps.add(entry.split()[0])
    return deps, internal


def _parse_cargo_toml(text: str) -> Parsed:
    data = tomllib.loads(text)
    tables: list[dict] = [data.get(section, {}) for section in CARGO_SECTIONS]
    tables.append(data.get("workspace", {}).get("dependencies", {}))
    for target in data.get("target", {}).values():
        tables += [target.get(section, {}) for section in CARGO_SECTIONS]

    deps: set[str] = set()
    internal = {data["package"]["name"]} if isinstance(data.get("package", {}).get("name"), str) else set()
    for table in tables:
        for name, spec in table.items():
            if isinstance(spec, dict) and "path" in spec:
                internal.add(name)
            else:
                # `package = "x"` renames the dependency, so the real crate is the one it names.
                deps.add(spec.get("package", name) if isinstance(spec, dict) else name)
    return deps, internal


def _parser_for(path: str) -> tuple[str, object] | None:
    if path.startswith(IGNORED_PREFIXES):
        return None
    name = PurePosixPath(path).name
    if name == "package.json":
        return "npm", _parse_package_json
    if name == "pyproject.toml":
        return "python", _parse_pyproject
    if re.fullmatch(r"requirements.*\.txt", name):
        return "python", _parse_requirements_txt
    if name == "go.mod":
        return "go", _parse_go_mod
    if name == "Cargo.toml":
        return "cargo", _parse_cargo_toml
    return None


class Parsers:
    """Reads manifests from git objects. A blob that did not change parses once for both revisions."""

    def __init__(self) -> None:
        self._cache: dict[str, Parsed] = {}

    def read(self, rev: str) -> tuple[dict[str, dict[str, set[str]]], dict[str, set[str]]]:
        """Returns `{ecosystem: {name: {manifest paths}}}` and `{ecosystem: names this repo owns}`."""
        declared: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        internal: dict[str, set[str]] = defaultdict(set)
        for entry in _git("ls-tree", "-r", "-z", rev).split("\0"):
            if not entry:
                continue
            meta, path = entry.split("\t", 1)
            found = _parser_for(path)
            if not found:
                continue
            ecosystem, parse = found
            sha = meta.split()[2]
            if sha not in self._cache:
                try:
                    self._cache[sha] = parse(_git("cat-file", "blob", sha))  # type: ignore[operator]
                except (ValueError, KeyError, tomllib.TOMLDecodeError) as error:
                    raise SystemExit(f"Could not parse {path} at {rev}: {error!r}") from error
            deps, owned = self._cache[sha]
            for name in deps:
                declared[ecosystem][name].add(path)
            internal[ecosystem] |= owned
        return declared, internal


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--against", default="origin/master", help="diff base ref")
    parser.add_argument("--head", default="HEAD", help="revision to check")
    args = parser.parse_args()

    try:
        merge_base = _git("merge-base", args.against, args.head).strip()
    except subprocess.CalledProcessError:
        print(f"No merge base with {args.against}, so the dependency check did not run.", file=sys.stderr)
        return 2

    reader = Parsers()
    before, _ = reader.read(merge_base)
    after, internal = reader.read(args.head)

    offenders = sorted(
        (ecosystem, name, sorted(paths))
        for ecosystem, names in after.items()
        for name, paths in names.items()
        if name not in before[ecosystem] and name not in internal[ecosystem] and f"{ecosystem}:{name}" not in EXEMPT
    )
    if not offenders:
        return 0

    print("This branch adds third-party dependencies, which this repo does not take:")
    for ecosystem, name, paths in offenders:
        print(f"  {ecosystem}:{name}  ({', '.join(paths)})")
    print(
        "\nPrefer the standard library, or code that is already in this repo or in a dependency it already uses.\n"
        "A dependency that must be added needs human approval: ask in the pull request, then add its exact\n"
        "`<ecosystem>:<name>` to `EXEMPT` in .github/scripts/check-no-new-dependencies.py."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
