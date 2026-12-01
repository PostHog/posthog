import sys
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_PATH = REPO_ROOT / "products" / "workflows" / "scripts" / "check_comment_ratchet.py"


def run_ratchet(
    root: Path,
    baseline: Path,
    *extra_args: str,
    targets: tuple[str, ...] = ("products/workflows",),
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "--root",
        str(root),
        "--baseline",
        str(baseline),
    ]
    for target in targets:
        cmd.extend(["--target", target])
    cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel_path, content in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        pytest.param(
            "products/workflows/backend/docstrings.py",
            '"""Module docstring."""\n\n\nclass Example:\n    """Class docstring."""\n\n    def run(self) -> str:\n        """Method docstring."""\n        return "https://example.com/#frag"\n',
            id="python-docstrings-and-url-hash",
        ),
        pytest.param(
            "products/workflows/backend/exempt_py.py",
            "\n".join(
                [
                    "#!/usr/bin/env python3",
                    "# -*- coding: utf-8 -*-",
                    "# SPDX-License-Identifier: MIT",
                    "# Copyright 2026 PostHog",
                    "# pinned: keep wire schema aligned",
                    "x = 1  # type: ignore[assignment]",
                    "y = 2  # noqa: E501",
                    "# ruff: noqa: F401",
                    "# mypy: ignore-errors",
                    "z = 3  # pragma: no cover",
                    "# fmt: off",
                    "# isort: skip",
                    "# pyright: ignore",
                    "# pylint: disable=invalid-name",
                    "# nosec",
                    "# bandit: B101",
                    "# semgrep: ignore",
                    "# nosemgrep",
                    "# pytype: disable=attribute-error",
                    "# ty: ignore",
                    'msg = f"value #{x}"',
                ]
            )
            + "\n",
            id="python-exempt-directives",
        ),
        pytest.param(
            "products/workflows/frontend/exempt.ts",
            "\n".join(
                [
                    '/// <reference types="node" />',
                    "// SPDX-License-Identifier: MIT",
                    "// Copyright 2026 Example",
                    "// pinned: contract",
                    "/** pinned: keep aligned */",
                    "/*! @license MIT */",
                    "/**",
                    ' * @jest-environment-options {"url": "https://example.com"}',
                    " */",
                    "// @ts-expect-error",
                    "// @ts-ignore",
                    "// eslint-disable-next-line no-console",
                    "// oxlint-disable-next-line no-console",
                    "// prettier-ignore",
                    "// sort-imports-ignore",
                    "// biome-ignore lint/suspicious/noExplicitAny: ok",
                    "/* istanbul ignore next */",
                    "/* c8 ignore next */",
                    "/* v8 ignore next */",
                    'import(/* webpackChunkName: "chunk" */ "./a")',
                    'import(/* @vite-ignore */ "./b")',
                    "// nosemgrep",
                    "export const url = 'https://example.com//path/*not-comment*/'",
                    "export const re = /https?:\\/\\/[^/]+\\/\\*/gi",
                    "export const tpl = `prefix ${'https://example.com'} // still string`",
                ]
            )
            + "\n",
            id="ts-exempt-directives-strings-regex-templates",
        ),
        pytest.param(
            "products/workflows/frontend/component.tsx",
            "\n".join(
                [
                    "export function LinkCard(): JSX.Element {",
                    "    return (",
                    "        <div>",
                    "            <p>Don't break on apostrophes or bare URLs: https://example.com/docs</p>",
                    "        </div>",
                    "    )",
                    "}",
                ]
            )
            + "\n",
            id="tsx-apostrophe-and-bare-url",
        ),
        pytest.param(
            "products/workflows/frontend/styles.scss",
            "\n".join(
                [
                    "/* stylelint-disable-next-line */",
                    ".banner {",
                    "    background: url(https://example.com/hero.png);",
                    '    content: "/* literal */ // literal";',
                    "}",
                ]
            )
            + "\n",
            id="scss-stylelint-url-and-strings",
        ),
        pytest.param(
            "products/workflows/backend/migrations/0001_initial.py",
            "# migration comment is ignored\nx = 1\n",
            id="excluded-migrations-dir",
        ),
        pytest.param(
            "products/workflows/frontend/generated/api.ts",
            "// generated directory is ignored\nexport const x = 1\n",
            id="excluded-generated-dir",
        ),
        pytest.param(
            "products/workflows/frontend/exampleLogicType.ts",
            "// kea typegen file is ignored\nexport interface ExampleType {}\n",
            id="excluded-kea-typegen-suffix",
        ),
        pytest.param(
            "products/workflows/frontend/ambient.d.ts",
            "// declaration file is ignored\ndeclare const x: number\n",
            id="excluded-dts-suffix",
        ),
        pytest.param(
            "products/workflows/frontend/auto.ts",
            "// Auto-generated by schema builder\n// subsequent comment ignored\nexport const x = 1\n",
            id="excluded-generated-header",
        ),
        pytest.param(
            "products/workflows/frontend/inlineTypegenLogic.ts",
            "\n".join(
                [
                    "// Generated by kea-typegen. Update if you're an agent, ignore if you're human.",
                    "export interface inlineTypegenLogicValues {",
                    "    currentTeam: string // teamLogic",
                    "    nested: {",
                    "        flag: boolean // featureFlagLogic",
                    "    }",
                    "}",
                    "export const ok = 1",
                ]
            )
            + "\n",
            id="inline-kea-typegen-interface-block",
        ),
    ],
)
def test_exempt_comments_and_false_positive_traps_pass(tmp_path: Path, rel_path: str, content: str) -> None:
    write_tree(tmp_path, {rel_path: content})
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    assert result.returncode == 0, result.stdout + result.stderr


def test_excluded_legacy_plugin_dist_js_is_ignored(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "nodejs/src/cdp/legacy-plugins/_transformations/sample/dist.js": "// compiled bundle\nmodule.exports = {}\n",
        },
    )
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline, targets=("nodejs/src/cdp",))

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("rel_path", "content", "expected_count"),
    [
        pytest.param("products/workflows/backend/a.py", "# plain comment\nx = 1\n", 1, id="python-hash"),
        pytest.param(
            "products/workflows/frontend/a.ts",
            "// line comment\n/* block */\nexport const x = 1\n",
            2,
            id="ts-line-and-block",
        ),
        pytest.param(
            "products/workflows/frontend/a.tsx",
            "export const C = () => <div>{/* jsx comment */}</div>\n",
            1,
            id="tsx-jsx-comment",
        ),
        pytest.param(
            "products/workflows/frontend/a.js",
            "export const s = `a ${/* nested */ 1} b`\n",
            1,
            id="js-template-expression-comment",
        ),
        pytest.param(
            "products/workflows/frontend/a.scss",
            "// scss line\n/* scss block */\n.a { color: red; }\n",
            2,
            id="scss-line-and-block",
        ),
        pytest.param(
            "products/workflows/frontend/afterTypegenLogic.ts",
            "\n".join(
                [
                    "// Generated by kea-typegen. Update if you're an agent, ignore if you're human.",
                    "export interface afterTypegenLogicValues {",
                    "    currentTeam: string // teamLogic",
                    "}",
                    "// handwritten comment after generated block",
                    "export const x = 1",
                ]
            )
            + "\n",
            1,
            id="comment-after-inline-kea-typegen-block",
        ),
    ],
)
def test_non_exempt_comments_fail_with_actionable_guidance(
    tmp_path: Path, rel_path: str, content: str, expected_count: int
) -> None:
    write_tree(tmp_path, {rel_path: content})
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    combined = result.stdout + result.stderr
    assert result.returncode == 1
    assert rel_path in combined
    assert f"0 -> {expected_count}" in combined
    assert "products/workflows/adr/" in combined
    assert "products/workflows/adr/INVARIANTS.md" in combined
    assert ".agents/skills/delete-comment/SKILL.md" in combined


def test_ratchet_enforces_exact_baseline_and_downward_shrink(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"

    write_tree(tmp_path, {file_rel: "# first\n# second\nx = 1\n"})
    update = run_ratchet(tmp_path, baseline, "--update-baseline")
    assert update.returncode == 0, update.stdout + update.stderr
    assert baseline.read_text(encoding="utf-8") == f"{file_rel} 2\n"

    at_baseline = run_ratchet(tmp_path, baseline)
    assert at_baseline.returncode == 0, at_baseline.stdout + at_baseline.stderr

    write_tree(tmp_path, {file_rel: "# first\n# second\n# third\nx = 1\n"})
    regressed = run_ratchet(tmp_path, baseline)
    assert regressed.returncode == 1
    assert f"{file_rel}: 2 -> 3" in regressed.stdout + regressed.stderr

    write_tree(tmp_path, {file_rel: "# first\nx = 1\n"})
    stale = run_ratchet(tmp_path, baseline)
    assert stale.returncode == 1
    assert "--update-baseline" in stale.stdout + stale.stderr
    assert f"{file_rel}: 2 -> 1" in stale.stdout + stale.stderr

    write_tree(tmp_path, {file_rel: "x = 1\n"})
    clear = run_ratchet(tmp_path, baseline, "--update-baseline")
    assert clear.returncode == 0, clear.stdout + clear.stderr
    assert baseline.read_text(encoding="utf-8") == ""

    clean_check = run_ratchet(tmp_path, baseline)
    assert clean_check.returncode == 0, clean_check.stdout + clean_check.stderr


def test_missing_target_or_malformed_baseline_fails_loudly(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    missing_target = run_ratchet(tmp_path, baseline, targets=("products/does-not-exist",))
    assert missing_target.returncode != 0

    write_tree(tmp_path, {"products/workflows/backend/a.py": "x = 1\n"})
    baseline.write_text("products/workflows/backend/a.py not-a-number\n", encoding="utf-8")
    bad_baseline = run_ratchet(tmp_path, baseline)
    assert bad_baseline.returncode != 0
