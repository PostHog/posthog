#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
from __future__ import annotations

import re
import ast
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
FEATURES = REPO_ROOT / ".agents" / "skills" / "verifying-workflows" / "features"
HOGFLOW_SCHEMA = REPO_ROOT / "nodejs" / "src" / "cdp" / "schema" / "hogflow.ts"
CHANNEL_SUMMARY = REPO_ROOT / "products" / "workflows" / "frontend" / "Channels" / "channelSummary.ts"
MANIFEST = REPO_ROOT / "products" / "workflows" / "manifest.tsx"
ROUTE_FILES = (
    REPO_ROOT / "products" / "workflows" / "backend" / "routes.py",
    REPO_ROOT / "products" / "messaging" / "backend" / "routes.py",
)
UNION_MEMBER = re.compile(r"^ {4}(?!//|\})(\S.*?)\s*(?://.*)?$", re.MULTILINE)
UNION_MEMBER_END = re.compile(r"^ {4}(\}.*?)\s*(?://.*)?$", re.MULTILINE)
UNION_MEMBER_TYPE = re.compile(r"^ {8}type: z\.literal\((['\"])([^'\"]+)\1\),\s*(?://.*)?$", re.MULTILINE)
STRING_ARRAY = re.compile(r"\s*(['\"][^'\"]+['\"]\s*,\s*)*(['\"][^'\"]+['\"]\s*,?\s*)?")
QUOTED = re.compile(r"['\"]([^'\"]+)['\"]")
SCENE_LINE = re.compile(r"^ {8}(?:(\w+): \{|\},)\s*(?://.*)?$")


class UnreadableSource(Exception):
    pass


def relative(path: Path) -> str:
    return str(path.relative_to(REPO_ROOT))


def block(text: str, opening: str, closing: str, path: Path) -> str:
    start = text.find(opening)
    end = text.find(closing, start + len(opening))
    if start < 0 or end < 0:
        raise UnreadableSource(f"`{opening.strip()}` is missing from {relative(path)}")
    return text[start + len(opening) : end]


def union_types(opening: str) -> set[str]:
    members = block(HOGFLOW_SCHEMA.read_text(), opening, "\n])", HOGFLOW_SCHEMA)
    declared = UNION_MEMBER.findall(members)
    ends = UNION_MEMBER_END.findall(members)
    types = [match[1] for match in UNION_MEMBER_TYPE.findall(members)]
    if (
        any(member != "z.object({" for member in declared)
        or any(end != "})," for end in ends)
        or len(ends) != len(declared)
        or len(types) != len(declared)
    ):
        raise UnreadableSource(
            f"a member of `{opening.strip()}` in {relative(HOGFLOW_SCHEMA)} is not "
            "a `z.object` with a quoted `type: z.literal(...)` of its own"
        )
    return set(types)


def catalog_channels() -> set[str]:
    entries = block(CHANNEL_SUMMARY.read_text(), "CATALOG_CHANNELS: ChannelType[] = [", "]", CHANNEL_SUMMARY)
    if not STRING_ARRAY.fullmatch(entries):
        raise UnreadableSource(f"CATALOG_CHANNELS in {relative(CHANNEL_SUMMARY)} holds more than quoted channel kinds")
    return set(QUOTED.findall(entries))


def code_lines(text: str, path: Path) -> list[str]:
    lines = []
    in_comment = False
    for line in map(str.rstrip, text.splitlines()):
        stripped = line.lstrip()
        if not in_comment and stripped.startswith("/*"):
            in_comment, stripped = True, stripped[2:]
        if in_comment:
            if "*/" in stripped:
                in_comment = False
                if stripped.split("*/", 1)[1].strip():
                    raise UnreadableSource(f"code follows a block comment on one line in {relative(path)}")
        elif stripped and not stripped.startswith("//"):
            lines.append(line)
    if in_comment:
        raise UnreadableSource(f"a block comment in {relative(path)} does not close")
    return lines


def scenes() -> set[str]:
    keys = set()
    for line in code_lines(block(MANIFEST.read_text(), "\n    scenes: {\n", "\n    },\n", MANIFEST), MANIFEST):
        if line.startswith(" " * 8) and not line.startswith(" " * 9):
            matched = SCENE_LINE.match(line)
            if matched is None:
                raise UnreadableSource(f"`{line.strip()}` in the scenes of {relative(MANIFEST)} is not a scene key")
            if matched.group(1):
                keys.add(matched.group(1))
    return keys


def literal_first_argument(call: ast.Call, path: Path) -> str:
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    raise UnreadableSource(
        f"the call on line {call.lineno} of {relative(path)} has no literal path as its first argument"
    )


def routes() -> tuple[set[str], set[str]]:
    api_routes: set[str] = set()
    webhooks: set[str] = set()
    for path in ROUTE_FILES:
        tree = ast.parse(path.read_text())
        api_routes |= registered_routes(tree, path)
        webhooks |= url_pattern_paths(tree, path)
    return api_routes, webhooks


def registered_routes(tree: ast.Module, path: Path) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "register":
            router = node.func.value
            if not isinstance(router, ast.Attribute):
                raise UnreadableSource(f"the register call on line {node.lineno} of {relative(path)} names no router")
            found.add(f"{router.attr}:{literal_first_argument(node, path)}")
    return found


def is_url_pattern_list(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id.endswith("urlpatterns")


def url_pattern_paths(tree: ast.Module, path: Path) -> set[str]:
    assignments = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and is_url_pattern_list(node.target)
        or isinstance(node, ast.Assign)
        and any(is_url_pattern_list(target) for target in node.targets)
    ]
    targets = [
        target
        for assignment in assignments
        for target in ([assignment.target] if isinstance(assignment, ast.AnnAssign) else assignment.targets)
    ]
    names = [target.id for target in targets if isinstance(target, ast.Name)]
    if sum(map(is_url_pattern_list, ast.walk(tree))) != len(assignments) or len(set(names)) != len(names):
        raise UnreadableSource(f"a URL pattern list in {relative(path)} is used or changed after its assignment")
    paths = set()
    for assignment in assignments:
        calls = assignment.value.elts if isinstance(assignment.value, ast.List) else [assignment.value]
        for call in calls:
            if not isinstance(call, ast.Call):
                raise UnreadableSource(
                    f"the URL patterns on line {assignment.lineno} of {relative(path)} are not calls"
                )
            paths.add(literal_first_argument(call, path))
    return paths


def surfaces_in_code() -> dict[str, set[str]]:
    api_routes, webhooks = routes()
    return {
        "trigger_types": union_types("const HogFlowTriggerSchema = z.discriminatedUnion('type', ["),
        "action_types": union_types("export const HogFlowActionSchema = z.discriminatedUnion('type', ["),
        "channels": catalog_channels(),
        "api_routes": api_routes,
        "webhooks": webhooks,
        "scenes": scenes(),
    }


def covers(path: Path) -> dict[str, list[str]]:
    parts = path.read_text().split("---\n", 2)
    front = yaml.safe_load(parts[1]) if parts[0] == "" and len(parts) == 3 else None
    listed = front.get("covers") if isinstance(front, dict) else None
    if not isinstance(listed, dict) or not all(
        isinstance(names, list) and all(isinstance(name, str) for name in names) for names in listed.values()
    ):
        raise UnreadableSource(f"{path.name} needs front matter whose `covers` maps each kind to a list of names")
    return listed


def surfaces_in_map() -> dict[str, set[str]]:
    listed: dict[str, set[str]] = {}
    for path in sorted(FEATURES.glob("*.md")):
        if path.name == "README.md":
            continue
        for kind, names in covers(path).items():
            listed.setdefault(kind, set()).update(names)
    return listed


def gaps(in_code: dict[str, set[str]], in_map: dict[str, set[str]]) -> list[str]:
    lines = [f"unknown kind `{kind}` in a feature file" for kind in sorted(in_map.keys() - in_code.keys())]
    for kind, names in sorted(in_code.items()):
        listed = in_map.get(kind, set())
        lines += [f"{kind}: `{name}` is in the code but no feature file lists it" for name in sorted(names - listed)]
        lines += [f"{kind}: `{name}` is listed but the code no longer has it" for name in sorted(listed - names)]
    return lines


def main() -> int:
    try:
        in_code = surfaces_in_code()
        found = gaps(in_code, surfaces_in_map())
    except UnreadableSource as error:
        print(f"The Workflows feature map check cannot read its sources: {error}.")
        print("Declare the surface the way the others are declared, or teach this script to read the new form.")
        return 1
    if found:
        print("The Workflows feature map is out of step with the code:")
        for line in found:
            print(f"  {line}")
        print(
            "Update the `covers` front matter of the feature file in "
            ".agents/skills/verifying-workflows/features/ that owns each item, or add a feature file for it."
        )
        return 1
    print(f"The Workflows feature map lists all {sum(map(len, in_code.values()))} surfaces in the code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
