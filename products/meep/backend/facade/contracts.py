from datetime import datetime
from uuid import UUID

from posthog.dataclasses import frozen


@frozen
class TopicDetails:
    id: UUID
    title: str
    mission: str
    conversation_id: UUID | None
    created_at: datetime


@frozen
class FileData:
    contents: bytes
    revision: int
    competing_with: int | None


@frozen
class RoutineStep:
    id: str
    kind: str
    name: str
    detail: str | None
    depth: int = 0
    branch: str | None = None


@frozen
class RoutineDetails:
    manual_run_allowed: bool
    enabled: bool
    name: str
    trigger: str
    steps: list[str]
    graph: list[RoutineStep]


@frozen
class SourceCandidate:
    connection: str
    kind: str
    key: str
    label: str
    detail: str = ""


@frozen
class SourceProvider:
    id: int
    provider: str
    name: str


@frozen
class SourceServer:
    host: str
    name: str
    connection: str
    installation_id: str
    tool: str | None


@frozen
class ServerSearch:
    status: str
    detail: str
    tool: str | None
    items: list[SourceCandidate]
