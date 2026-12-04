import sys
import json
import subprocess
import importlib.util
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).with_name("lib_importers.py")
REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("lib_importers", SCRIPT_PATH)
assert SPEC is not None
assert SPEC.loader is not None
lib_importers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lib_importers)

GIT = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]


def git(root: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def commit(root: Path, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--allow-empty", "-m", "change")
    return git(root, "rev-parse", "HEAD")


def make_repo(root: Path, core_imports: bool) -> str:
    root.mkdir()
    git(root, "init", "--quiet")
    return commit(
        root,
        {
            "packages/owners-yaml/owners_yaml/__init__.py": "",
            "products/alpha/backend/uses.py": "from owners_yaml import load\n",
            "products/beta/backend/api.py": "from products.alpha.backend import uses\n",
            "products/gamma/backend/api.py": "# import owners_yaml is prose here\nimport owners_yaml_extra\n",
            "posthog/settings.py": "import owners_yaml\n" if core_imports else "",
        },
    )


def graph_answer(head: str, isolated: set[str], overrides: dict | None = None) -> dict:
    groups = {
        unit: {
            "claimed": None,
            "passes": unit in isolated,
            "closure": [],
        }
        for unit in ("alpha", "beta", "gamma")
    }
    answer = {
        "format": 2,
        "head": head,
        "dirty": False,
        "complete": True,
        "groups": groups,
        "graph": {"beta": ["alpha"], "posthog": ["beta"]},
    }
    answer.update(overrides or {})
    return answer


@pytest.mark.parametrize(
    "isolated,core_imports,expected",
    [
        ({"alpha", "beta"}, False, ["alpha", "beta"]),
        ({"alpha"}, False, ["alpha", "beta", "django"]),
        ({"alpha", "beta"}, True, ["alpha", "beta", "django"]),
    ],
    ids=["importer-and-its-dependent", "non-isolated-dependent-runs-django", "core-importer-runs-django"],
)
def test_reaches_the_importers_and_their_dependents(
    tmp_path: Path, isolated: set[str], core_imports: bool, expected: list[str]
) -> None:
    repo = tmp_path / "repo"
    base = make_repo(repo, core_imports)
    head = commit(repo, {"packages/owners-yaml/owners_yaml/__init__.py": "VERSION = 2\n"})
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps(graph_answer(head, isolated)))

    evidence = lib_importers.LibImporters(repo, base, head).evidence(graph)

    assert evidence == {"format": 1, "complete": True, "targets": expected}


@pytest.mark.parametrize(
    "overrides",
    [
        {"head": "c" * 40},
        {"base": "c" * 40},
        {"dirty": True},
        {"complete": False},
        {"graph": {"beta": "alpha"}},
        {"groups": {"alpha": {"claimed": "products/alpha", "passes": "yes"}}},
        None,
    ],
    ids=["other-head", "other-base", "dirty", "incomplete", "malformed-graph", "malformed-group", "missing"],
)
def test_an_unusable_graph_writes_incomplete_evidence(tmp_path: Path, overrides: dict | None) -> None:
    repo = tmp_path / "repo"
    base = make_repo(repo, core_imports=False)
    head = commit(repo, {"packages/owners-yaml/owners_yaml/__init__.py": "VERSION = 2\n"})
    graph = tmp_path / "graph.json"
    if overrides is not None:
        graph.write_text(json.dumps(graph_answer(head, {"alpha", "beta"}, overrides)))

    evidence = lib_importers.LibImporters(repo, base, head).evidence(graph)

    assert evidence == {"format": 1, "complete": False, "targets": []}


def test_a_deleted_product_file_writes_incomplete_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = make_repo(repo, core_imports=False)
    head = commit(
        repo,
        {"packages/owners-yaml/owners_yaml/__init__.py": "VERSION = 2\n", "products/gamma/backend/api.py": None},
    )
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps(graph_answer(head, {"alpha", "beta"})))

    evidence = lib_importers.LibImporters(repo, base, head).evidence(graph)

    assert evidence == {"format": 1, "complete": False, "targets": []}


def test_an_unreadable_product_file_writes_incomplete_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = make_repo(repo, core_imports=False)
    head = commit(repo, {"packages/owners-yaml/owners_yaml/__init__.py": "VERSION = 2\n"})
    (repo / "products/gamma/backend/consumer.py").symlink_to(tmp_path / "missing.py")
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps(graph_answer(head, {"alpha", "beta"})))

    evidence = lib_importers.LibImporters(repo, base, head).evidence(graph)

    assert evidence == {"format": 1, "complete": False, "targets": []}


def test_the_cli_writes_stamped_evidence_and_needs_no_graph_without_a_lib_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = make_repo(repo, core_imports=True)
    head = commit(repo, {"products/alpha/backend/other.py": ""})
    out = tmp_path / "lib-importers.json"
    command = [sys.executable, str(SCRIPT_PATH), "--root", str(repo), "--base", base, "--head", head]

    subprocess.run([*command, "--graph", str(tmp_path / "missing.json"), "--out", str(out)], check=True)

    assert json.loads(out.read_text()) == {"format": 1, "complete": True, "targets": [], "base": base, "head": head}


def test_lib_packages_match_the_python_import_names_package_json_declares() -> None:
    declared = {}
    for manifest in sorted(REPO_ROOT.glob("packages/*/package.json")):
        name = json.loads(manifest.read_text()).get("pythonImportName")
        if name is not None:
            declared[str(manifest.parent.relative_to(REPO_ROOT))] = name

    assert declared == lib_importers.LIB_PACKAGES
