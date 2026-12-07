from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

from rest_framework.exceptions import ValidationError

from . import context, tasks
from .common import lookup, record
from .inbox import compact_chat_events, conversation_event

BLOCKED = "The follow-up rule blocks goal research."
PROPOSAL_BUTTONS = "Use the Approve or Decline button on the proposal in chat."
MULTIPLE_PROPOSALS = f"More than one proposal is open. {PROPOSAL_BUTTONS}"
PROPOSAL_QUESTION = "Should I start this task?"
PROPOSAL_REPOSITORY_QUESTION = "Which repository should I use?"
MAX_FOLLOWUPS = 2


def rule_blocked(state: dict) -> bool:
    verdict, _ = tasks.decide(state["topic"]["rules"], {"kind": "start-follow-up"})
    return verdict == "Deny"


def open_proposals(state: dict) -> list[dict]:
    return [
        proposal
        for proposal in state.get("goal_proposals", {}).values()
        if proposal.get("kind") == "change_product" and proposal["status"] == "open"
    ]


def has_report_basis(state: dict, proposal: dict) -> bool:
    return proposal.get("basis_kind") == "report" and any(
        row["id"] == proposal["trigger_id"]
        and row.get("report_reaction", {}).get("status") == "finished"
        and (row.get("report_sources") or {}).get("external", {}).get("id") == proposal.get("basis_id")
        for row in state["threads"]
    )


def proposal_posted_at(state: dict, proposal: dict) -> datetime | None:
    thread = next((row for row in state["threads"] if row["id"] == proposal["trigger_id"]), None)
    return datetime.fromisoformat(thread["created_at"]) if thread else None


def first_person_message_after(state: dict, posted_at: datetime) -> str | None:
    for thread in state["threads"]:
        if thread["key"] == thread["id"] and thread["messages"]:
            message = thread["messages"][0]
            if (
                message["id"] == thread["id"]
                and message["producer"] == "User"
                and datetime.fromisoformat(message["at"]) > posted_at
            ):
                return message["id"]
    return None


def finding_text(finding: dict) -> str:
    text = finding["finding"]
    if cause := finding.get("cause"):
        text += f"\n\nScout’s explanation: {cause}"
    if uncertainty := finding.get("not_proven"):
        text += f"\n\nNot proven: {uncertainty}"
    if reason := finding.get("route_reason"):
        text += f"\n\n{reason}"
    return text


def publish_proposal(state: dict, proposal: dict, text: str, now: str) -> None:
    question = PROPOSAL_QUESTION if proposal.get("where") else PROPOSAL_REPOSITORY_QUESTION
    state.setdefault("goal_proposals", {})[proposal["id"]] = proposal
    conversation_event(
        state,
        proposal["trigger_id"],
        "\n\n".join(line for line in (text, proposal["step"]) if line),
        now,
        needs_you={"reason": question, "suggestions": [{"GoalProposal": proposal["id"]}]},
    )


def publish(state: dict, finding: dict, proposal: dict | None, now: str) -> None:
    trigger_id = finding["trigger_id"]
    findings = state.setdefault("goal_findings", {})
    if trigger_id in findings:
        return
    findings[trigger_id] = finding
    text = finding_text(finding)
    if proposal:
        publish_proposal(state, proposal, text, now)
    elif finding.get("question_status") == "open":
        question = finding["idea"]["step"]
        conversation_event(
            state,
            trigger_id,
            "\n\n".join(line for line in (text, question) if line),
            now,
            needs_you={"reason": question, "suggestions": []},
        )
    elif finding.get("check_status") == "held":
        question = "Start this check?"
        conversation_event(
            state,
            trigger_id,
            "\n\n".join(line for line in (text, finding["idea"]["step"]) if line),
            now,
            needs_you={"reason": question, "suggestions": []},
        )
    else:
        conversation_event(state, trigger_id, text, now)
    state["pending_goal_research"] = [row for row in state["pending_goal_research"] if row["id"] != trigger_id]
    record(state, now, "Agent", {"Thread": trigger_id}, "Posted a goal finding.", [{"ThreadUpdated": trigger_id}])


def continue_research(
    state: dict, source: str, kind: str, result: str, now: str, *, answered: str | None = None
) -> bool:
    finding = state.get("goal_findings", {}).get(source)
    if not finding or finding.get("continuation_id") or not (seed := finding.get("research_seed")):
        return False
    goals = state["topic"]["goals"]
    goal = next((row for row in goals if row["id"] == seed["goal_id"]), None)
    if goal is None or goal["revision"] != seed["goal_revision"] or goal.get("episode") != seed["episode"]:
        return False
    round_number = seed.get("round", 0) + 1
    if round_number > MAX_FOLLOWUPS:
        conversation_event(
            state, str(uuid5(UUID(source), "research-limit")), f"Still unknown: {finding['not_proven']}", now
        )
        return False
    pending = state["pending_goal_research"]
    if any(
        row["goal_id"] == goal["id"] and row["status"] in {"pending", "submitted", "record_refused"} for row in pending
    ):
        finding["continuation_wait"] = {"kind": kind, "result": result[:800], "answered": answered}
        return False
    root = seed.get("root_trigger_id", source)
    next_id = str(uuid5(UUID(root), f"followup:{round_number}"))
    finding["continuation_id"] = next_id
    finding.pop("research_seed")
    finding.pop("continuation_wait", None)
    pending.append(
        {
            **seed,
            "id": next_id,
            "root_trigger_id": root,
            "round": round_number,
            "status": "pending",
            "followup": [
                *seed.get("followup", []),
                {
                    "kind": kind,
                    "result": result[:800],
                    "previous_question": finding["idea"]["step"],
                    **({"answered": answered} if answered else {}),
                },
            ],
        }
    )
    return True


def retry_continuations(state: dict, now: str) -> bool:
    changed = False
    goals = {goal["id"]: goal for goal in state["topic"]["goals"]}
    for source, finding in state.get("goal_findings", {}).items():
        if (waiting := finding.get("continuation_wait")) and (seed := finding.get("research_seed")):
            goal = goals.get(seed["goal_id"])
            if not goal or goal["revision"] != seed["goal_revision"] or goal.get("episode") != seed["episode"]:
                finding.pop("continuation_wait")
                changed = True
            elif continue_research(
                state, source, waiting["kind"], waiting["result"], now, answered=waiting.get("answered")
            ):
                changed = True
    return changed


def followup_finding(state: dict, trigger_id: str, result: dict, now: str) -> None:
    original = state["goal_findings"].get(trigger_id)
    if not original:
        return
    finding = deepcopy(original)
    finding.update(
        trigger_id=str(uuid5(UUID(trigger_id), "followup-finding")),
        finding=result["conclusion"],
        research_result=result,
        evidence=[],
        cause="",
        not_proven="",
        idea=None,
        report_id=None,
    )
    for field in (
        "route_reason",
        "research_task_id",
        "question_status",
        "check_status",
        "check_reason",
        "research_seed",
        "details",
    ):
        finding.pop(field, None)
    publish(state, finding, None, now)


def apply(state: dict, command: dict[str, Any], now: str) -> bool:
    kind = command["kind"]
    if kind not in {"ApproveProposal", "DeclineProposal"}:
        return False

    proposal = state.get("goal_proposals", {}).get(command["proposal"])
    if proposal is None or proposal["status"] != "open":
        raise ValidationError("This proposal is closed.")
    thread = lookup(state["threads"], proposal["trigger_id"], "thread")
    if kind == "ApproveProposal":
        if rule_blocked(state):
            raise ValidationError(BLOCKED)
        if proposal.get("basis_kind") == "report":
            if not has_report_basis(state, proposal):
                raise ValidationError("The supporting report is unavailable.")
        else:
            goal = lookup(state["topic"]["goals"], proposal["goal_id"], "goal")
            secondary_ids = {row["id"] for row in state["topic"]["goals"] if row["role"] == "secondary"}
            if goal["revision"] != proposal["goal_revision"] or secondary_ids != set(proposal["secondary_effects"]):
                raise ValidationError("The goals changed. Ask me to check them again.")
        if not (proposal.get("where") or "").startswith("repository:") or not proposal.get("brief"):
            raise ValidationError("Choose a linked repository before approving this change.")
        task = tasks.new_task(proposal["id"], proposal["step"][:255], "User", None, now)
        task.update(
            instructions=f"{proposal['step']}\n\nRepository: {proposal['where'].removeprefix('repository:')}\n\n{proposal['brief']}",
            proposal_id=proposal["id"],
        )
        tasks.insert_task(state, task, now)
        proposal.update(status="approved", task_id=task["id"])
        thread["outcomes"].append({"Task": task["id"]})
    else:
        proposal["status"] = "declined"
    thread.update(state="Handled", updated_at=now, review_version=thread["review_version"] + 1)
    compact_chat_events(state)
    record(
        state,
        now,
        "User",
        {"Thread": thread["id"]},
        "Approved the proposal." if kind == "ApproveProposal" else "Declined the proposal.",
        [{"ThreadUpdated": thread["id"]}],
    )
    return True


def record_implementation(state: dict, proposal_id: str, result: dict, run_id: UUID, now: str) -> None:
    proposal = state["goal_proposals"][proposal_id]
    outcome = result["outcome"]
    proposal["build_result"] = result
    event = str(uuid5(run_id, "implementation-result"))
    proposal.update(result_thread=event, result_run_id=str(run_id))
    if outcome == "change_ready":
        proposal["status"] = "ready"
        line = f"The change is ready for review. [Open pull request]({result['pr_url']})."
    elif outcome == "no_change":
        line = f"No change was made. {result['reason']}"
    elif outcome == "blocked":
        line = f"The change could not be finished. {result['reason']}"
    else:
        line = f"The change is incomplete. {result['reason']}"
    thread = next((row for row in state["threads"] if row["id"] == event), None)
    if thread is None:
        conversation_event(state, event, line, now)
    else:
        thread.update(summary=line, subject=line, updated_at=now)
        thread["outcomes"][0]["Reply"]["text"] = line


def confirm_live(state: dict, proposal: dict, now: str) -> None:
    proposal.update(status="completed", completed_at=now, live_at=now, outcome_fact_id=proposal["id"])
    report_based = proposal.get("basis_kind") == "report"
    context.add_fact(
        state,
        {
            "id": proposal["id"],
            "text": f"Confirmed this change is live: {proposal['step']}",
            "provenance": {
                "author": "You",
                "via": "report" if report_based else "goal research",
                "at": now,
                "thread": proposal["result_thread"],
                "source": {"url": proposal["build_result"]["pr_url"], "label": "Pull request"},
            },
            "superseded_by": None,
        },
        now,
    )
    if report_based:
        return
    if proposal.get("effect") == "adds_data":
        conversation_event(
            state,
            str(uuid5(UUID(proposal["id"]), "new-data-live")),
            "I’ll use the new data at the next check.",
            now,
        )
    elif goal := next(
        (
            row
            for row in state["topic"]["goals"]
            if row["id"] == proposal["goal_id"] and row["revision"] == proposal["goal_revision"]
        ),
        None,
    ):
        cadence = {"day": "daily", "week": "weekly", "month": "monthly"}[goal["rhythm"]["period"]]
        conversation_event(
            state,
            str(uuid5(UUID(proposal["id"]), "measure-next-check")),
            f"I'll measure the result at the next {cadence} check.",
            now,
            system=True,
        )
