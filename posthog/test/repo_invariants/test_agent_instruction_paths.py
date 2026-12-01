from datetime import date

import pytest

from posthog.test.repo_invariants.agent_instruction_paths import (
    BASELINE,
    REGENERATE,
    RepoPaths,
    dead_reference,
    read_baseline,
    scan,
)
from posthog.test.repo_invariants.ratchet import enforce_baseline

BLOCKING_FROM = date(2026, 12, 8)


def test_agent_instruction_files_name_paths_that_exist() -> None:
    found = scan()
    baseline = read_baseline()

    added = sorted(found - baseline)
    removed = sorted(baseline - found)
    report = "\n".join([*(f"  + {entry}" for entry in added), *(f"  - {entry}" for entry in removed)])
    enforce_baseline(
        added=added,
        removed=removed,
        blocking_from=BLOCKING_FROM,
        message=(
            f"{BASELINE.name} no longer matches the repo.\n"
            "A '+' line is an agent instruction file that names a path that does not exist. "
            "Point it at the file's current location, or delete the reference. "
            "If the path is an example or lives in another repository, add the line to the baseline.\n"
            f"A '-' line now resolves or was removed, so the baseline must drop it. Run: {REGENERATE}\n"
            f"{report}"
        ),
    )


DOC = ".agents/skills/x/SKILL.md"


@pytest.mark.parametrize(
    "token,is_link,expected",
    [
        ("products/a/backend/gone.py", False, "products/a/backend/gone.py"),
        ("products/a/backend/api.py:emit", False, None),
        ("products/a/backend/api.py:", False, None),
        ("products/a/backend/api", False, None),
        ("products/a/backend/ap", False, "products/a/backend/ap"),
        ("products/a/backend/api_v2", False, "products/a/backend/api_v2"),
        ("products/a/migrations/0001", False, None),
        ("products/<name>/backend/gone.py", False, None),
        ("packages/browser/src/gone.ts", False, None),
        ("references/gone.md", True, ".agents/skills/x/references/gone.md"),
        ("references/guide.md#section", True, None),
        ("./gone.md", True, ".agents/skills/x/gone.md"),
        ("SKILL.md", True, None),
        ("#section", True, None),
    ],
)
def test_dead_reference(token: str, is_link: bool, expected: str | None) -> None:
    paths = RepoPaths(
        [
            "products/a/backend/api-old.py",
            "products/a/backend/api.py",
            "products/a/backend/api_v2_client.py",
            "products/a/migrations/0001_initial.py",
            ".agents/skills/x/SKILL.md",
            ".agents/skills/x/references/guide.md",
        ]
    )

    assert dead_reference(DOC, token, is_link, paths) == expected
