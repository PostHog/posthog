import json
import mimetypes
from hashlib import sha256
from uuid import UUID

from rest_framework.exceptions import ValidationError

from posthog.storage import object_storage

from products.tasks.backend.facade.contracts import TaskRunInputFile


def _prefix(team_id: int, owner_id: int, view_id: UUID) -> str:
    return f"meep/view-inputs/{team_id}/{owner_id}/{view_id}"


def _store(key: str, contents: bytes, team_id: int) -> None:
    object_storage.write(key, contents, {"Tagging": f"ttl_days=30&team_id={team_id}"})


def _draft_key(prefix: str, name: str) -> str:
    if not name or len(name.encode()) > 255 or name in (".", "..") or any(c in name for c in ("/", "\\", "\x00")):
        raise ValidationError("Choose a file with a plain filename.")
    return f"{prefix}/draft/{sha256(name.encode()).hexdigest()}"


def stage_view_file(team_id: int, owner_id: int, view_id: UUID, name: str, contents: bytes) -> None:
    prefix = _prefix(team_id, owner_id, view_id)
    draft = _draft_key(prefix, name)
    digest = sha256(contents).hexdigest()
    _store(f"{prefix}/contents/{digest}", contents, team_id)
    _store(draft, json.dumps([digest, len(contents)]).encode(), team_id)


def snapshot_view_files(team_id: int, owner_id: int, view_id: UUID, turn_id: UUID, names: list[str]) -> None:
    prefix = _prefix(team_id, owner_id, view_id)
    entries = []
    for name in names:
        entry = object_storage.read_bytes(_draft_key(prefix, name), missing_ok=True)
        if entry is None:
            raise ValidationError(f"Attach {name} again before sending.")
        digest, size = json.loads(entry)
        entries.append([name, digest, size])
    _store(f"{prefix}/turns/{turn_id}", json.dumps(entries).encode(), team_id)


def turn_inputs(team_id: int, owner_id: int, view_id: UUID, turn_id: str) -> list[TaskRunInputFile]:
    prefix = _prefix(team_id, owner_id, view_id)
    manifest = object_storage.read_bytes(f"{prefix}/turns/{UUID(turn_id)}", missing_ok=True)
    if manifest is None:
        raise ValidationError("Attach the files again and resend the request.")
    return [
        TaskRunInputFile(
            id=f"{turn_id}-{index}",
            name=name,
            storage_path=f"{prefix}/contents/{digest}",
            size_bytes=size,
            content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        )
        for index, (name, digest, size) in enumerate(json.loads(manifest))
    ]
