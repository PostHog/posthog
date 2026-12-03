"""Prove that one pull request is a well-formed refresh of the Storybook timing manifest.

This is the shell: it reads git and the GitHub API. Every refusal is decided in
`change_prover.core`.
"""

from __future__ import annotations

from dataclasses import dataclass

from change_prover.core import identity, timing_manifest
from change_prover.core.policy import Refused
from change_prover.prove import Git, GitHub, Identified, IdentifyRequest, Ineligible, Proof, issuer_pins

LANE = "timing_manifest"


@dataclass(frozen=True)
class TimingProveRequest:
    head_sha: str
    workflow_sha: str
    merge_base: str


def identify(request: IdentifyRequest, github: GitHub) -> Identified | Ineligible | None:
    """The pull request to prove at the requested head, the one that gets no proof, or None when none is open.

    The bot must have pushed the head, so another account cannot add commits to the bot's pull request.
    """
    head = request.head_sha
    pr = identity.pick_any_pull_request(github.pull_requests(head, request.base_branch))
    if pr is None:
        return None
    if not timing_manifest.check_author(pr["user"]["id"]):
        # stamphog waits for this check on every pull request that changes the manifest, and takes
        # a signed result only when it names the pull request.
        return Ineligible(pr["number"])
    try:
        identity.check_head_repository(pr, request.repository)
        identity.check_pusher(pr, github.pusher_id(pr["head"]["ref"], head))
        timing_manifest.check_changes(github.changed_paths(pr["number"]))
        return Identified(pr["number"], github.merge_base(request.base_branch, head), LANE)
    except Refused as refusal:
        raise Refused(str(refusal), pr=pr["number"]) from refusal


def prove(request: TimingProveRequest, git: Git) -> Proof:
    """The proof that the head changes only a well-formed manifest, or a Refused."""
    head, merge_base = request.head_sha, request.merge_base
    git.fetch(merge_base, head)
    pins = issuer_pins(git, request.workflow_sha)
    files = git.changed_paths(merge_base, head)
    timing_manifest.check_changes(files)
    text = git.show(head, timing_manifest.PATH)
    if text is None:
        raise Refused(f"the pull request deletes {timing_manifest.PATH}")
    timing_manifest.check_mode(git.mode(head, timing_manifest.PATH) or "")
    timing_manifest.check_manifest(text)
    return Proof(files, dict(sorted(pins.items())))
