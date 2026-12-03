from collections.abc import Callable, Iterator, Mapping
from typing import Any

from django.db.models import Q, QuerySet

import structlog
import posthoganalytics
from prometheus_client import Counter

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.team import Team
from posthog.tasks.email import send_workflow_email_sender_unusable

from products.workflows.backend.facade.contracts import UnusableEmailSender, UnusableEmailStep
from products.workflows.backend.facade.enums import HogFlowOriginProduct
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.sandbox_email.provisioning import own_sender_verification

logger = structlog.get_logger(__name__)

SENDER_UNUSABLE_NOTICE_FLAG = "workflows-sender-unusable-notice"

_PAGE_SIZE = 500
_WORKFLOW_PAGE_SIZE = 50

sender_unusable_notice_failures_total = Counter(
    "workflow_email_sender_unusable_notice_failures_total",
    "Projects or notices the daily unusable email sender check could not finish, by the step that failed.",
    labelnames=["step"],
)

_FUNCTION_STEP_TYPES = ("function", "function_email", "function_sms")

# A Hog input merges the object this key's template returns under the fields stored next to it, so a sender can
# come from it at send time.
_EXTEND_OBJECT_KEY = "$$_extend_object"

# Kept in sync with MAX_WORKFLOW_EMAIL_SENDERS in nodejs/src/cdp/schema/cyclotron.ts, the queue schema's rotation limit.
_QUEUED_ROTATION_LIMIT = 10

_HAS_EMAIL_STEP = Q(actions__contains=[{"type": "function_email"}]) | Q(
    actions__contains=[{"config": {"template_id": "template-email"}}]
)


@frozen
class WorkflowWithUnusableSenders:
    id: str
    name: str
    created_by_id: int | None
    steps: tuple[UnusableEmailStep, ...]

    @property
    def sender_ids(self) -> list[str | None]:
        ids = {sender.sender_id for step in self.steps for sender in step.senders}
        return sorted(ids, key=lambda sender_id: (sender_id is None, sender_id or ""))

    @property
    def has_step_without_sender(self) -> bool:
        return any(step.has_no_sender for step in self.steps)


def email_step_sender_ids(action: Mapping[str, Any]) -> list[str | None]:
    """The senders an email step sends from, as the go-live guard reads them. `None` marks a sender that can't load."""
    sender = _email_sender(action)
    # The send path picks from the rotation alone when one is set.
    rotation = sender.get("integrationIds")
    configured = rotation if isinstance(rotation, list) and rotation else [sender.get("integrationId")]
    return [_loadable_sender_id(_whole_number(value)) for value in configured if value not in (None, "")]


def _queued_sender_ids(action: Mapping[str, Any]) -> list[str | None] | None:
    """`None` when the stored step can't show whether it sends: it never runs the email template, or it gets its
    sender at send time."""
    if not _runs_email_template(action) or _sender_set_at_send(action):
        return None
    sender_ids = email_step_sender_ids(action)
    if not sender_ids:
        return []
    sender = _email_sender(action)
    rotation = sender.get("integrationIds", [])
    # The email template queues the stored sender unchanged, and the queue schema rejects every send unless
    # integrationId is a JSON number, integrationIds, when set, is a list of at most 10 JSON numbers, and email and
    # name, when set, are strings. The go-live guard leaves this rule out, so that a save does not refuse a sender it
    # does not change.
    if (
        not _is_json_number(sender.get("integrationId"))
        or not _is_queueable_rotation(rotation)
        or any(field in sender and not isinstance(sender[field], str) for field in ("email", "name"))
    ):
        sender_ids.append(None)
    return list(dict.fromkeys(sender_ids))


def _email_sender(action: Mapping[str, Any]) -> Mapping[str, Any]:
    if not _is_email_step(action):
        return {}
    inputs = _mapping(_mapping(action.get("config")).get("inputs"))
    return _mapping(_mapping(_mapping(inputs.get("email")).get("value")).get("from"))


def _sender_set_at_send(action: Mapping[str, Any]) -> bool:
    email = _mapping(_mapping(_mapping(action.get("config")).get("inputs")).get("email"))
    # Liquid renders the extend key as an ordinary field.
    if (email.get("templating") or "hog") != "hog":
        return False
    value = email.get("value")
    if _is_hog_template(value):
        return True
    value = _mapping(value)
    if "from" not in value:
        return _EXTEND_OBJECT_KEY in value
    sender = value.get("from")
    if _is_hog_template(sender):
        return True
    sender = _mapping(sender)
    rotation = sender.get("integrationIds")
    if any(
        _is_hog_template(field)
        for field in [sender.get("integrationId"), *(rotation if isinstance(rotation, list) else [rotation])]
    ):
        return True
    if _EXTEND_OBJECT_KEY not in sender:
        return False
    # Stored fields win over the merged object, so a stored sender field the queue refuses fails every send.
    if "integrationId" in sender and not _is_json_number(sender["integrationId"]):
        return False
    if "integrationIds" in sender and not _is_queueable_rotation(sender["integrationIds"]):
        return False
    return not {"integrationId", "integrationIds"} <= sender.keys()


def _is_hog_template(value: Any) -> bool:
    # A placeholder can render to any value, such as "{42}" to the number 42. A string without one stays a string.
    return isinstance(value, str) and "{" in value


def _is_queueable_rotation(rotation: Any) -> bool:
    return (
        isinstance(rotation, list)
        and len(rotation) <= _QUEUED_ROTATION_LIMIT
        and all(_is_json_number(value) for value in rotation)
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    # Stored workflow JSON is not validated, so any level can hold a list or a string instead of an object.
    return value if isinstance(value, Mapping) else {}


def _is_json_number(value: Any) -> bool:
    # Python counts True and False as integers, but they are JSON booleans.
    return isinstance(value, int | float) and not isinstance(value, bool)


def _whole_number(value: Any) -> Any:
    # JSON can carry an id as 42.0, which the send path reads as sender 42.
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _loadable_sender_id(value: Any) -> str | None:
    # The send path loads a sender only from a JSON number, so an id stored as text, such as "42", names none.
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else None


def unusable_email_steps(actions: list[dict[str, Any]], *, team_id: int) -> list[UnusableEmailStep]:
    """The email steps among `actions` with no sender, or with a sender that is deleted or whose domain isn't verified yet."""
    names_a_sender = any(email_step_sender_ids(action) for action in actions)
    verification = own_sender_verification(team_id) if names_a_sender else {}
    return _unusable_steps(actions, verification, email_step_sender_ids)


def live_workflows_with_unusable_senders(team_id: int) -> list[WorkflowWithUnusableSenders]:
    verification: Mapping[str, bool] | None = None
    workflows = []
    for flow in _live_email_workflows(team_id):
        if verification is None:
            verification = own_sender_verification(team_id)
        if steps := _unusable_steps(flow["actions"], verification, _queued_sender_ids):
            workflows.append(
                WorkflowWithUnusableSenders(
                    id=str(flow["id"]), name=flow["name"] or "", created_by_id=flow["created_by_id"], steps=tuple(steps)
                )
            )
    return workflows


def _live_email_workflows(team_id: int) -> Iterator[Mapping[str, Any]]:
    # Page by id first, so that the database checks the actions JSON of one page only, not of every live workflow.
    live = _live_workflows().filter(team_id=team_id).order_by("id")
    ids = list(live.values_list("id", flat=True)[:_WORKFLOW_PAGE_SIZE])
    while ids:
        yield from live.filter(_HAS_EMAIL_STEP, id__in=ids).values("id", "name", "actions", "created_by_id")
        ids = list(live.filter(id__gt=ids[-1]).values_list("id", flat=True)[:_WORKFLOW_PAGE_SIZE])


def notify_unusable_email_senders(queue_notice: Callable[[int, str], None]) -> None:
    """Queue a notice for each live workflow, in a project in the rollout, with an email sender that cannot send.

    `queue_notice` takes the project id and the workflow id. Projects outside the rollout get a log line listing
    those workflows instead.
    """
    held_back = undecided = failed = 0
    for team_id in _teams_with_live_email_workflows():
        try:
            outcome = _notify_team(team_id, queue_notice)
        except Exception as error:
            failed += 1
            sender_unusable_notice_failures_total.labels(step="project").inc()
            logger.exception("workflow_email_sender_unusable_team_failed", team_id=team_id)
            capture_exception(error, {"team_id": team_id})
            continue
        held_back += outcome.held_back
        undecided += outcome.undecided
    logger.info("workflow_email_sender_unusable_shadow", held_back=held_back, undecided=undecided, failed=failed)


@frozen
class _TeamOutcome:
    held_back: int = 0
    undecided: int = 0


def _notify_team(team_id: int, queue_notice: Callable[[int, str], None]) -> _TeamOutcome:
    workflows = live_workflows_with_unusable_senders(team_id)
    if not workflows:
        return _TeamOutcome()
    rolled_out = _rolled_out(team_id)
    if rolled_out is None:
        return _TeamOutcome(undecided=len(workflows))
    if not rolled_out:
        logger.info(
            "workflow_email_sender_unusable_held_back",
            team_id=team_id,
            workflows=[
                {
                    "workflow_id": workflow.id,
                    "sender_ids": workflow.sender_ids,
                    "has_step_without_sender": workflow.has_step_without_sender,
                }
                for workflow in workflows
            ],
        )
        return _TeamOutcome(held_back=len(workflows))
    for workflow in workflows:
        _queue_sender_unusable_email(team_id, workflow.id, queue_notice)
    return _TeamOutcome()


def _unusable_steps(
    actions: Any,
    verification: Mapping[str, bool],
    read_sender_ids: Callable[[Mapping[str, Any]], list[str | None] | None],
) -> list[UnusableEmailStep]:
    steps = []
    for action in actions if isinstance(actions, list) else []:
        if not _is_email_step(action):
            continue
        sender_ids = read_sender_ids(action)
        if sender_ids is None:
            continue
        senders = tuple(
            UnusableEmailSender(sender_id=sender_id, unverified=sender_id in verification)
            for sender_id in sender_ids
            if sender_id is None or not verification.get(sender_id)
        )
        if senders or not sender_ids:
            steps.append(
                UnusableEmailStep(
                    id=str(action.get("id") or ""), name=str(action.get("name") or "Email"), senders=senders
                )
            )
    return steps


def _is_email_step(action: Any) -> bool:
    if not isinstance(action, Mapping):
        return False
    return (
        action.get("type") == "function_email" or _mapping(action.get("config")).get("template_id") == "template-email"
    )


def _runs_email_template(action: Mapping[str, Any]) -> bool:
    # The worker runs a step's template only for the function step types, so another step type keeps a leftover
    # template_id without sending. The go-live guard reads those steps too, as it does on master.
    return action.get("type") in _FUNCTION_STEP_TYPES


def _teams_with_live_email_workflows() -> Iterator[int]:
    after_team_id = 0
    while page := list(
        _live_with_email_steps()
        .filter(team_id__gt=after_team_id)
        .order_by("team_id")
        .values_list("team_id", flat=True)
        .distinct()[:_PAGE_SIZE]
    ):
        yield from page
        after_team_id = page[-1]


def _live_with_email_steps() -> QuerySet[HogFlow]:
    return _live_workflows().filter(_HAS_EMAIL_STEP)


def _live_workflows() -> QuerySet[HogFlow]:
    # A code email key stores no sender, because each send names its own.
    return HogFlow.objects.filter(status=HogFlow.State.ACTIVE).exclude(
        origin_product=HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS
    )


def _rolled_out(team_id: int) -> bool | None:
    team = Team.objects.only("uuid", "organization_id").get(id=team_id)
    organization_id = str(team.organization_id)
    return posthoganalytics.feature_enabled(
        SENDER_UNUSABLE_NOTICE_FLAG,
        str(team.uuid),
        # The app registers a project group under its uuid, as posthog.utils.flag_identity does.
        groups={"organization": organization_id, "project": str(team.uuid)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": team_id, "uuid": str(team.uuid)}},
        send_feature_flag_events=False,
    )


def _queue_sender_unusable_email(team_id: int, workflow_id: str, queue_notice: Callable[[int, str], None]) -> None:
    try:
        queue_notice(team_id, workflow_id)
    except Exception as error:
        sender_unusable_notice_failures_total.labels(step="dispatch").inc()
        logger.exception("workflow_email_sender_unusable_dispatch_failed", team_id=team_id, workflow_id=workflow_id)
        capture_exception(error, {"team_id": team_id, "workflow_id": workflow_id})


def send_unusable_email_sender_notice(team_id: int, workflow_id: str) -> None:
    """Email about one queued workflow, while its project is in the rollout and the workflow is live and cannot send."""
    # The notice waits in a queue after the scan, so a sender fix, an archive, or a rollout switch-off can land first.
    if _rolled_out(team_id) is not True:
        return
    flow = (
        _live_with_email_steps()
        .filter(team_id=team_id, id=workflow_id)
        .values("id", "name", "actions", "created_by_id")
        .first()
    )
    steps = _unusable_steps(flow["actions"], own_sender_verification(team_id), _queued_sender_ids) if flow else []
    if not flow or not steps:
        return
    workflow = WorkflowWithUnusableSenders(
        id=str(flow["id"]), name=flow["name"] or "", created_by_id=flow["created_by_id"], steps=tuple(steps)
    )
    send_workflow_email_sender_unusable(
        team_id=team_id,
        hog_flow_id=workflow.id,
        hog_flow_name=workflow.name,
        created_by_id=workflow.created_by_id,
        steps=[
            {
                "id": step.id,
                "name": step.name,
                "no_sender": step.has_no_sender,
                "missing": any(not sender.unverified for sender in step.senders),
                "unverified": any(sender.unverified for sender in step.senders),
            }
            for step in workflow.steps
        ],
        sender_ids=workflow.sender_ids,
    )
