from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from json import dumps
from typing import Any
from uuid import UUID, uuid5

from .commands import timestamp
from .common import split_question
from .context import build_repository_keys, github_repository_keys
from .research import PROPOSAL_QUESTION, first_person_message_after, has_report_basis
from .rules import POSTHOG_ACCESS_PREFIX, POSTHOG_WRITE_AREAS, REPOSITORY_SCOPE, permission_choice, permission_overrides
from .threads import all_threads, conversation_event, find_thread, has_threads, threads_by_id

RUN_STOPPED = "the run stopped"
BUTTONS = "Use the options on the card in chat."
PRIMARY_NEED_KINDS = {"approval", "proposal", "review", "goal_check"}
ALWAYS_HINT = (
    "Approves this task and lets me start future follow-ups without asking. You can change this under Permissions."
)


def option(name: str, label: str, input_type: str | None = None, *, person_only: bool = True) -> dict:
    return {"id": name, "label": label, "input": input_type, "person_only": person_only}


def _connector_choice(connector: dict) -> tuple[str, list[dict]]:
    name = connector["name"]
    mode = connector.get("mode", "connect")
    if mode == "grant":
        use = "watches" if connector["agent"] == "scout" else "routines"
        return (
            f"Can my {use} use {name} when you are away? They can read what you can read there. "
            "The project can see the results.",
            [
                {
                    **option("grant", "Allow background access"),
                    "mcp_grant": {
                        "gateway_server_id": connector["gateway_server_id"],
                        "agent": connector["agent"],
                    },
                },
                option("leave", "Not now"),
            ],
        )
    if mode == "select":
        return f"Can I use your {name} connection here?", [
            option("continue", "Use this connection"),
            option("leave", "Not now"),
        ]
    return (
        f"Connect {name}?",
        [
            {**option("connect", "Connect"), "href": connector["href"]},
            option("continue", "Continue after connecting"),
            option("leave", "Not now"),
        ],
    )


def week(now: datetime) -> str:
    now = now.astimezone(UTC)
    return (now.date() - timedelta(days=now.weekday())).isoformat()


def hold_for_budget(state: dict, resource: str, source: str, now: datetime) -> None:
    state["budget_wait"] = {
        "resource": resource,
        "source": source,
        "week": week(now),
        "limit": state["topic"].get("budget", {}).get("weekly_usd"),
    }


def budget_current(state: dict, now: datetime) -> bool:
    blocked = state.get("budget_wait")
    return bool(
        blocked
        and blocked["week"] == week(now)
        and blocked["limit"] == state["topic"].get("budget", {}).get("weekly_usd")
        and (
            blocked["resource"] != "task"
            or any(
                t["id"] == blocked["source"] and t["column"] == "NeedsYou" and t.get("budget_blocked")
                for t in state["tasks"]
            )
        )
    )


def _style_options(kind: str, options: tuple[dict, ...] | list[dict]) -> list[dict]:
    styled = []
    for index, choice in enumerate(options):
        if kind == "approval" and choice["id"] == "always":
            styled.append({**choice, "emphasis": "quiet", "hint": ALWAYS_HINT})
        else:
            emphasis = "primary" if index == 0 and kind in PRIMARY_NEED_KINDS else "default"
            styled.append({**choice, "emphasis": emphasis})
    return styled


def _spec(
    resource: str, source: str, version: str, kind: str, question: str, *options: dict, details: str = ""
) -> dict:
    if kind in {"question", "goal_question"}:
        question, details = split_question(question, details)
    return {
        "resource": resource,
        "source": source,
        "version": version,
        "kind": kind,
        "question": question,
        **({"details": details} if details else {}),
        "options": _style_options(kind, options),
    }


def _posthog_access_need(resource: str, source: str, request: dict) -> dict:
    label = POSTHOG_WRITE_AREAS[request["area"]][0].lower()
    return {
        **_spec(
            resource,
            source,
            request["id"],
            "approval",
            f"Can I make changes to {label}?",
            option("allow_once", "Allow once"),
            option("allow", "Always allow"),
            option("deny", "Deny"),
        ),
        "area": request["area"],
    }


def _task_need(task: dict) -> dict | None:
    if task["column"] != "NeedsYou" or task.get("budget_blocked"):
        return None
    item, version = task["id"], task["updated_at"]
    title = task["title"]
    if request := task.get("posthog_access_request"):
        return _posthog_access_need("posthog_task", item, request)
    if task.get("review_before_start"):
        return _spec(
            "task",
            item,
            version,
            "approval",
            f"Start “{title}”?",
            option("approve", "Approve"),
            option("always", "Always allow follow-ups"),
            option("decline", "Decline"),
        )
    if task.get("input_question") and not task.get("queued_answer"):
        if repository := task.get("repository_request"):
            return {
                **_spec(
                    "task",
                    item,
                    version,
                    "repository",
                    f"Link {repository} to continue “{title}”?",
                    option("link", "Allow this repository"),
                    option("leave", "Not now"),
                ),
                "repository": repository.casefold(),
            }
        if connector := task.get("connector_request"):
            question, choices = _connector_choice(connector)
            return _spec(
                "task",
                item,
                version,
                "connector",
                question,
                *choices,
            )
        return _spec(
            "task",
            item,
            version,
            "question",
            task["input_question"],
            option("answer", "Reply", "text", person_only=False),
            option("leave", "Skip question"),
            details=task.get("input_question_details", ""),
        )
    if task.get("action") or task.get("draft") or task.get("assignment") == "Human":
        edit = (
            [{**option("edit", "Edit and approve", "draft"), "default_text": task["draft"]}]
            if task.get("draft")
            else []
        )
        return _spec(
            "task",
            item,
            version,
            "review",
            f"Review “{title}”.\n\n{task['draft']}" if task.get("draft") else f"Review “{title}”.",
            option("approve", "Approve"),
            *edit,
            option("send_back", "Send back", "note"),
            option("leave", "Close task"),
        )
    if task.get("run_failed"):
        failure = task["run_failed"]
        exhausted = task.get("start_retry_exhausted")
        return _spec(
            "task",
            item,
            version,
            "model" if failure == "model" else "retry",
            task.get("result") or f"Try “{title}” again?",
            *_retry_options(failure == "model", not exhausted),
        )
    return None


def _retry_options(model: bool, allowed: bool) -> list[dict]:
    if not allowed:
        return [option("leave", "Dismiss")]
    return [
        option("retry", "Choose a model and retry" if model else "Retry", "model" if model else None),
        option("leave", "Don’t retry"),
    ]


def _suggestion_label(suggestion: str | dict) -> str:
    if isinstance(suggestion, str):
        return {"AnswerInChat": "Answer in chat", "Investigate": "Investigate", "Leave": "Not now"}.get(
            suggestion, "Choose this option"
        )
    kind, details = next(iter(suggestion.items()))
    if kind == "ChooseFileRevision":
        revision = details["candidate"] if details["use_candidate"] else details["current"]
        return f"Use revision {revision}"
    if kind == "ResolveFacts":
        return {
            "KeepChanged": "Keep the new fact",
            "KeepExisting": "Keep the existing fact",
            "KeepBoth": "Keep both",
            "KeepDependent": "Keep the remaining fact",
            "RetireDependent": "Retire the unsupported fact",
        }[details["resolution"]]
    return {
        "SortAgain": "Sort again",
        "DraftReply": "Draft a reply",
        "MakeTask": "Make a task",
        "AcceptEvidence": "Accept evidence",
        "LinkRepository": "Allow this repository",
    }[kind]


def _review(thread: dict) -> dict:
    status = thread["state"]
    return status.get("NeedsYou", {}) if isinstance(status, dict) else {}


def _repository(review: dict) -> str | None:
    return next(
        (
            choice["LinkRepository"]["repository"].casefold()
            for choice in review.get("suggestions", [])
            if isinstance(choice, dict) and "LinkRepository" in choice
        ),
        None,
    )


def _satisfied_repositories(state: dict) -> set[str]:
    if permission_overrides(state).get(REPOSITORY_SCOPE, {}).get("value") == "Ask":
        return {name.casefold() for name in build_repository_keys(state)}
    repositories = {name.casefold() for name in github_repository_keys(state)}
    for thread in all_threads(state):
        need = thread.get("need", {})
        if need.get("status") == "resolved" and need.get("resolution", {}).get("option") in {"choice_0", "link"}:
            if repository := need.get("repository"):
                repositories.add(repository)
    return repositories


def repository_request_exists(state: dict, repository: str) -> bool:
    key = repository.casefold()
    if key in _satisfied_repositories(state):
        return True
    if any(
        _repository(_review(thread)) == key
        for thread in all_threads(state)
        if thread["id"] not in state["archived_threads"]
    ):
        return True
    return any(
        (task.get("repository_request") or "").casefold() == key and task["column"] in {"InProgress", "NeedsYou"}
        for task in state["tasks"]
    )


def _inbox_need(thread: dict) -> dict | None:
    if thread["key"].startswith("chat-event:"):
        return None
    review = _review(thread)
    if not review or not review["suggestions"]:
        return None
    suggestions = review["suggestions"]
    repository = _repository(review)
    spec = _spec(
        "inbox",
        thread["id"],
        str(thread.get("review_version", 0)),
        "repository" if repository else "inbox",
        review["reason"],
        *(option(f"choice_{index}", _suggestion_label(choice)) for index, choice in enumerate(suggestions)),
    )
    return {**spec, "repository": repository} if repository else spec


def valid_proposal(state: dict, proposal: dict) -> bool:
    if proposal.get("kind") != "change_product" or not proposal.get("brief"):
        return False
    if proposal.get("basis_kind") == "report":
        return has_report_basis(state, proposal)
    goals = state["topic"]["goals"]
    goal = next((row for row in goals if row["id"] == proposal["goal_id"]), None)
    if goal is None or proposal["goal_revision"] != goal["revision"]:
        return False
    return set(proposal["secondary_effects"]) == {row["id"] for row in goals if row["role"] == "secondary"}


def _proposal_need(state: dict, proposal: dict) -> dict:
    repos = build_repository_keys(state)
    if (proposal.get("where") or "").removeprefix("repository:") in repos:
        question = PROPOSAL_QUESTION
        choices = [
            option("approve", "Approve"),
            option("decline", "Decline", person_only=False),
        ]
    else:
        question = "Which repository should I use for this change?" if repos else "Link a repository"
        choices = [
            *(option(f"repo:{repo}", f"Use {repo}") for repo in repos),
            option("link_repo", "Link a repository", "repository"),
            option("decline", "Decline", person_only=False),
        ]
    return {
        **_spec("proposal", proposal["id"], proposal["id"], "proposal", question, *choices),
        "event": proposal["trigger_id"],
    }


def _need_specs(state: dict, now: datetime) -> Iterator[dict]:
    for task in state["tasks"]:
        if need := _task_need(task):
            yield {**need, "review_version": task.get("review_version", 0)}
    for thread in all_threads(state):
        if thread["id"] in state["archived_threads"]:
            continue
        reaction = thread.get("report_reaction", {})
        if reaction.get("need") == "report_question":
            yield {
                **_spec(
                    "report_question",
                    thread["id"],
                    "1",
                    "question",
                    reaction["question"],
                    option("answer", "Reply", "text"),
                    option("leave", "Skip question"),
                    details=reaction.get("details", ""),
                ),
                "event": thread["id"],
            }
        elif reaction.get("need") == "report_check":
            yield {
                **_spec(
                    "report_check",
                    thread["id"],
                    "1",
                    "goal_check",
                    "Start this check?",
                    option("approve", "Start check"),
                    option("decline", "Not now"),
                    details=reaction["question"],
                ),
                "event": thread["id"],
            }
        if need := _inbox_need(thread):
            yield need
        if failure := thread.get("run_failed"):
            yield _spec(
                "chat",
                thread["id"],
                failure["run"],
                "model" if failure["model"] else "retry",
                failure["reason"],
                *_retry_options(failure["model"], failure.get("retry_allowed", True)),
            )
        if request := thread.get("posthog_access_request"):
            yield _posthog_access_need("posthog_chat", thread["id"], request)
        if connector := thread.get("connector_request"):
            question, choices = _connector_choice(connector)
            yield _spec(
                "connector",
                thread["id"],
                f"{connector.get('id', connector.get('template'))}:{connector.get('mode', 'connect')}",
                "connector",
                question,
                *choices,
            )
    for proposal in state.get("goal_proposals", {}).values():
        if proposal["status"] == "open" and valid_proposal(state, proposal):
            yield _proposal_need(state, proposal)
        if (result := proposal.get("build_result")) and proposal.get("result_thread"):
            event = proposal["result_thread"]
            if proposal["status"] == "ready":
                yield {
                    **_spec(
                        "implementation",
                        proposal["id"],
                        event,
                        "change_live",
                        "Is the new data available?"
                        if proposal.get("effect") == "adds_data" and proposal.get("basis_kind") != "report"
                        else "Is this change live?",
                        option(
                            "live",
                            "It is available"
                            if proposal.get("effect") == "adds_data" and proposal.get("basis_kind") != "report"
                            else "It is live",
                        ),
                        option("wait", "Not yet"),
                        option("close", "It will not ship"),
                    ),
                    "event": event,
                }
            elif (
                proposal["status"] == "approved"
                and result["outcome"] in ("no_change", "incomplete", "blocked")
                and any(task["id"] == proposal["task_id"] and task["column"] == "NeedsYou" for task in state["tasks"])
            ):
                yield {
                    **_spec(
                        "implementation",
                        proposal["id"],
                        event,
                        "change_retry",
                        "Try this change again?",
                        option("retry", "Retry"),
                        option("close", "Close"),
                    ),
                    "event": event,
                }
    revisions = {goal["id"]: goal["revision"] for goal in state["topic"]["goals"]}
    for finding in state.get("goal_findings", {}).values():
        if finding.get("question_status") == "open" and revisions.get(finding["goal_id"]) == finding["goal_revision"]:
            key = finding["trigger_id"]
            yield {
                **_spec(
                    "goal_question",
                    key,
                    key,
                    "goal_question",
                    finding["idea"]["step"],
                    option("answer", "Reply", "text", person_only=False),
                    option("leave", "Skip question"),
                ),
                "event": key,
            }
        elif finding.get("check_status") == "held" and revisions.get(finding["goal_id"]) == finding["goal_revision"]:
            key = finding["trigger_id"]
            yield {
                **_spec(
                    "goal_check",
                    key,
                    key,
                    "goal_check",
                    "Start this check?",
                    option("approve", "Start check"),
                    option("decline", "Not now"),
                ),
                "event": key,
            }
    for goal in state["topic"]["goals"]:
        if period := goal.get("suggested_rhythm"):
            label = {"day": "daily", "week": "weekly", "month": "monthly"}[period]
            yield _spec(
                "goal",
                goal["id"],
                f"{goal['revision']}:{period}",
                "rhythm",
                f"Check “{goal['text']}” {label}?",
                option("accept", f"Use {label} checks"),
                option("decline", "Keep current rhythm"),
            )
    for trigger in state.get("pending_goal_research", []):
        if trigger["status"] == "failed" or (trigger["status"] == "record_refused" and not trigger.get("retry_at")):
            yield _spec(
                "scout",
                trigger["id"],
                trigger.get("retry_at") or trigger["id"],
                "scout",
                trigger.get("reason") or "Goal research failed. Try again?",
                option("retry", "Retry"),
                option("leave", "Don’t retry"),
            )
    if budget_current(state, now):
        blocked = state["budget_wait"]
        yield _spec(
            "budget",
            blocked["source"],
            f"{blocked['week']}:{blocked['limit']}",
            "budget",
            "The weekly budget is used. Raise it or wait for the reset?",
            option("raise", "Raise budget", "amount"),
            option("wait", "Wait for the weekly reset"),
        )


def open_needs(state: dict) -> list[dict]:
    if state.get("archived") or state.get("deleted"):
        return []
    proposals = state.get("goal_proposals", {})
    items = [
        need
        for thread in all_threads(state, allow_missing=True)
        if (need := thread.get("need", {})).get("status") == "open"
        and (
            need["kind"] != "proposal"
            or _proposal_for_event(proposals, need["source"], need.get("event", thread["id"]))
        )
    ]
    if not any(item["kind"] == "repository" for item in items):
        return items
    repository_cards = {
        event_id
        for event_id, spec in _candidates_by_id(state, datetime.now(UTC)).items()
        if spec["kind"] == "repository"
    }
    return [item for item in items if item["kind"] != "repository" or item["id"] in repository_cards]


def request_queue(state: dict) -> list[dict]:
    items = sorted(
        open_needs(state),
        key=lambda need: (need.get("queue_position", 0), need.get("created_at", need["opened_at"])),
    )
    return [
        {**need, "opened_at": need.get("created_at", need["opened_at"]), "message_id": need["id"]} for need in items
    ]


def move_to_queue_end(state: dict, need: dict) -> None:
    position = state.get("request_queue_position", 0) + 1
    state["request_queue_position"] = position
    need["queue_position"] = position


def reply_context(state: dict) -> str:
    recent = sorted(state.get("tasks", []), key=lambda task: task["updated_at"], reverse=True)[:12]
    statuses = [{"title": task["title"], "status": task["column"]} for task in recent]
    status_text = (
        f"Task state for tool decisions only. Leave status to the task rows.\n{dumps(statuses)}\n\n" if statuses else ""
    )
    tasks = {task["id"]: task for task in state.get("tasks", [])}
    closed = []
    for thread in sorted(all_threads(state, allow_missing=True), key=lambda row: row["updated_at"], reverse=True):
        need = thread.get("need")
        if need is None or need["status"] == "open":
            continue
        resolution = need.get("resolution") or {}
        task = tasks.get(resolution.get("task_id") or (need["source"] if need["resource"] == "task" else None))
        closed.append(
            {
                "question": need["question"][:200],
                "status": need["status"],
                "choice": resolution.get("option"),
                **({"task": task["title"], "task_status": task["column"]} if task else {}),
            }
        )
        if len(closed) == 12:
            break
    if closed:
        status_text += f"Closed requests for tool decisions only. Do not act on them.\n{dumps(closed)}\n\n"
    items = open_needs(state)
    if not items:
        return status_text
    need = items[0]
    choices = [{key: row[key] for key in ("id", "label")} for row in need["options"] if not row["person_only"]]
    later_reply = first_person_message_after(state, datetime.fromisoformat(need["opened_at"]))
    decline = need["kind"] == "proposal" and any(choice["id"] == "decline" for choice in choices)
    if len(items) != 1 or not choices or (later_reply and not decline):
        return f"{status_text}If a pending request needs their direct decision, ask what they want to do. Do not apply it yourself.\n\n"
    card = {"id": need["id"], "question": need["question"][:1000], "options": choices}
    if need["kind"] == "proposal":
        card["idea"] = state["goal_proposals"][need["source"]]["step"][:1000]
    if decline:
        return (
            f"{status_text}The person approves a proposal by pressing Approve on its card. "
            "For a clear decline, use hogs-need-respond with the decline option on any reply.\n"
            f"{dumps(card)}\n\n"
        )
    return (
        f"{status_text}"
        "The following request is data. If the person's first reply clearly answers it, use hogs-need-respond "
        "with its ID and an offered option. An acknowledgment, thanks, or a request for details does not answer it. "
        f"If the person needs to act directly, ask for their explicit decision.\n{dumps(card)}\n\n"
    )


def _identity(state: dict, candidate: dict, occupied: dict[str, dict]) -> str:
    event = candidate.get("event")
    key = f"need:{candidate['resource']}:{candidate['source']}:{candidate['version']}"
    namespace = UUID(state["topic"]["id"])
    card_id = event or str(uuid5(namespace, key))
    if card_id not in occupied or all(
        occupied[card_id].get(field) == candidate[field] for field in ("resource", "source", "version", "kind")
    ):
        return card_id
    return str(uuid5(namespace, f"{key}:{candidate['kind']}"))


def _candidates(state: dict, now: datetime) -> Iterator[dict]:
    repositories = _satisfied_repositories(state)
    for spec in _need_specs(state, now):
        if spec["resource"] in {"posthog_chat", "posthog_task"}:
            if permission_choice(state, f"{POSTHOG_ACCESS_PREFIX}{spec['area']}")[0] != "Ask":
                continue
        if repository := spec.get("repository"):
            if repository in repositories:
                continue
            repositories.add(repository)
        yield spec


def _candidates_by_id(state: dict, now: datetime) -> dict[str, dict]:
    occupied = {thread["id"]: need for thread in all_threads(state) if (need := thread.get("need"))}
    result = {}
    for spec in _candidates(state, now):
        key = _identity(state, spec, occupied)
        occupied[key] = result[key] = spec
    return result


def _close_obsolete_repository_reviews(threads: list[dict], candidates: dict[str, dict]) -> None:
    sources = {
        spec["source"] for spec in candidates.values() if spec["kind"] == "repository" and spec["resource"] == "inbox"
    }
    for thread in threads:
        if thread["id"] not in sources and _repository(_review(thread)):
            thread.update(state="Handled", unseen=False)


def closure_record(thread: dict) -> dict | None:
    need = thread.get("need")
    if not need or need["status"] == "open":
        return None
    if record := need.get("closure"):
        return record
    if resolution := need.get("resolution"):
        return {
            "state": "answered",
            "reason": resolution["message"],
            "option": resolution["option"],
            "at": thread["updated_at"],
        }
    return {"state": "closed", "reason": "The original reason was not recorded.", "at": thread["updated_at"]}


def close(
    thread: dict, now: str, resolution: dict | None = None, *, state: str = "closed", reason: str | None = None
) -> None:
    need = thread["need"]
    line = resolution["message"] if resolution else reason
    if line is None:
        raise ValueError("Closing a request requires a reason.")
    reply = {"Reply": {"to": "User", "text": line, "at": now, "system": True}}
    if need["status"] == "closed" and resolution:
        thread["outcomes"][-1] = reply
    elif need["status"] == "open":
        thread["outcomes"].append(reply)
    updated = {**need, "status": "closed", "closure": {"state": state, "reason": line, "at": now}}
    if resolution:
        updated.update(
            status="resolved",
            resolution=resolution,
            closure={"state": "answered", "reason": line, "at": now, "option": resolution["option"]},
        )
    thread["need"] = updated
    thread.update(state="Handled", unseen=False, updated_at=now)


def close_stopped_access(state: dict, source: str, at: str, *, task: bool = False) -> None:
    resources = {"posthog_task", "task"} if task else {"posthog_chat", "connector", "inbox"}
    for thread in all_threads(state):
        need = thread.get("need", {})
        if (
            need.get("status") == "open"
            and need["source"] == source
            and need["resource"] in resources
            and (need["resource"].startswith("posthog_") or need["kind"] in {"connector", "repository"})
        ):
            close(thread, at, reason=RUN_STOPPED)


def _proposal_for_event(proposals: dict, proposal_id: str, event_id: str) -> bool:
    proposal = proposals.get(proposal_id, {})
    return proposal.get("kind") == "change_product" and proposal.get("trigger_id") == event_id


def _close_orphaned_proposals(state: dict, threads: list[dict], at: str | None = None) -> None:
    proposals = state.get("goal_proposals", {})
    for thread in threads:
        need = thread.get("need", {})
        if need.get("kind") == "proposal" and not _proposal_for_event(
            proposals, need["source"], need.get("event", thread["id"])
        ):
            if need["status"] == "open":
                close(thread, at or thread["updated_at"], reason="The proposal is no longer available.")
        disposition = thread["state"]
        if isinstance(disposition, dict) and any(
            isinstance(suggestion, dict)
            and "GoalProposal" in suggestion
            and not _proposal_for_event(proposals, suggestion["GoalProposal"], thread["id"])
            for suggestion in disposition.get("NeedsYou", {}).get("suggestions", [])
        ):
            thread.update(state="Handled", unseen=False)


def project_needs(state: dict, threads: list[dict], now: datetime) -> None:
    _close_orphaned_proposals(state, threads)
    candidates = (
        _candidates_by_id({**state, "threads": threads}, now)
        if any(thread.get("need", {}).get("status") == "open" for thread in threads)
        else {}
    )
    _close_obsolete_repository_reviews(threads, candidates)
    task_columns = {task["id"]: task["column"] for task in state.get("tasks", [])}
    for thread in threads:
        need = thread.get("need", {})
        if need.get("kind") == "repository" and need["status"] == "open" and thread["id"] not in candidates:
            close(thread, thread["updated_at"], reason=_obsolete_reason(state, need))
            continue
        if need.get("status") == "open" and (spec := candidates.get(thread["id"])):
            thread["need"] = {**need, **spec}
        elif need:
            if (resolution := need.get("resolution")) and (column := task_columns.get(resolution.get("task_id"))):
                need = {**need, "resolution": {**resolution, "task_column": column}}
            if record := closure_record(thread):
                need = {**need, "closure": record}
            thread["need"] = need


def _obsolete_reason(state: dict, need: dict) -> str:
    if state["archived"]:
        return "The Hog was archived."
    kind = need["kind"]
    if kind == "repository" and need.get("repository") in _satisfied_repositories(state):
        return "The repository is already available."
    return {
        "approval": "The task no longer needs approval.",
        "repository": "The repository request changed.",
        "connector": "The connection request changed.",
        "proposal": "The proposal is no longer open.",
        "question": "The work that raised this question changed.",
        "goal_question": "The goal check that raised this question changed.",
        "goal_check": "The proposed check is no longer available.",
        "review": "The task review changed.",
        "inbox": "The inbox decision changed.",
        "rhythm": "The suggested check schedule changed.",
        "scout": "The check is no longer waiting for a retry.",
        "budget": "Work is no longer waiting on this budget decision.",
        "retry": "The work is no longer waiting for a retry.",
        "model": "The work is no longer waiting for a model choice.",
        "change_live": "The change is no longer waiting for confirmation.",
        "change_retry": "The change is no longer waiting for a retry.",
    }[kind]


def sync_needs(state: dict[str, Any], now: datetime) -> None:
    if not has_threads(state) or not {"topic", "tasks", "archived_threads"} <= state.keys():
        return
    at = timestamp(now)
    _close_orphaned_proposals(state, all_threads(state), at)
    candidates = {} if state["deleted"] or state["archived"] else _candidates_by_id(state, now)
    _close_obsolete_repository_reviews(all_threads(state), candidates)
    threads = threads_by_id(state)
    for thread in threads.values():
        need = thread.get("need", {})
        if need.get("status") != "open" or thread["id"] in candidates:
            continue
        area = need.get("area")
        if not area and need["resource"] in {"posthog_chat", "posthog_task"}:
            anchor = (
                find_thread(state, need["source"])
                if need["resource"] == "posthog_chat"
                else next((row for row in state["tasks"] if row["id"] == need["source"]), None)
            )
            area = (anchor or {}).get("posthog_access_request", {}).get("area")
        choice = permission_choice(state, f"{POSTHOG_ACCESS_PREFIX}{area}")[0] if area else "Ask"
        if choice != "Ask":
            close(thread, at, state="covered", reason=f"{POSTHOG_WRITE_AREAS[area][0]}: {choice}")
        elif need["resource"] not in {"posthog_chat", "posthog_task"}:
            close(thread, at, reason=_obsolete_reason(state, need))
    for event_id, spec in candidates.items():
        thread = threads.get(event_id)
        if thread is not None and (current := thread.get("need")):
            if current["status"] == "open":
                current.setdefault("created_at", current["opened_at"])
                if {row["id"] for row in spec["options"]} - {row["id"] for row in current["options"]}:
                    current["opened_at"] = at
                current.update(**spec)
            continue
        if thread is None:
            thread = conversation_event(
                state, event_id, spec["question"], at, needs_you={"reason": spec["question"], "suggestions": []}
            )
        thread["need"] = {**spec, "id": event_id, "status": "open", "opened_at": at, "created_at": at}
        move_to_queue_end(state, thread["need"])
