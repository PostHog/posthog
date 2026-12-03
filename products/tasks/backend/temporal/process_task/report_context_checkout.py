import shlex

from posthog.temporal.common.logger import get_logger

from products.tasks.backend.facade.repo_selection_types import PROVISIONAL_CHECKOUT_PATH
from products.tasks.backend.logic.services.sandbox import SandboxBase, is_public_sandbox_repo
from products.tasks.backend.models import Task
from products.tasks.backend.temporal.process_task.utils import get_scoped_github_token

logger = get_logger(__name__)


def prepare_report_context_checkout(
    sandbox: SandboxBase, task: Task, repositories: list[str], *, routed_git_reads: bool
) -> None:
    if task.origin_product != Task.OriginProduct.SIGNAL_REPORT or not (report_id := task.signal_report_source_id):
        return
    from products.signals.backend.facade.github_optional import pilot_repository_integration_id  # noqa: PLC0415
    from products.signals.backend.facade.report_tasks import (  # noqa: PLC0415 -- Signals also starts task workflows
        implementation_context_repository,
        is_report_implementation_task,
    )

    if not is_report_implementation_task(team_id=task.team_id, report_id=str(report_id), task_id=str(task.pk)):
        return

    # A restored sandbox can contain a checkout that a new selection or a disconnected installation no longer permits.
    path = shlex.quote(PROVISIONAL_CHECKOUT_PATH)
    if sandbox.execute(f"rm -rf -- {path}", timeout_seconds=30).exit_code:
        raise RuntimeError("Could not clear the previous Self-driving context checkout")
    if routed_git_reads or not task.repository or repositories != [task.repository]:
        return

    try:
        repository = implementation_context_repository(
            team_id=task.team_id, report_id=str(report_id), repository=task.repository
        )
        if not repository:
            return
        installation_id = pilot_repository_integration_id(task.team_id, repository)
        if installation_id is None:
            return
        url = f"https://github.com/{repository}.git"
        credentials = ""
        if not is_public_sandbox_repo(repository):
            token = get_scoped_github_token(
                task.team_id, installation_id, [repository], {"contents": "read", "metadata": "read"}
            )
            if not token:
                return
            # The rewrite applies to this clone only. Git saves the clean URL as origin.
            authenticated = f"https://x-access-token:{token}@github.com/{repository}.git"
            credentials = f"-c {shlex.quote(f'url.{authenticated}.insteadOf={url}')} "
        git = 'env -i PATH="$PATH" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 git'
        result = sandbox.execute(
            f"cd / && {git} {credentials}-c credential.helper= -c http.followRedirects=false "
            f"clone --depth=1 --single-branch --no-tags --config remote.origin.pushurl=/dev/null -- "
            f"{shlex.quote(url)} {path}",
            timeout_seconds=120,
        )
        if result.exit_code == 0:
            return
    except Exception as error:
        logger.warning("signals_context_checkout_unavailable", task_id=str(task.pk), error_type=type(error).__name__)

    if sandbox.execute(f"rm -rf -- {path}", timeout_seconds=30).exit_code:
        raise RuntimeError("Could not clear an incomplete Self-driving context checkout")
