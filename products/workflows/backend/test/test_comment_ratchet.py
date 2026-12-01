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
    targets: tuple[str, ...] | None = ("products/workflows",),
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "--root",
        str(root),
        "--baseline",
        str(baseline),
    ]
    if targets is not None:
        for target in targets:
            cmd.extend(["--target", target])
    cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel_path, content in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True)


def commit_all(root: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True)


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
            "products/workflows/frontend/control_regex.ts",
            "\n".join(
                [
                    "export function matches(enabled: boolean, value: string): boolean {",
                    "    if (enabled) /[//]/.test(value)",
                    "    while (enabled) return /https:\\/\\/example\\.com/.test(value)",
                    "    return false",
                    "}",
                ]
            )
            + "\n",
            id="ts-regex-after-control-statement-paren",
        ),
        pytest.param(
            "products/workflows/frontend/component.tsx",
            "\n".join(
                [
                    "export function LinkCard(): JSX.Element {",
                    "    return (",
                    "        <div>",
                    "            <p>Don't break on apostrophes or bare URLs: https://example.com/docs</p>",
                    "            <span>//cdn.example.com</span>",
                    "            <p>Type // for shortcuts</p>",
                    "            <b>(optional):</b>",
                    "        </div>",
                    "    )",
                    "}",
                ]
            )
            + "\n",
            id="tsx-apostrophe-urls-and-slashes-in-jsx-text",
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
            "products/workflows/frontend/plain.css",
            "\n".join(
                [
                    ":root {",
                    "    --asset-origin: https://example.com;",
                    "}",
                ]
            )
            + "\n",
            id="css-double-slash-is-not-a-comment",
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
            id="excluded-generated-header-ts",
        ),
        pytest.param(
            "products/workflows/backend/auto.py",
            "# Generated by Django 5.1\n# subsequent comment ignored\nx = 1\n",
            id="excluded-generated-header-py",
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
            "products/workflows/backend/tstring.py",
            'value = 1\nmsg = t"hi {value  # comment inside t-string interpolation\n}"\n',
            1,
            id="python-314-tstring-interpolation-comment",
        ),
        pytest.param(
            "products/workflows/backend/docstring_not_generated.py",
            '"""Events generated by SES."""\n# real comment\nx = 1\n',
            1,
            id="python-docstring-generated-phrase-not-skipped",
        ),
        pytest.param(
            "products/workflows/backend/prose_type_comment.py",
            "# Type: string\nx = 'ok'\n",
            1,
            id="python-uppercase-type-prose-not-exempt",
        ),
        pytest.param(
            "products/workflows/frontend/a.ts",
            "// line comment\n/* block */\nexport const x = 1\n",
            2,
            id="ts-line-and-block",
        ),
        pytest.param(
            "products/workflows/frontend/string_not_generated.ts",
            'export const label = "Generated by PostHog"\n// real comment\n',
            1,
            id="ts-string-generated-phrase-not-skipped",
        ),
        pytest.param(
            "products/workflows/frontend/stray_typegen_marker.ts",
            "\n".join(
                [
                    "// Generated by kea-typegen. Update if you're an agent, ignore if you're human.",
                    "import { /* handwritten note */ foo } from './bar'",
                    "export const x = foo",
                ]
            )
            + "\n",
            1,
            id="ts-stray-kea-typegen-marker-before-import",
        ),
        pytest.param(
            "products/workflows/frontend/prop_division.ts",
            "export const ratio = (obj: { default: number }, total: number) => obj.default / total // actual note\n",
            1,
            id="ts-keyword-property-division-before-line-comment",
        ),
        pytest.param(
            "products/workflows/frontend/optional_prop_division.ts",
            "export const ratio = (obj: { default: number } | null, total: number) => (obj?.default ?? 0) / total // note\n",
            1,
            id="ts-optional-chain-keyword-property-division",
        ),
        pytest.param(
            "products/workflows/frontend/block_later_line_not_exempt.ts",
            "/**\n * Normal description.\n * Copyright notice field\n */\nexport const x = 1\n",
            1,
            id="ts-multiline-block-directive-on-later-line-not-exempt",
        ),
        pytest.param(
            "products/workflows/frontend/eslint_prose.ts",
            "// eslint is noisy here\nexport const x = 1\n",
            1,
            id="ts-eslint-prose-not-exempt",
        ),
        pytest.param(
            "products/workflows/frontend/a.tsx",
            "export const C = () => <div>{/* jsx comment */}</div>\n",
            1,
            id="tsx-jsx-comment",
        ),
        pytest.param(
            "products/workflows/frontend/after_closing_tag.tsx",
            "export const C = () => <div><span>Label</span>{/* note */}</div>\n",
            1,
            id="tsx-comment-immediately-after-closing-tag",
        ),
        pytest.param(
            "products/workflows/frontend/line_comment_after_closing_tag.tsx",
            "export const C = () => <span>Label</span> // trailing note\n",
            1,
            id="tsx-line-comment-after-closing-tag",
        ),
        pytest.param(
            "products/workflows/frontend/possessive_before_comment.tsx",
            "export const C = () => <div>Teams' reports {/* actual note */}</div>\n",
            1,
            id="tsx-possessive-apostrophe-before-jsx-comment",
        ),
        pytest.param(
            "products/workflows/frontend/generic_call_sig.tsx",
            "export type Fn = <T>(x: T) => void // note\n",
            1,
            id="tsx-generic-call-signature-with-trailing-comment",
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
            "products/workflows/frontend/a.css",
            "/* css block */\n.a { --asset-origin: https://example.com; }\n",
            1,
            id="css-block-comment-only",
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


def test_update_baseline_seeds_missing_baseline_file(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {file_rel: "# first\n# second\nx = 1\n"})

    result = run_ratchet(tmp_path, baseline, "--update-baseline")

    assert result.returncode == 0, result.stdout + result.stderr
    assert baseline.read_text(encoding="utf-8") == f"{file_rel} 2\n"


def test_check_passes_when_counts_match_baseline(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {file_rel: "# first\n# second\nx = 1\n"})
    baseline.write_text(f"{file_rel} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    assert result.returncode == 0, result.stdout + result.stderr


def test_check_fails_when_file_exceeds_baseline(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {file_rel: "# first\n# second\n# third\nx = 1\n"})
    baseline.write_text(f"{file_rel} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    assert result.returncode == 1
    assert f"{file_rel}: 2 -> 3" in result.stdout + result.stderr


def test_check_fails_when_baseline_entry_is_stale(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {file_rel: "# first\nx = 1\n"})
    baseline.write_text(f"{file_rel} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    combined = result.stdout + result.stderr
    assert result.returncode == 1
    assert "--update-baseline" in combined
    assert f"{file_rel}: 2 -> 1" in combined


def test_update_baseline_shrinks_and_clears_zero_entries(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/service.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {file_rel: "x = 1\n"})
    baseline.write_text(f"{file_rel} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline, "--update-baseline")

    assert result.returncode == 0, result.stdout + result.stderr
    assert baseline.read_text(encoding="utf-8") == ""


def test_update_baseline_rejects_per_file_increase_against_existing_baseline(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    file_b = "products/workflows/backend/b.py"
    baseline = tmp_path / "baseline.txt"
    baseline_text = f"{file_a} 2\n{file_b} 1\n"
    baseline.write_text(baseline_text, encoding="utf-8")
    write_tree(tmp_path, {file_a: "# only one now\nx = 1\n", file_b: "# one\n# two\nx = 1\n"})

    result = run_ratchet(tmp_path, baseline, "--update-baseline")

    assert result.returncode == 1
    assert f"{file_b}: 1 -> 2" in result.stderr
    assert baseline.read_text(encoding="utf-8") == baseline_text


def test_against_ref_rejects_baseline_increase_over_base_commit(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    file_b = "products/workflows/backend/b.py"
    baseline = tmp_path / "products/workflows/comment-ratchet-baseline.txt"
    init_git_repo(tmp_path)
    write_tree(
        tmp_path,
        {
            file_a: "# one\n# two\nx = 1\n",
            file_b: "# one\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 2\n{file_b} 1\n",
        },
    )
    commit_all(tmp_path, "base")

    write_tree(
        tmp_path,
        {
            file_a: "# one\nx = 1\n",
            file_b: "# one\n# two\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 1\n{file_b} 2\n",
        },
    )
    commit_all(tmp_path, "raise file_b baseline")

    result = run_ratchet(tmp_path, baseline, "--against-ref", "HEAD^1")

    assert result.returncode == 1
    assert f"{file_b}: 1 -> 2" in result.stderr
    assert "vs HEAD^1" in result.stderr


def test_against_ref_rejects_new_entry_added_to_existing_baseline(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    file_b = "products/workflows/backend/b.py"
    baseline = tmp_path / "products/workflows/comment-ratchet-baseline.txt"
    init_git_repo(tmp_path)
    write_tree(
        tmp_path,
        {
            file_a: "# one\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 1\n",
        },
    )
    commit_all(tmp_path, "base")

    write_tree(
        tmp_path,
        {
            file_a: "# one\nx = 1\n",
            file_b: "# new comment\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 1\n{file_b} 1\n",
        },
    )
    commit_all(tmp_path, "add new baseline entry")

    result = run_ratchet(tmp_path, baseline, "--against-ref", "HEAD^1")

    assert result.returncode == 1
    assert f"{file_b}: 0 -> 1" in result.stderr


def test_against_ref_allows_initial_baseline_when_missing_at_base(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    baseline = tmp_path / "products/workflows/comment-ratchet-baseline.txt"
    init_git_repo(tmp_path)
    write_tree(tmp_path, {file_a: "# one\n# two\nx = 1\n"})
    commit_all(tmp_path, "before baseline exists")

    baseline.write_text(f"{file_a} 2\n", encoding="utf-8")
    commit_all(tmp_path, "seed baseline")

    result = run_ratchet(tmp_path, baseline, "--against-ref", "HEAD^1")

    assert result.returncode == 0, result.stdout + result.stderr


def test_against_ref_allows_downward_baseline_shrink(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    baseline = tmp_path / "products/workflows/comment-ratchet-baseline.txt"
    init_git_repo(tmp_path)
    write_tree(
        tmp_path,
        {
            file_a: "# one\n# two\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 2\n",
        },
    )
    commit_all(tmp_path, "base")

    write_tree(
        tmp_path,
        {
            file_a: "# one\nx = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": f"{file_a} 1\n",
        },
    )
    commit_all(tmp_path, "shrink baseline")

    result = run_ratchet(tmp_path, baseline, "--against-ref", "HEAD^1")

    assert result.returncode == 0, result.stdout + result.stderr


def test_against_ref_fails_when_git_ref_is_unavailable(tmp_path: Path) -> None:
    file_a = "products/workflows/backend/a.py"
    baseline = tmp_path / "products/workflows/comment-ratchet-baseline.txt"
    init_git_repo(tmp_path)
    write_tree(
        tmp_path,
        {
            file_a: "x = 1\n",
            "products/workflows/comment-ratchet-baseline.txt": "",
        },
    )
    commit_all(tmp_path, "single commit")

    result = run_ratchet(tmp_path, baseline, "--against-ref", "HEAD^1")

    assert result.returncode == 2
    assert "HEAD^1" in result.stderr


def test_custom_target_scopes_check_to_selected_directory(tmp_path: Path) -> None:
    wf_file = "products/workflows/backend/a.py"
    msg_file = "products/messaging/backend/b.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {wf_file: "# one\nx = 1\n", msg_file: "# untouched\nx = 1\n"})
    baseline.write_text(f"{msg_file} 1\n{wf_file} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline, targets=("products/workflows",))

    assert result.returncode == 1
    assert wf_file in result.stderr
    assert msg_file not in result.stderr


def test_custom_target_update_preserves_entries_outside_target(tmp_path: Path) -> None:
    wf_file = "products/workflows/backend/a.py"
    msg_file = "products/messaging/backend/b.py"
    baseline = tmp_path / "baseline.txt"
    write_tree(tmp_path, {wf_file: "# one\nx = 1\n", msg_file: "# untouched\nx = 1\n"})
    baseline.write_text(f"{msg_file} 1\n{wf_file} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline, "--update-baseline", targets=("products/workflows",))

    assert result.returncode == 0, result.stdout + result.stderr
    assert baseline.read_text(encoding="utf-8") == f"{msg_file} 1\n{wf_file} 1\n"


def test_missing_target_directory_fails_with_path(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline, targets=("products/does-not-exist",))

    assert result.returncode == 2
    assert "products/does-not-exist" in result.stderr


def test_malformed_baseline_line_fails_with_line_number(tmp_path: Path) -> None:
    write_tree(tmp_path, {"products/workflows/backend/a.py": "x = 1\n"})
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("products/workflows/backend/a.py not-a-number\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    assert result.returncode == 2
    assert "line 1" in result.stderr
    assert str(baseline) in result.stderr


def test_duplicate_baseline_entry_fails_with_line_number(tmp_path: Path) -> None:
    file_rel = "products/workflows/backend/a.py"
    write_tree(tmp_path, {file_rel: "# one\n# two\nx = 1\n"})
    baseline = tmp_path / "baseline.txt"
    baseline.write_text(f"{file_rel} 1\n{file_rel} 2\n", encoding="utf-8")

    result = run_ratchet(tmp_path, baseline)

    assert result.returncode == 2
    assert "Duplicate baseline entry" in result.stderr
    assert "line 2" in result.stderr
