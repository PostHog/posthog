import re
import json
from uuid import UUID, uuid5

from django.db import transaction
from django.utils.text import slugify

from products.hogs.backend.files import write_file
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import Topic
from products.hogs.backend.replication import snapshot
from products.workflows.backend.facade import api as workflows


def publish_step_result(*, team_id: int, workflow_id: UUID, dispatch_key: str, value: object, **kwargs: object) -> None:
    parts = re.fullmatch(r"([0-9a-fA-F-]{36}):(.+):(\d+(?:\.r\d+)?)", dispatch_key)
    if not parts:
        return
    run, step_id, visit = parts.groups()
    binding = {"id": f"workflow-{workflow_id}", "backend": "posthog", "external_id": str(workflow_id)}
    topics = Topic.objects.for_team(team_id).filter(
        state__topic__routines__contains=[binding], archived=False, deleted=False
    )
    if not topics.exists():
        return
    actions = workflows.get_workflow_actions(team_id=team_id, workflow_id=str(workflow_id))
    label = next((action.name for action in actions if action.id == step_id), step_id)
    contents = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    suffix = "md" if isinstance(value, str) else "json"
    filename = f"{visit}-{slugify(label)[:80] or 'step'}-{uuid5(workflow_id, step_id).hex[:8]}.{suffix}"
    path = f"Routine results/{workflow_id}/{UUID(run)}/{filename}"
    data = contents.encode()
    for pk, owner_id in topics.values_list("pk", "owner_id"):
        if not workflows.can_edit_workflows(team_id=team_id, user_id=owner_id, workflow_id=workflow_id):
            continue
        with transaction.atomic():
            lock_owner(owner_id)
            topic = topics.select_for_update().filter(pk=pk, owner_id=owner_id).first()
            if topic is not None:
                operation = uuid5(pk, f"step-result:{workflow_id}:{dispatch_key}")
                if not topic.files.filter(operation=operation).exists():
                    write_file(topic, snapshot(topic)["state"], path, data, operation, 0)
