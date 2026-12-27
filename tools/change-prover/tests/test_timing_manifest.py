import json
from pathlib import Path
from typing import Any

import pytest

from change_prover import (
    prove as prover,
    prove_timing,
)
from change_prover.core import timing_manifest
from change_prover.core.policy import Refused
from change_prover.core.timing_manifest import PATH, TESTS_BOT_USER_ID
from tests.test_revert import REPOSITORY, Repo

STORY = "frontend/src/scenes/Dashboard.stories.tsx"


def manifest(entries: object) -> bytes:
    return json.dumps(entries).encode()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (manifest({STORY: {"chromium": 12.5, "firefox": 3, "webkit": 0.5}}), None),
        (b"not json", "not valid UTF-8 JSON"),
        (b"\xef\xbb\xbf" + manifest({STORY: {"chromium": 1}}), "not valid UTF-8 JSON"),
        (json.dumps({STORY: {"chromium": 1}}).encode("utf-16"), "not valid UTF-8 JSON"),
        (manifest([STORY]), "not a non-empty JSON object"),
        (manifest({}), "not a non-empty JSON object"),
        (f'{{"{STORY}": {{"chromium": 1}}, "{STORY}": {{"chromium": 2}}}}'.encode(), "repeats a key"),
        (manifest({"frontend/src/scenes/Dashboard.tsx": {"chromium": 1}}), "not a repo-relative .stories.tsx"),
        (manifest({"../outside/x.stories.tsx": {"chromium": 1}}), "not a repo-relative .stories.tsx"),
        (manifest({f"/{STORY}": {"chromium": 1}}), "not a repo-relative .stories.tsx"),
        (manifest({STORY: {}}), "not a non-empty object"),
        (manifest({STORY: {"safari": 1}}), "a browser that Storybook CI does not run"),
        (manifest({STORY: {"chromium": "1"}}), "not a number"),
        (manifest({STORY: {"chromium": True}}), "not a number"),
        (manifest({STORY: {"chromium": 0}}), "not above 0"),
        (manifest({STORY: {"chromium": -1}}), "not above 0"),
        (manifest({STORY: {"chromium": 3601}}), "not above 0"),
        (f'{{"{STORY}": {{"chromium": NaN}}}}'.encode(), "not a number of seconds"),
        (b" " * (timing_manifest.MAX_BYTES + 1), "larger than"),
    ],
)
def test_the_manifest_must_have_the_shape_the_refresh_workflow_writes(text: bytes, reason: str | None) -> None:
    if reason is None:
        timing_manifest.check_manifest(text)
    else:
        with pytest.raises(Refused, match=reason):
            timing_manifest.check_manifest(text)


class TimingGitHub(prover.GitHub):
    """Answers the API calls the timing lane makes from a real repository."""

    def __init__(self, repo: Repo, head: str, author: int, pusher: int) -> None:
        super().__init__(REPOSITORY, "token")
        self.repo, self.head, self.author, self.pusher = repo, head, author, pusher

    def get(self, path: str) -> Any:
        if path.startswith("activity?"):
            return [{"after": self.head, "actor": {"id": self.pusher}}]
        if path.startswith(f"commits/{self.head}/pulls"):
            head = {"sha": self.head, "ref": "pr", "repo": {"full_name": REPOSITORY}}
            return [
                {"number": 7, "state": "open", "user": {"id": self.author}, "base": {"ref": "master"}, "head": head}
            ]
        if path.startswith("pulls/7/files"):
            base = self.repo.git("merge-base", "master", self.head).strip()
            return [{"filename": name} for name in self.repo.git("diff", "--name-only", base, self.head).split()]
        assert path.startswith(f"compare/master...{self.head}")
        return {"merge_base_commit": {"sha": self.repo.git("merge-base", "master", self.head).strip()}}


REFRESHED = {PATH: manifest({STORY: {"chromium": 9.1, "firefox": 4.2, "webkit": 3.3}}).decode()}
EXECUTABLE: dict[str, str] = {}


@pytest.mark.parametrize(
    ("files", "author", "pusher", "expected"),
    [
        (REFRESHED, TESTS_BOT_USER_ID, TESTS_BOT_USER_ID, [PATH]),
        (EXECUTABLE, TESTS_BOT_USER_ID, TESTS_BOT_USER_ID, "does not have mode 100644"),
        # Any other author gets a check that attests nothing, so stamphog does not wait on their PR.
        (REFRESHED, 1, 1, None),
        (REFRESHED, TESTS_BOT_USER_ID, 42, "not pushed by the pull request author"),
        ({**REFRESHED, "frontend/src/app.ts": "x\n"}, TESTS_BOT_USER_ID, TESTS_BOT_USER_ID, "changes more than"),
        ({PATH: '{"x": 1}'}, TESTS_BOT_USER_ID, TESTS_BOT_USER_ID, "not a repo-relative .stories.tsx"),
    ],
)
def test_the_timing_manifest_proof_on_a_real_repository(
    tmp_path: Path, files: dict[str, str], author: int, pusher: int, expected: list[str] | str | None
) -> None:
    upstream = Repo(tmp_path / "upstream")
    issuer = upstream.commit(
        "Add the prover",
        {
            "tools/change-prover/issuer.yml": "paths:\n  - tools/change-prover/\n",
            PATH: manifest({STORY: {"chromium": 1}}).decode(),
        },
    )
    upstream.git("switch", "-q", "-c", "pr")
    if files is EXECUTABLE:
        upstream.git("update-index", "--chmod=+x", PATH)
        upstream.git("commit", "-q", "-m", "Make the manifest executable")
        head = upstream.head()
    else:
        head = upstream.commit("Refresh the timings", files)
    runner = Repo(tmp_path / "runner")
    runner.git("remote", "add", "origin", upstream.path.as_uri())
    runner.git("fetch", "-q", "--depth=1", "origin", issuer)

    def proof() -> prover.Proof | None:
        request = prover.IdentifyRequest(REPOSITORY, "master", head)
        found = prove_timing.identify(request, TimingGitHub(upstream, head, author, pusher))
        if isinstance(found, prover.Ineligible):
            return None
        assert isinstance(found, prover.Identified)
        timing_request = prove_timing.TimingProveRequest(head, issuer, found.merge_base)
        return prove_timing.prove(timing_request, prover.Git(runner.path))

    if isinstance(expected, str):
        with pytest.raises(Refused, match=expected):
            proof()
        return
    proved = proof()
    if expected is None:
        assert proved is None
        return
    assert proved == prover.Proof(
        expected, {"tools/change-prover/": upstream.git("rev-parse", f"{issuer}:tools/change-prover").strip()}
    )
