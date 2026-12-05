from typing import Any
from uuid import UUID

from rest_framework.exceptions import ValidationError

from products.hogs.backend.domain import transition
from products.hogs.backend.models import CommandReceipt, FileRevision, Topic


def write_file(topic: Topic, state: dict, path: str, data: bytes, operation: UUID, base: int | None) -> FileRevision:
    if not path or len(path.encode()) > 1024 or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValidationError(
            "Choose a file path up to 1,024 characters long, without empty, '.' or '..' folder names."
        )
    versions = topic.files.filter(path=path)
    receipt = topic.receipts.filter(command_id=operation).first()
    replay = versions.filter(operation=operation).first()
    if replay and (receipt is None or receipt.fingerprint in (None, "file")):
        if bytes(replay.contents) != data or base != replay.base:
            raise ValidationError("This request already saved different contents. Use a new request ID.")
        return replay
    if receipt is not None:
        raise ValidationError("This request ID already names a different change. Use a new request ID.")
    latest = versions.order_by("-revision").values_list("revision", flat=True).first()
    revision = (latest or 0) + 1
    head = versions.filter(competing_with=None).order_by("-revision").values_list("revision", flat=True).first()
    if path in state.get("deleted_files", {}):
        head = None
    head_revision = head or 0
    if base is not None and base > 0 and not versions.filter(revision=base).exists():
        raise ValidationError("Unknown file base revision.")
    competing = head_revision if head is not None and base is not None and base != head_revision else None
    file = versions.create(
        topic=topic,
        path=path,
        contents=data,
        operation=operation,
        base=base,
        revision=revision,
        competing_with=competing,
    )
    topic.state = transition(
        "file",
        state,
        {"path": path, "current": competing or revision, "candidate": revision if competing else None, "id": operation},
    )
    topic.revision += 1
    topic.save(update_fields=["state", "revision"])
    CommandReceipt.objects.create(command_id=operation, topic=topic, revision=topic.revision, fingerprint="file")
    return file


def choose_revision(topic: Topic, state: dict[str, Any], command: dict, operation: UUID) -> None:
    suggestion = command.get("suggestion")
    choice = suggestion.get("ChooseFileRevision") if isinstance(suggestion, dict) else None
    if not choice:
        return
    versions = topic.files.filter(path=choice["path"])
    head = versions.filter(competing_with=None).order_by("-revision").values_list("revision", flat=True).first()
    if head is None or head != choice["current"]:
        raise ValidationError("This file changed since you opened the review. Reload and choose again.")
    if choice["use_candidate"]:
        candidate = versions.get(revision=choice["candidate"])
        revision = (versions.order_by("-revision").values_list("revision", flat=True).first() or 0) + 1
        versions.create(
            topic=topic, path=choice["path"], operation=operation, revision=revision, contents=candidate.contents
        )
        state.update(
            transition("file", state, {"path": choice["path"], "current": revision, "candidate": None, "id": operation})
        )
