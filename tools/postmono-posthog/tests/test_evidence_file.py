import os
import json
from pathlib import Path

import pytest

from postmono_posthog.evidence_file import EnvelopeError, StampedEvidenceWriter

BASE = "a" * 40
HEAD = "b" * 40


def test_writes_the_data_with_both_stamps(tmp_path: Path) -> None:
    path = tmp_path / "schema-impact.json"
    StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "complete": True, "targets": ["django"]})

    assert json.loads(path.read_text()) == {
        "format": 1,
        "complete": True,
        "targets": ["django"],
        "base": BASE,
        "head": HEAD,
    }
    assert [entry.name for entry in tmp_path.iterdir()] == ["schema-impact.json"]


def test_a_write_that_fails_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "selection.postmono.json"

    def disk_full(descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", disk_full)
    with pytest.raises(OSError):
        StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "status": "ok"})

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "base, head",
    [
        ("a" * 12, HEAD),
        (BASE, "HEAD"),
        (BASE, "B" * 40),
        ("", HEAD),
    ],
)
def test_refuses_a_stamp_that_is_not_a_full_commit_id(base: str, head: str) -> None:
    with pytest.raises(EnvelopeError):
        StampedEvidenceWriter(base, head)


def test_refuses_data_that_carries_its_own_stamp(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    with pytest.raises(EnvelopeError):
        StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "head": "c" * 40, "links": []})

    assert not path.exists()
