import os
import sys
import json
import subprocess
import importlib.util
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).with_name("postmono_links.py")
SPEC = importlib.util.spec_from_file_location("postmono_links", SCRIPT_PATH)
assert SPEC is not None
assert SPEC.loader is not None
postmono_links = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(postmono_links)


def write_package(directory: Path, name: str, scripts: dict[str, str]) -> None:
    (directory / "package.json").write_text(json.dumps({"name": name, "scripts": scripts}))


def make_repo(root: Path) -> None:
    (root / "shared/data").mkdir(parents=True)
    (root / "shared/data/rules.json").write_text("{}")
    (root / "products/alpha").mkdir(parents=True)
    (root / "products/alpha/AGENTS.md").write_text("docs")
    os.symlink("AGENTS.md", root / "products/alpha/CLAUDE.md")
    os.symlink("../../shared/data", root / "products/alpha/data")
    (root / "products/beta").mkdir(parents=True)
    os.symlink("../alpha/data/rules.json", root / "products/beta/rules.json")
    os.symlink("../../shared/gone.json", root / "products/beta/gone.json")
    os.symlink("../products/alpha/AGENTS.md", root / "shared/outside.md")
    write_package(root / "products/alpha", "@posthog/products-alpha", {"backend:test": "pytest"})
    write_package(root / "products/beta", "@posthog/products-beta", {"backend:test": "pytest"})
    # Products without backend tests, whose links turbo-discover.js drops.
    (root / "products/app_shell").mkdir(parents=True)
    write_package(root / "products/app_shell", "@posthog/products-app-shell", {"test": "jest"})
    os.symlink("../../shared/data", root / "products/app_shell/data")
    (root / "products/native").mkdir(parents=True)
    write_package(root / "products/native", "native-app", {"backend:test": "pytest"})
    os.symlink("../../shared/data", root / "products/native/data")
    os.symlink("../shared/data/rules.json", root / "products/rules.json")
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
    subprocess.run(["git", "add", "--all"], cwd=root, check=True)


def test_evidence_names_every_path_a_link_runs_through(tmp_path: Path) -> None:
    make_repo(tmp_path)

    evidence = postmono_links.LinkReader(tmp_path).evidence(["products/"])

    assert evidence == {
        "format": 1,
        "links": [
            {"link": "products/alpha/CLAUDE.md", "target": "products/alpha/AGENTS.md"},
            {"link": "products/alpha/data", "target": "shared/data"},
            # The dangling chain still names its missing file.
            {"link": "products/beta/gone.json", "target": "shared/gone.json"},
            # The hop names a path inside a directory link, and the chain ends at the real file a change touches.
            {"link": "products/beta/rules.json", "target": "products/alpha/data/rules.json"},
            {"link": "products/beta/rules.json", "target": "shared/data/rules.json"},
            # A link directly under products/ loads for every product.
            {"link": "products/rules.json", "target": "shared/data/rules.json"},
        ],
    }


def test_a_carriage_return_in_a_link_name_is_kept(tmp_path: Path) -> None:
    make_repo(tmp_path)
    os.symlink("AGENTS.md", tmp_path / "products/alpha/GUIDE\r.md")
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)

    links = postmono_links.LinkReader(tmp_path).links(["products/alpha/"])

    assert "products/alpha/GUIDE\r.md" in links


def test_a_product_manifest_outside_the_root_is_not_read(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    make_repo(root)
    write_package(tmp_path, "@posthog/products-gamma", {"backend:test": "pytest"})
    (root / "products/gamma").mkdir()
    os.symlink(tmp_path / "package.json", root / "products/gamma/package.json")

    with pytest.raises(postmono_links.ManifestError, match="is no regular file inside"):
        postmono_links.LinkReader(root).evidence(["products/"])


def test_the_cli_stamps_the_given_base_and_the_checked_out_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "--quiet", "-m", "base"], cwd=repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True)
    base = "a" * 40
    out = tmp_path / "links.json"

    command = [sys.executable, str(SCRIPT_PATH), "--root", str(repo), "--base", base, "--under", "products/"]
    subprocess.run([*command, "--out", str(out)], check=True)

    evidence = json.loads(out.read_text())
    assert (evidence["base"], evidence["head"]) == (base, head.stdout.strip())
    assert evidence["links"] == postmono_links.LinkReader(repo).evidence(["products/"])["links"]


def test_the_cli_writes_nothing_without_a_commit_to_stamp(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    out = tmp_path / "links.json"

    command = [sys.executable, str(SCRIPT_PATH), "--root", str(repo), "--base", "a" * 40, "--under", "products/"]
    completed = subprocess.run([*command, "--out", str(out)])

    assert completed.returncode != 0
    assert not out.exists()
