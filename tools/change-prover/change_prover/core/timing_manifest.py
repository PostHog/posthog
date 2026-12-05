"""Which pull request is a well-formed refresh of the Storybook timing manifest, decided from plain values.

The manifest maps each story file to the seconds it took per browser. `common/storybook/test-sequencer.js`
weights its shard bin-packing with it, and `bin/find-affected-stories` sizes the shard count from it, up
to a fixed maximum. Every story file still runs whatever the manifest says, so a wrong value can only make
the shards less even. The proof checks that the pull request changes the manifest alone, that its author
is the bot the refresh workflow runs as, and that the content has exactly the shape the workflow writes.
It does not check that the timings were measured. Workflows that run on pull requests can also mint a token
for that bot, so the author check does not identify the refresh workflow, and the shape check carries the proof.
"""

from __future__ import annotations

import re
import json
import math
from collections.abc import Collection
from typing import Any

from change_prover.core.policy import Refused

PATH = "common/storybook/storybook-timings.json"
REGULAR_FILE_MODE = "100644"
# The account `ci-storybook-update-test-timing.yml` opens the pull request and pushes the commit as.
TESTS_BOT_USER_ID = 250237707
BROWSERS = frozenset({"chromium", "firefox", "webkit"})
STORY_FILE = re.compile(r"[A-Za-z0-9._@-]+(/[A-Za-z0-9._@-]+)*\.stories\.tsx")
# Bounds far above any real manifest, so that only a malformed or hostile file reaches them.
MAX_BYTES = 4 * 1024 * 1024
MAX_STORY_FILES = 20_000
MAX_SECONDS = 3600


def check_author(author_id: int) -> bool:
    """True when the pull request author is the bot the refresh workflow runs as."""
    return author_id == TESTS_BOT_USER_ID


def check_changes(files: Collection[str]) -> None:
    if list(files) != [PATH]:
        raise Refused(f"the pull request changes more than {PATH}")


def check_mode(mode: str) -> None:
    """Refuse any mode but a plain file's, because a mode-only change passes every content check."""
    if mode != REGULAR_FILE_MODE:
        raise Refused(f"{PATH} does not have mode {REGULAR_FILE_MODE}")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise Refused("the manifest repeats a key")
    return dict(pairs)


def _refuse_constant(name: str) -> None:
    raise Refused(f"the manifest holds {name}, which is not a number of seconds")


def _check_seconds(value: object) -> None:
    # `bool` is a subclass of `int`, and `true` is not a duration.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise Refused("a timing is not a number")
    # The sequencer adds each timing to the lightest shard, so zero timings would put every story file
    # on the first shard.
    if not math.isfinite(value) or not 0 < value <= MAX_SECONDS:
        raise Refused(f"a timing is not above 0 and at most {MAX_SECONDS} seconds")


def check_manifest(text: bytes) -> None:
    """Refuse unless the text is a JSON object of story files to per-browser seconds, as the workflow writes it."""
    if len(text) > MAX_BYTES:
        raise Refused(f"the manifest is larger than {MAX_BYTES} bytes")
    try:
        # `json.loads` on bytes also accepts UTF-16, UTF-32 and a byte order mark, which the Node readers
        # refuse, and those readers then use no timings. A `str` with a byte order mark raises here.
        manifest = json.loads(text.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_refuse_constant)
    except ValueError as error:
        raise Refused("the manifest is not valid UTF-8 JSON without a byte order mark") from error
    if not isinstance(manifest, dict) or not manifest:
        raise Refused("the manifest is not a non-empty JSON object")
    if len(manifest) > MAX_STORY_FILES:
        raise Refused(f"the manifest lists more than {MAX_STORY_FILES} story files")
    for path, per_browser in manifest.items():
        if not STORY_FILE.fullmatch(path) or any(segment in (".", "..") for segment in path.split("/")):
            raise Refused("a manifest key is not a repo-relative .stories.tsx path")
        if not isinstance(per_browser, dict) or not per_browser:
            raise Refused("a manifest entry is not a non-empty object")
        if not set(per_browser) <= BROWSERS:
            raise Refused("a manifest entry names a browser that Storybook CI does not run")
        for seconds in per_browser.values():
            _check_seconds(seconds)
