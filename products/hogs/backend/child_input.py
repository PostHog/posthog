from uuid import UUID, uuid5

from django.db import transaction

from rest_framework.exceptions import ValidationError

from posthog.models import Team, User

from products.hogs.backend.board import check_child_capacity, resume_board_run
from products.hogs.backend.chat import check_access
from products.hogs.backend.delegation import _parent
from products.tasks.backend.facade import api


@transaction.atomic
def answer_child(
    team: Team,
    user: User,
    parent_task_id: UUID,
    topic_id: UUID,
    request_id: UUID,
    item_id: UUID,
    answer: str,
    question_run_id: UUID,
    parent_run_id: UUID,
) -> dict[str, str]:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    replay_key = uuid5(request_id, f"answer:{item_id}:{question_run_id}:{answer}")
    previous = topic.board_runs.filter(request_id=replay_key).first()
    if previous:
        return {"item_id": str(previous.item_id), "task_id": str(previous.task_id), "run_id": str(previous.run_id)}

    job = topic.board_runs.filter(item_id=item_id).order_by("-id").first()
    if job is None or job.parent_turn_id is None or not job.finished or job.run_id != question_run_id:
        raise ValidationError("This task is no longer waiting for that answer.")
    run = api.get_task_run(job.run_id, team.pk)
    if (
        run is None
        or run.task_id != job.task_id
        or run.status != "completed"
        or not isinstance(run.output, dict)
        or run.output.get("needs_input") is not True
    ):
        raise ValidationError("This task has no question to answer.")
    item = next((item for item in topic.state["tasks"] if item["id"] == str(item_id)), None)
    if item is None or item["column"] != "NeedsYou" or item.get("action") is not None:
        raise ValidationError("Open the task to review its current state.")

    check_child_capacity(topic)
    check_access(team, user)
    resumed = resume_board_run(topic, user, job, answer, request_id=replay_key)
    if resumed is None:
        raise ValidationError("The task could not resume. Try again.")
    return {"item_id": str(resumed.item_id), "task_id": str(resumed.task_id), "run_id": str(resumed.run_id)}
