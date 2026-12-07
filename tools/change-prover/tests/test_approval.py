import subprocess

import pytest

from change_prover import approval

UV_LOCK = """version = 1
{packages}
"""
UV_PACKAGE = """
[[package]]
name = "{name}"
version = "{version}"
source = {{ registry = "https://pypi.org/simple" }}
"""
PNPM_LOCK = """lockfileVersion: '9.0'

packages:

  '@posthog/first-party@1.0.0':
    resolution: {integrity: sha512-aaaa}
"""


def commit(repo, packages, *, with_pnpm=False):
    (repo / "uv.lock").write_text(
        UV_LOCK.format(packages="".join(UV_PACKAGE.format(name=n, version=v) for n, v in packages))
    )
    if with_pnpm:
        (repo / "pnpm-lock.yaml").write_text(PNPM_LOCK)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "change"], cwd=repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def history(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    base = commit(tmp_path, [("kept", "1.0.0")])
    bumped = commit(tmp_path, [("kept", "2.0.0")], with_pnpm=True)
    head = commit(tmp_path, [("kept", "2.0.0"), ("added", "1.0.0")], with_pnpm=True)
    return {"base": base, "bumped": bumped, "head": head}


@pytest.mark.parametrize(
    "approved, pending",
    [
        ((), True),
        (("bumped",), True),
        (("head",), False),
    ],
)
def test_a_new_package_name_needs_an_approval_at_a_commit_that_has_it(history, approved, pending):
    request = approval.ApprovalRequest(
        base=history["base"],
        head=history["head"],
        approved_commits=tuple(history[name] for name in approved),
        summary_path=None,
    )

    text, is_pending = approval.check(request)

    assert is_pending is pending
    assert "`pypi:added`" in text
    assert "kept" not in text
    assert "first-party" not in text
