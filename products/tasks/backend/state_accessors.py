from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from products.tasks.backend.metrics import observe_state_shadow_mismatch

if TYPE_CHECKING:
    from products.tasks.backend.models import Task, TaskRun

TASK_OWNERSHIP_VERSION_STATE_KEY = "task_ownership_version"
OWNERSHIP_VERSION_FIELD = "stored_ownership_version"
WARM_RUN_STATE_KEY = "await_user_message"
INHERITED_SETTINGS = {
    "adapter": "runtime_adapter",
    "model": "model",
    "reasoning_effort": "reasoning_effort",
    "context_window": "context_window",
    "fast_mode": "fast_mode",
    "permission_mode": "initial_permission_mode",
    "pr_authorship_mode": "pr_authorship_mode",
    "auto_publish": "auto_publish",
    "sandbox_template": "sandbox_template",
}


class OwnershipVersion:
    @staticmethod
    def raw(state: Mapping[str, Any] | None) -> object:
        return (state or {}).get(TASK_OWNERSHIP_VERSION_STATE_KEY)

    @staticmethod
    def read(state: Mapping[str, Any] | None) -> str | None:
        value = OwnershipVersion.raw(state)
        return value if isinstance(value, str) else None

    @staticmethod
    def disputed(stored: str | None, in_state: object) -> bool:
        return stored is not None and in_state is not None and stored != in_state

    @staticmethod
    def unmatchable() -> str:
        return f"disputed:{uuid4()}"

    @staticmethod
    def of(row: "Task | TaskRun") -> str | None:
        from_state = OwnershipVersion.read(row.state)
        if OWNERSHIP_VERSION_FIELD in row.get_deferred_fields():
            return from_state
        stored = row.stored_ownership_version
        if stored != from_state:
            observe_state_shadow_mismatch(key="ownership_version", model=row._meta.model_name or "")
        if OwnershipVersion.disputed(stored, from_state):
            return OwnershipVersion.unmatchable()
        return stored or from_state

    @staticmethod
    def rotate(task: "Task") -> str:
        version = str(uuid4())
        task.state = {**(task.state or {}), TASK_OWNERSHIP_VERSION_STATE_KEY: version}
        task.stored_ownership_version = version
        return version

    @staticmethod
    def copy_to_run(task: "Task", run_state: dict[str, Any]) -> str | None:
        version = OwnershipVersion.of(task)
        if version is not None:
            run_state[TASK_OWNERSHIP_VERSION_STATE_KEY] = version
        return version


class TaskOptions:
    @staticmethod
    def settings_of(run_state: Mapping[str, Any] | None) -> dict[str, Any]:
        state = run_state or {}
        return {option: state.get(state_key) for option, state_key in INHERITED_SETTINGS.items()}

    @staticmethod
    def merged(options: Mapping[str, Any] | None, run_state: Mapping[str, Any] | None) -> dict[str, Any]:
        return {**(options or {}), **TaskOptions.settings_of(run_state)}

    @staticmethod
    def is_waiting_warm_run(run_state: Mapping[str, Any] | None) -> bool:
        return (run_state or {}).get(WARM_RUN_STATE_KEY) is True

    @staticmethod
    def inherited_state(
        task: "Task",
        run_state: Mapping[str, Any] | None,
        *,
        run_id: UUID | None = None,
        settings: Collection[str] = tuple(INHERITED_SETTINGS),
    ) -> dict[str, Any]:
        state = dict(run_state or {})
        if "options" not in task.get_deferred_fields():
            recorded = task.options or {}
            from_run = TaskOptions.settings_of(state)
            differs = any(recorded.get(option) != from_run[option] for option in settings)
            if differs and (run_id is None or task.takes_settings_from(run_id)):
                observe_state_shadow_mismatch(key="options", model="task")
        return state
