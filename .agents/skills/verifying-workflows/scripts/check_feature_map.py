#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
from __future__ import annotations

import re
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
TYPE_LITERAL = re.compile(r"\btype: z\.literal\('([^']+)'\)")
QUOTED = re.compile(r"'([^']+)'")
CATALOG_CHANNELS = re.compile(r"CATALOG_CHANNELS: ChannelType\[\] = \[([^\]]*)\]")
ROUTE_PREFIX = re.compile(r"\.register\(\s*r\"([^\"]+)\"")
SCENE_KEY = re.compile(r"(\w+):\s*\{\s*import:\s*\(\)\s*=>")


def between(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end)]


def catalog_channels() -> set[str]:
    found = CATALOG_CHANNELS.search(CHANNEL_SUMMARY.read_text())
    if found is None:
        raise SystemExit(f"CATALOG_CHANNELS is missing from {CHANNEL_SUMMARY.relative_to(REPO_ROOT)}")
    return set(QUOTED.findall(found.group(1)))


def surfaces_in_code() -> dict[str, set[str]]:
    schema = HOGFLOW_SCHEMA.read_text()
    return {
        "trigger_types": set(
            TYPE_LITERAL.findall(between(schema, "const HogFlowTriggerSchema =", "export const HogFlowActionSchema ="))
        ),
        "action_types": set(
            TYPE_LITERAL.findall(between(schema, "export const HogFlowActionSchema =", "const HogFlowEdgeSchema ="))
        ),
        "channels": catalog_channels(),
        "api_routes": {prefix for path in ROUTE_FILES for prefix in ROUTE_PREFIX.findall(path.read_text())},
        "scenes": set(SCENE_KEY.findall(MANIFEST.read_text())),
    }


def covers(path: Path) -> dict[str, list[str]]:
    parts = path.read_text().split("---\n", 2)
    if parts[0] != "" or len(parts) < 3:
        raise SystemExit(f"{path.name} has no front matter with a `covers` key")
    return yaml.safe_load(parts[1])["covers"]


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
    in_code = surfaces_in_code()
    found = gaps(in_code, surfaces_in_map())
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
