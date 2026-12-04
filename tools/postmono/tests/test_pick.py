import os
import re
import json
import shutil
import hashlib
import tomllib
import subprocess
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.config import ConfigError, ConfigReader
from postmono.inputs import ChangeReader, ChangeSet

TESTS = Path(__file__).parent
MODEL_REPO = TESTS / "model_monorepo"
CASES_FILE = TESTS / "cases.json"
EXPECTED_FILE = TESTS / "expected.json"
CASES: dict[str, dict[str, Any]] = json.loads(CASES_FILE.read_text())
# The repo's JSON formatter owns expected.json's layout, so the update mode runs it and a rerun writes the same bytes.
OXFMT = TESTS.parents[2] / "node_modules" / ".bin" / "oxfmt"
CORE = TESTS.parent / "postmono"

# A case names only the evidence it changes. Every other file takes this default, and null removes it.
DEFAULT_EVIDENCE: dict[str, Any] = {
    "graph.json": {
        "format": 1,
        "complete": True,
        "covers": ["**/*.py"],
        "units": {
            "alpha": {"isolated": False, "watched": []},
            "beta": {"isolated": False, "watched": []},
            "gamma": {"isolated": True, "watched": ["apps/gamma/api.py"]},
            "delta": {"isolated": True, "watched": ["libs/delta/api.py"]},
        },
        "imports": {"alpha": ["delta"], "beta": ["alpha", "gamma"]},
    },
    "chooser.json": {
        "format": 1,
        "status": "ok",
        "full_run": [],
        "sees_cascades": True,
        "subset": {"fast": ["shared/test_core.py"]},
        "units": [],
    },
    "links.json": {"format": 1, "links": []},
}


class CaseRun:
    def __init__(self, case: dict[str, Any], workdir: Path, config: Path = MODEL_REPO / "postmono.toml") -> None:
        self.case = case
        self.workdir = workdir
        self.config = config
        workdir.mkdir(parents=True, exist_ok=True)
        evidence = {**DEFAULT_EVIDENCE, **self.case.get("evidence", {})}
        for name, content in evidence.items():
            if content is not None:
                (workdir / name).write_text(json.dumps(content))
        (workdir / "diff.txt").write_text("".join(line + "\n" for line in self.case["diff"]))

    def facts(self) -> dict[str, Any]:
        if "facts" in self.case:
            return self.case["facts"]
        return {"stage": self.case["stage"], "full_pass": False, "skips": {}, "stage_source": "test"}

    def pick(self, stage: str | None = None, full_pass: bool | None = None) -> tuple[dict[str, Any], bytes]:
        facts = self.facts()
        if stage is not None:
            facts = {**facts, "stage": stage}
        if full_pass is not None:
            facts = {**facts, "full_pass": full_pass}
        facts_file = self.workdir / f"facts-{facts['stage']}-{facts['full_pass']}.json"
        facts_file.write_text(json.dumps(facts))
        out = self.workdir / f"plan-{facts['stage']}-{facts['full_pass']}.json"
        argv = ["pick", "--root", str(MODEL_REPO), "--config", str(self.config), "--evidence-dir", str(self.workdir)]
        argv += ["--diff-file", str(self.workdir / "diff.txt"), "--facts", str(facts_file), "--out", str(out)]
        assert Cli().run(argv) == 0
        raw = out.read_bytes()
        return json.loads(raw), raw


def stages() -> list[dict[str, Any]]:
    return tomllib.loads((MODEL_REPO / "postmono.toml").read_text())["stages"]


def update_expected(name: str, plan: dict[str, Any]) -> None:
    expected = json.loads(EXPECTED_FILE.read_text())
    expected[name] = plan
    EXPECTED_FILE.write_text(json.dumps(dict(sorted(expected.items())), indent=4) + "\n")
    subprocess.run([str(OXFMT), str(EXPECTED_FILE)], check=True, capture_output=True)


@pytest.mark.parametrize("name", sorted(CASES))
def test_case_matches_reviewed_plan(name: str, tmp_path: Path) -> None:
    plan, _ = CaseRun(CASES[name], tmp_path).pick()
    if os.environ.get("POSTMONO_UPDATE_EXPECTED") == "1":
        update_expected(name, plan)
    assert plan == json.loads(EXPECTED_FILE.read_text())[name]


@pytest.mark.parametrize("name", sorted(CASES))
def test_invariants_hold_on_every_stage(name: str, tmp_path: Path) -> None:
    run = CaseRun(CASES[name], tmp_path)
    by_stage = {stage["name"]: stage for stage in stages()}
    plans = {
        (name, full_pass): run.pick(stage=name, full_pass=full_pass) for name in by_stage for full_pass in (False, True)
    }
    selector = {**DEFAULT_EVIDENCE, **run.case.get("evidence", {})}["chooser.json"]
    selector_trusted = selector is not None and selector["status"] == "ok"
    for (name, full_pass), (plan, raw) in plans.items():
        assert run.pick(stage=name, full_pass=full_pass)[1] == raw, "two runs gave different bytes"
        stage = by_stage[name]
        targets = plan["targets"]
        if stage.get("everything"):
            for target in targets.values():
                assert target["verdict"] == "run"
                assert all(variant == {"run": "full"} for variant in target.get("variants", {}).values())
        if not stage.get("defer") and not stage.get("after_full_pass"):
            for target in targets.values():
                assert target["verdict"] != "deferred"
                assert target.get("full", True) is True
        if not selector_trusted:
            for target in targets.values():
                assert all(variant["run"] != "subset" for variant in target.get("variants", {}).values())
        for target_id, target in targets.items():
            for later, part in deferred_parts(target):
                for later_full_pass in (False, True):
                    later_target = plans[(later, later_full_pass)][0]["targets"][target_id]
                    assert later_target["verdict"] in ("run", "skipped"), f"{name} defers {target_id} to {later}"
                    if part is not None and later_target["verdict"] == "run":
                        assert later_target["variants"][part] == {"run": "full"}


def test_shared_selector_answers_each_suite_only_for_its_own_variants(tmp_path: Path) -> None:
    text = (MODEL_REPO / "postmono.toml").read_text()
    text = text.replace('groups = ["units", "core"]', 'groups = ["units", "core", "edge"]')
    text = text.replace('groups = ["core"]', 'groups = ["core", "edge"]')
    config = tmp_path / "postmono.toml"
    config.write_text(text + '\n[suites.edge]\nvariants = ["wide"]\nsubset_from = "chooser"\n')
    case = {"stage": "review", "diff": ["M\tshared/core.py"]}
    plan, _ = CaseRun(case, tmp_path / "run", config).pick()
    assert plan["targets"]["edge"]["variants"] == {"wide": {"run": "full"}}


@pytest.mark.parametrize(
    "link,target",
    [
        ("apps/gamma/vendor", ""),
        ("apps/gamma/vendor", "/libs/delta"),
        ("apps/gamma/vendor", "libs/delta/"),
        ("apps/gamma/vendor", "libs/./delta"),
        ("apps/gamma/vendor", "libs/../libs/delta"),
        ("apps/gamma/vendor", "libs//delta"),
        ("./apps/gamma/vendor", "libs/delta"),
    ],
    ids=["empty", "absolute", "trailing-slash", "dot", "dot-dot", "double-slash", "dot-in-link"],
)
def test_unnormalized_link_path_widens_every_target(link: str, target: str, tmp_path: Path) -> None:
    links = {"format": 1, "links": [{"link": link, "target": target}]}
    case = {"stage": "review", "diff": ["M\tlibs/delta/impl.py"], "evidence": {"links.json": links}}
    plan, _ = CaseRun(case, tmp_path / "run").pick()
    assert plan["evidence"]["links"]["present"] is False
    assert all(entry["verdict"] == "run" for entry in plan["targets"].values())


def deferred_parts(target: dict[str, Any]) -> list[tuple[str, str | None]]:
    parts: list[tuple[str, str | None]] = [(later, None) for later in target.get("later", [])]
    for variant, decision in target.get("variants", {}).items():
        for later in decision.get("later", []) + decision.get("rest_later", []):
            parts.append((later, variant))
    return parts


@pytest.mark.parametrize(
    "old,new,message",
    [
        ('kinds = ["transitive_dependent"]\nlater', 'kinds = ["sideways"]\nlater', "unknown kinds"),
        (
            'groups = ["units"]\nkinds = ["transitive_dependent"]',
            'groups = ["fleet"]\nkinds = ["transitive_dependent"]',
            "unknown groups",
        ),
        (
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"',
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "weekly"',
            "unknown stage",
        ),
        (
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"',
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "local"',
            "its own stage",
        ),
        (
            '"model_cascade", "selector_full"]\nlater = "gate"',
            '"model_cascade", "selector_full"]\nlater = "review"',
            "defers it again",
        ),
        (
            'name = "nightly"\neverything = true',
            'name = "nightly"\neverything = true\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["*"]\nlater = "gate"',
            "cannot defer",
        ),
        ('subset_from = "chooser"\nempty_ok', 'subset_from = "picker"\nempty_ok', "no selector evidence"),
        ('subset_needs = ["fast"]', 'subset_needs = ["fast", "medium"]', "names medium, which is no variant"),
        ('subset_needs = ["fast"]', "subset_needs = []", "subset_needs names no variant"),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.after_full_pass]]\ngroups = ["core"]\nkinds = ["selector_full"]\nlater = "review"\n',
            r"gate\.after_full_pass\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["transitive_dependent"]\nlater = "nightly"\nunless_shared = true\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["test_cascade"]\nlater = "nightly"\nunless_triggered = ["schema"]\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["core"]\nkinds = ["unit_cascade"]\nlater = "nightly"\nunless_models = true\nunless_outside_units = true\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'unless_triggered = ["schema"]\nwhy = "the chooser',
            'unless_triggered = ["imports"]\nwhy = "the chooser',
            "unless_triggered names imports, no reach evidence",
        ),
        ('"build.lock", "postmono.toml"]', '"build.lock", "postmono.toml", "release.sh"]', "never admits"),
        ('path = "apps/alpha/catalog/**"', 'path = "vendor/catalog/**"', "never admits"),
        ('triggers = ["shared/schema.json",', 'triggers = ["schemas/*.json",', "never admits"),
        ('file = "graph.json"', 'file = "../graph.json"', "not a plain file name"),
        ('file = "graph.json"', 'file = "/tmp/graph.json"', "not a plain file name"),
        (
            'links = { kind = "links", file = "links.json" }',
            'links = { kind = "links", file = "links.json" }\nmore_links = { kind = "links", file = "more-links.json" }',
            "only one links evidence source",
        ),
        ('glob = ["apps/*", "libs/*"]', "glob = 123", "glob must be a list"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", 7]', "glob must be a list"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["../*"]', "no relative path inside the repo"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["/srv/*"]', "no relative path inside the repo"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", "!apps/alpha"]', "cannot exclude"),
        ('"libs/**", "shared/**"', '"libs/**", "!shared/../**"', "no relative path inside the repo"),
        ('paths = ["shared/**", "templates/**"]', 'paths = ["shared/**", ""]', "list of non-empty strings"),
        ('empty_ok = ["shared/scripts/**"]', 'empty_ok = ["/shared/scripts/**"]', "no relative path inside the repo"),
        ('path = "apps/alpha/catalog/**"', 'path = "apps/alpha/../alpha/catalog/**"', "no relative path"),
        ('triggers = ["shared/schema.json",', 'triggers = ["shared//schema.json",', "no relative path"),
        ('imports = { kind = "graph", file = "graph.json" }', 'imports = "graph.json"', "evidence 'imports' must be a"),
        ("[[inputs]]\npath", "[inputs.catalog]\npath", r"\[\[inputs\]\] must be an array of tables"),
        ("[suites.core]\n", "suites = 1\n[suites_core]\n", "unknown keys suites_core"),
        ('unless_shared = true\nwhy = "reviews', 'unles_shared = true\nwhy = "reviews', "unknown keys unles_shared"),
        ('name = "nightly"\neverything = true', 'name = "nightly"\neverything = "false"', "true or false"),
        ('why = "the chooser\'s subset runs"', "why = 1", "why must be a string"),
        ('name = "nightly"\neverything = true', 'name = "nightly"\ndefer = ["units"]', "defer must be an array"),
        ('subset_from = "chooser"\n\n[suites', "subset_from = 1\n\n[suites", "subset_from must be"),
    ],
    ids=[
        "unknown-kind",
        "unknown-group",
        "unknown-later",
        "later-is-own-stage",
        "later-defers-again",
        "everything-defers",
        "unknown-selector",
        "subset-needs-undeclared-variant",
        "subset-needs-empty",
        "later-defers-again-after-full-pass",
        "later-defers-again-unless-shared",
        "later-defers-again-unless-triggered",
        "later-defers-again-unless-models-or-outside-units",
        "unless-triggered-names-no-reach-source",
        "run-all-file-never-admitted",
        "inputs-glob-never-admitted",
        "trigger-glob-never-admitted",
        "evidence-file-leaves-its-directory",
        "evidence-file-is-absolute",
        "second-links-source",
        "unit-glob-not-a-list",
        "unit-glob-not-strings",
        "unit-glob-leaves-root",
        "unit-glob-absolute",
        "unit-glob-excludes",
        "admit-glob-leaves-root",
        "shared-glob-empty",
        "suite-glob-absolute",
        "inputs-glob-leaves-root",
        "trigger-glob-double-slash",
        "evidence-entry-not-a-table",
        "inputs-not-an-array",
        "unknown-top-level-key",
        "unknown-row-key",
        "everything-not-a-bool",
        "why-not-a-string",
        "defer-not-an-array",
        "units-subset-from-not-a-string",
    ],
)
def test_config_check_refuses_unsound_policy(old: str, new: str, message: str, tmp_path: Path) -> None:
    text = (MODEL_REPO / "postmono.toml").read_text()
    assert old in text
    config = tmp_path / "postmono.toml"
    config.write_text(text.replace(old, new, 1))
    with pytest.raises(ConfigError, match=message):
        ConfigReader(config).read()


@pytest.mark.parametrize(
    "facts,diff",
    [
        (None, "M\tapps/alpha/api.py\n"),
        ({"stage": "weekly"}, "M\tapps/alpha/api.py\n"),
        ({"stage": "review", "skips": {"omega": "operator"}}, "M\tapps/alpha/api.py\n"),
        ({"stage": "review"}, "apps/alpha/api.py\n"),
        ({"stage": "review"}, 'M\t"apps/alpha/api.py\n'),
        ({"stage": "review"}, 'M\t"apps/alpha/\\q.py"\n'),
        ({"stage": "review"}, 'M\t"apps/alpha/\\377.py"\n'),
        ({"stage": "review"}, "R100\tlibs/delta/api.py\tlibs/delta/new.py\n"),
        ({"stage": "review"}, "C\tlibs/delta/api.py\n"),
        ({"stage": "review"}, "\tlibs/delta/api.py\n"),
        ({"stage": "review"}, "M\tlibs/delta/a\x01pi.py\n"),
        ({"stage": "review"}, "M\t/libs/delta/api.py\n"),
        ({"stage": "review"}, "M\tlibs/delta/../delta/api.py\n"),
        ({"stage": "review"}, 'M\t"libs/delta/./api.py"\n'),
        ("[" * 100_000, "M\tapps/alpha/api.py\n"),
    ],
    ids=[
        "facts-missing",
        "unknown-stage",
        "unknown-skip",
        "diff-without-status",
        "quoted-path-unclosed",
        "quoted-path-unknown-escape",
        "quoted-path-not-utf8",
        "rename-line-with-two-paths",
        "copy-status",
        "empty-status",
        "raw-control-character",
        "absolute-path",
        "dot-dot-segment",
        "quoted-dot-segment",
        "facts-nested-too-deep",
    ],
)
def test_bad_input_writes_no_plan(facts: dict[str, Any] | str | None, diff: str, tmp_path: Path) -> None:
    facts_file = tmp_path / "facts.json"
    if isinstance(facts, str):
        facts_file.write_text(facts)
    elif facts is not None:
        facts_file.write_text(json.dumps(facts))
    (tmp_path / "diff.txt").write_text(diff)
    out = tmp_path / "plan.json"
    argv = [
        "pick",
        "--root",
        str(MODEL_REPO),
        "--evidence-dir",
        str(tmp_path),
        "--diff-file",
        str(tmp_path / "diff.txt"),
    ]
    assert Cli().run([*argv, "--facts", str(facts_file), "--out", str(out)]) == EXIT_NO_PLAN
    assert not out.exists()


def write_evidence(directory: Path, stamps: dict[str, str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in DEFAULT_EVIDENCE.items():
        (directory / name).write_text(json.dumps({**content, **stamps}))


def git(repo: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run([*command, *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@pytest.mark.parametrize(
    "layout,reason",
    [
        ("no-dir", "no --evidence-dir given"),
        ("dir-inside-root", "is inside --root"),
        ("file-links-into-root", "graph.json resolves to"),
    ],
)
def test_evidence_without_a_directory_or_from_inside_root_reads_as_missing(
    layout: str, reason: str, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    evidence = root / "evidence" if layout == "dir-inside-root" else tmp_path / "evidence"
    write_evidence(evidence, {})
    if layout == "file-links-into-root":
        (evidence / "graph.json").rename(root / "graph.json")
        (evidence / "graph.json").symlink_to(root / "graph.json")
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--diff-file", str(tmp_path / "diff.txt"), "--stage", "review"]
    argv += ["--out", str(out)]
    if layout != "no-dir":
        argv += ["--evidence-dir", str(evidence)]
    assert Cli().run(argv) == 0
    graph = json.loads(out.read_text())["evidence"]["imports"]
    assert graph["present"] is False
    assert reason in graph["reason"]
    assert "sha256" not in graph


@pytest.mark.parametrize(
    "stamps,require,source,reason",
    [
        ({"base": "BASE", "head": "HEAD"}, True, "imports", ""),
        ({}, False, "imports", ""),
        (
            {"head": "0" * 40},
            False,
            "imports",
            "graph.json describes head 0000000000000000000000000000000000000000, not HEAD",
        ),
        (
            {"base": "0" * 40, "head": "HEAD"},
            False,
            "imports",
            "graph.json describes base 0000000000000000000000000000000000000000",
        ),
        ({"base": "BASE"}, True, "imports", "graph.json has no head stamp"),
        ({"head": "HEAD"}, True, "imports", ""),
        ({"head": "HEAD"}, True, "chooser", "chooser.json has no base stamp"),
    ],
    ids=[
        "stamps-match",
        "no-stamp",
        "head-differs",
        "base-differs",
        "no-head-stamp-required",
        "graph-needs-no-base-stamp",
        "selector-needs-a-base-stamp",
    ],
)
def test_a_stamp_for_another_revision_reads_as_missing(
    stamps: dict[str, str], require: bool, source: str, reason: str, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "base")
    base = git(root, "rev-parse", "HEAD")
    (root / "apps/alpha/api.py").write_text("changed\n")
    git(root, "commit", "--quiet", "-am", "head")
    head = git(root, "rev-parse", "HEAD")
    revisions = {"BASE": base, "HEAD": head}
    write_evidence(tmp_path / "evidence", {key: revisions.get(value, value) for key, value in stamps.items()})
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--evidence-dir", str(tmp_path / "evidence"), "--base", "HEAD~1"]
    argv += ["--head", "HEAD", "--stage", "review", "--out", str(out)]
    assert Cli().run([*argv, "--require-stamps"] if require else argv) == 0
    evidence = json.loads(out.read_text())["evidence"][source]
    if source == "imports":
        assert evidence["present"] is (reason == "")
    else:
        assert evidence["status"] == ("ok" if reason == "" else "not_run")
    assert evidence["reason"].startswith(reason.replace("HEAD", head))
    file = "graph.json" if source == "imports" else "chooser.json"
    assert evidence["sha256"] == hashlib.sha256((tmp_path / "evidence" / file).read_bytes()).hexdigest()


def test_evidence_nested_too_deep_reads_as_unreadable(tmp_path: Path) -> None:
    write_evidence(tmp_path, {})
    (tmp_path / "graph.json").write_text("[" * 100_000)
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = [
        "pick",
        "--root",
        str(MODEL_REPO),
        "--evidence-dir",
        str(tmp_path),
        "--diff-file",
        str(tmp_path / "diff.txt"),
    ]
    assert Cli().run([*argv, "--stage", "review", "--out", str(out)]) == 0
    assert "graph.json is unreadable" in json.loads(out.read_text())["evidence"]["imports"]["reason"]


def test_git_diff_of_a_path_that_is_not_utf8_writes_no_plan(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "base")
    plumbing = {"cwd": root, "capture_output": True, "check": True}
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"", **plumbing).stdout.strip()
    entries = subprocess.run(["git", "ls-tree", "-z", "HEAD"], **plumbing).stdout
    entries += b"100644 blob " + blob + b"\t\xff.py\0"
    tree = subprocess.run(["git", "mktree", "-z"], input=entries, **plumbing).stdout.decode().strip()
    head = git(root, "commit-tree", "-p", "HEAD", "-m", "head", tree)
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--base", "HEAD", "--head", head, "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def test_require_stamps_with_a_diff_file_writes_no_plan(tmp_path: Path) -> None:
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = [
        "pick",
        "--root",
        str(MODEL_REPO),
        "--evidence-dir",
        str(tmp_path),
        "--diff-file",
        str(tmp_path / "diff.txt"),
    ]
    argv += ["--stage", "review", "--require-stamps", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def test_git_mode_and_a_diff_file_read_a_carriage_return_in_a_path_alike(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "--quiet")
    git(root, "commit", "--quiet", "--allow-empty", "-m", "base")
    (root / "a\rb.py").write_text("changed\n")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "head")
    diff = tmp_path / "diff.txt"
    diff.write_text(git(root, "diff", "--name-status", "--no-renames", "HEAD~1", "HEAD") + "\n")

    from_git = ChangeReader().from_git(root, "HEAD~1", "HEAD")

    assert from_git == ChangeReader().from_file(diff)
    assert from_git.files == ("a\rb.py",)


def test_diff_file_reads_git_quoted_paths(tmp_path: Path) -> None:
    diff = tmp_path / "diff.txt"
    diff.write_text('M\t"apps/alpha/caf\\303\\251.py"\nD\t"apps/alpha/a\\"b\\\\c\\td.py"\nM\tapps/beta/plain.py\n')
    assert ChangeReader().from_file(diff) == ChangeSet(
        files=('apps/alpha/a"b\\c\td.py', "apps/alpha/café.py", "apps/beta/plain.py"),
        deleted=frozenset({'apps/alpha/a"b\\c\td.py'}),
    )


@pytest.mark.parametrize("command", ["check", "pick"])
def test_a_unit_with_the_id_of_a_suite_writes_no_plan(command: str, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    (root / "libs/core").mkdir()
    (root / "libs/core/api.py").write_text("core\n")
    (tmp_path / "diff.txt").write_text("M\tlibs/core/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["check", "--root", str(root)]
    if command == "pick":
        argv = ["pick", "--root", str(root), "--diff-file", str(tmp_path / "diff.txt"), "--stage", "review"]
        argv += ["--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def committed_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "base")
    (root / "apps/alpha/api.py").write_text("changed\n")
    git(root, "commit", "--quiet", "-am", "head")
    return root


@pytest.mark.parametrize("option", ["--base", "--head"])
def test_a_revision_that_reads_as_a_git_option_writes_no_plan_and_no_file(option: str, tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    planted = tmp_path / "planted"
    revisions = {"--base": "HEAD~1", "--head": "HEAD", option: f"--output={planted}"}
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), f"--base={revisions['--base']}", f"--head={revisions['--head']}"]
    assert Cli().run([*argv, "--stage", "review", "--out", str(out)]) == EXIT_NO_PLAN
    assert not planted.exists()
    assert not out.exists()


def test_require_stamps_with_another_commit_checked_out_writes_no_plan(tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "--quiet", "HEAD~1")
    write_evidence(tmp_path / "evidence", {"base": git(root, "rev-parse", "HEAD"), "head": head})
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--evidence-dir", str(tmp_path / "evidence"), "--base", "HEAD"]
    argv += ["--head", head, "--require-stamps", "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def test_check_with_root_refuses_an_inputs_unit_with_no_directory(tmp_path: Path) -> None:
    text = (MODEL_REPO / "postmono.toml").read_text()
    config = tmp_path / "postmono.toml"
    config.write_text(text.replace('units = ["gamma"]', 'units = ["omega"]', 1))
    assert Cli().run(["check", "--root", str(MODEL_REPO)]) == 0
    assert Cli().run(["check", "--root", str(MODEL_REPO), "--config", str(config)]) == EXIT_NO_PLAN


def test_core_names_no_repo_and_no_stage() -> None:
    forbidden = re.compile(r"posthog|django|products|snob|trunk|github|GITHUB_", re.IGNORECASE)
    stage_literal = re.compile(r"[\"'](draft|ready|queue|recovery|unnarrowed|master|forced)[\"']")
    for source in sorted(CORE.glob("*.py")):
        text = source.read_text()
        assert not forbidden.search(text), f"{source.name} names a repo or CI system"
        assert not stage_literal.search(text), f"{source.name} names a stage"
