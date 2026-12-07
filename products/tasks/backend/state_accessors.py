from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from products.tasks.backend.models import Task, TaskRun

TASK_OWNERSHIP_VERSION_STATE_KEY = "task_ownership_version"


class OwnershipVersion:
    @staticmethod
    def raw(state: Mapping[str, Any] | None) -> object:
        return (state or {}).get(TASK_OWNERSHIP_VERSION_STATE_KEY)

    @staticmethod
    def read(state: Mapping[str, Any] | None) -> str | None:
        value = OwnershipVersion.raw(state)
        return value if isinstance(value, str) else None

    @staticmethod
    def of(row: "Task | TaskRun") -> str | None:
        return OwnershipVersion.read(row.state)

    @staticmethod
    def rotate(task: "Task") -> str:
        version = str(uuid4())
        task.state = {**(task.state or {}), TASK_OWNERSHIP_VERSION_STATE_KEY: version}
        return version

    @staticmethod
    def copy_to_run(task: "Task", run_state: dict[str, Any]) -> None:
        version = OwnershipVersion.of(task)
        if version is not None:
            run_state[TASK_OWNERSHIP_VERSION_STATE_KEY] = version
