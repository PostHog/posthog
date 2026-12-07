from datetime import datetime
from json import JSONDecodeError, dumps, loads
from math import isfinite
from typing import Any
from urllib.parse import urlparse

import yaml
import structlog

from products.hogs.backend.goal_findings import describe_evidence, fmt_value
from products.hogs.backend.goal_queries import (
    measurement_population,
    render_measurement_population,
    research_comparison,
    research_comparison_order,
    source_for,
)
from products.hogs.backend.models import Topic
from products.hogs.backend.topic_domain.threads import threads_by_id
from products.product_analytics.backend.facade.api import viewable_saved_queries
from products.tasks.backend.facade.api import get_task_run, read_task_run_log_tail

logger = structlog.get_logger(__name__)
RECENT_PROPOSALS = 4
RECENT_QUESTIONS = 6
LEGACY_MEASUREMENT_LOG_BYTES = 1024 * 1024


def measurement_summary(goal: dict, proposal: dict, comparison: dict) -> str:
    before, after = (comparison.get(key, {}).get("value") for key in ("before", "after"))
    if not all(type(value) in (float, int) and isfinite(value) for value in (before, after)):
        return ""
    unit = "ratio" if (goal.get("trend") or {}).get("unit") == "percent" else "count"
    text = (
        f"Overall it stayed at {fmt_value(after, unit)}."
        if before == after
        else f"Overall it moved from {fmt_value(before, unit)} to {fmt_value(after, unit)}."
    )
    normal = proposal.get("normal_range")
    if not normal and (baseline := goal.get("baseline")):
        normal = [baseline["center"] - baseline["band"], baseline["center"] + baseline["band"]]
    original = proposal.get("comparison", {}).get("before", {}).get("value")
    if (
        normal
        and original is not None
        and before < normal[0] <= original <= normal[1]
        and normal[0] <= after <= normal[1]
    ):
        text += " That is back to the level before the drop."
    return text


def _logged_comparison(topic: Topic, goal_id: str, finding: dict) -> dict:
    key = finding["trigger_id"]
    row = topic.state.get("goal_scout_runs", {}).get(key, {})
    if (
        row.get("state") != "accepted"
        or not row.get("task_run_id")
        or row.get("scout_run_id") != finding.get("scout_run_id")
    ):
        return {}
    try:
        run = get_task_run(row["task_run_id"], topic.team_id)
        if not run:
            return {}
        log = read_task_run_log_tail(run.id, run.task_id, topic.team_id, max_bytes=LEGACY_MEASUREMENT_LOG_BYTES) or ""
    except Exception:
        logger.exception("hogs_measurement_log_unavailable", topic_id=str(topic.pk), trigger_id=key)
        return {}
    calls = set()
    for line in log.splitlines():
        try:
            update = loads(line)["notification"]["params"]["update"]
            command = (update.get("rawInput") or {}).get("command", "")
            if isinstance(command, str) and command.startswith("call skill-get "):
                if loads(command.removeprefix("call skill-get ")).get("skill_name") == row.get("skill_name"):
                    calls.add(update.get("toolCallId"))
            if update.get("toolCallId") not in calls or update.get("status") != "completed":
                continue
            for entry in update["rawOutput"]["content"]:
                skill = yaml.safe_load(entry["text"])
                if not isinstance(skill, dict) or skill.get("name") != row.get("skill_name"):
                    continue
                body = skill["body"].split("<goal_dossier>\n", 1)[1].split("\n</goal_dossier>", 1)[0]
                dossier = loads(body)
                if dossier["trigger_id"] == key and dossier["mode"] == "measure" and dossier["goal"]["id"] == goal_id:
                    comparison = {name: dossier["comparison"][name] for name in ("before", "after")}
                    if all(isinstance(value, dict) for value in comparison.values()):
                        return comparison
        except (AttributeError, IndexError, JSONDecodeError, KeyError, TypeError, yaml.YAMLError):
            continue
    return {}


def _at(value: str | None) -> float:
    return datetime.fromisoformat(value).timestamp() if value else 0


def goal_status(topic: Topic) -> list[dict[str, Any]]:
    state = topic.state
    findings = state.get("goal_findings", {})
    threads = threads_by_id(state, allow_missing=True)
    facts = {row["id"]: row["text"] for row in state.get("topic", {}).get("facts", [])}
    result = []
    for goal in state.get("topic", {}).get("goals", []):
        check = goal.get("trend")
        check_at = _at(check.get("checked_at")) if check else 0
        findings_by_goal = {
            key: row
            for key, row in findings.items()
            if row.get("goal_id") == goal["id"] and row.get("goal_revision") == goal["revision"]
        }
        proposals = [
            row
            for row in state.get("goal_proposals", {}).values()
            if row.get("goal_id") == goal["id"] and row.get("goal_revision") == goal["revision"]
        ]
        latest_proposals = sorted(
            proposals,
            key=lambda row: _at(row.get("live_at") or threads.get(row["trigger_id"], {}).get("created_at")),
            reverse=True,
        )[:RECENT_PROPOSALS]
        measures = []
        for proposal in proposals:
            if finding := findings_by_goal.get(proposal.get("measure_trigger")):
                key = finding["trigger_id"]
                at = finding.get("measured_at") or threads.get(key, {}).get("created_at")
                at = at or state.get("goal_scout_runs", {}).get(key, {}).get("closed_at")
                measures.append((_at(at), at, proposal, finding))
        latest = None
        measure_at = 0.0
        if measures:
            measure_at, at, proposal, finding = max(measures, key=lambda row: row[0])
            if proposal not in latest_proposals:
                latest_proposals[-1:] = [proposal]
            comparison = finding.get("measurement_comparison") or _logged_comparison(topic, goal["id"], finding)
            segment = describe_evidence(
                finding.get("evidence", []), recorded_events=finding.get("recorded_events", False)
            )
            overall = finding.get("measurement_summary") or measurement_summary(goal, proposal, comparison)
            latest = {
                "at": at,
                "comparison": comparison or None,
                "text": " ".join(line for line in (segment, overall) if line),
                "supersedes_finding": proposal["trigger_id"],
                "proposal_id": proposal["id"],
            }
        related = set(findings_by_goal)
        for row in findings_by_goal.values():
            if task_id := row.get("research_task_id"):
                related.add(task_id)
        for row in proposals:
            related.update(value for key in ("id", "task_id", "result_thread") if (value := row.get(key)))
        questions = [
            {"question": need["question"][:200], "status": need["status"]}
            for thread in reversed(threads.values())
            if (need := thread.get("need")) and (thread["id"] in related or need["source"] in related)
        ]
        questions.sort(key=lambda question: question["status"] != "open")
        result.append(
            {
                "goal": goal["text"],
                "insight": (goal.get("insight") or {}).get("name"),
                "last_check": check,
                "last_measurement": latest,
                "current": "measurement" if latest and measure_at >= check_at else "check",
                "proposals": [
                    {
                        "id": proposal["id"],
                        "step": proposal["step"],
                        "status": "live"
                        if proposal["status"] == "completed" and proposal.get("live_at")
                        else proposal["status"],
                        "live_at": proposal.get("live_at"),
                        "pr_url": (proposal.get("build_result") or {}).get("pr_url"),
                        "outcome_fact": facts.get(proposal.get("outcome_fact_id")),
                    }
                    for proposal in latest_proposals
                ],
                "questions": questions[:RECENT_QUESTIONS],
            }
        )
    return result


def goal_status_reply(status: list[dict], *, open_questions: int) -> str:
    lines = []
    for row in status:
        proposal = next((p for p in row["proposals"] if p["status"] == "live"), None)
        measure = row["last_measurement"]
        if row["current"] == "measurement" and measure:
            text = measure["text"] or "The latest measurement is in chat."
            proposal = next((p for p in row["proposals"] if p["id"] == measure["proposal_id"]), proposal)
        elif (check := row["last_check"]) and check.get("value") is not None:
            unit = "ratio" if check["unit"] == "percent" else "count"
            text = f"The last check recorded {fmt_value(check['value'], unit)}."
        else:
            text = "I'm waiting for a complete check."
        lines.append(f"**{row['insight'] or row['goal']}:** {text}")
        if proposal and proposal["status"] == "live":
            url = urlparse(proposal["pr_url"] or "")
            link = f" [Pull request]({url.geturl()})." if url.scheme == "https" and url.hostname == "github.com" else ""
            lines.append(f"You marked the change as live.{link}")
    if open_questions == 1:
        lines.append("One question is waiting for you above.")
    elif open_questions:
        lines.append(f"{open_questions} questions are waiting for you above.")
    elif lines:
        lines.append("There are no open goal questions.")
    return "\n\n".join(lines)


def _comparison_for_goal(goal: dict, triggers: list[dict]) -> dict:
    accepted = goal.get("research_comparison")
    candidates = [accepted] if accepted and accepted["goal_revision"] == goal["revision"] else []
    candidates.extend(
        research_comparison(trigger)
        for trigger in triggers
        if trigger["goal_id"] == goal["id"] and trigger["goal_revision"] == goal["revision"]
    )
    if candidates:
        return max(candidates, key=research_comparison_order)
    trend = goal.get("trend") or {}
    representative = (goal.get("baseline") or {}).get("representative")
    if representative and trend.get("window") and trend.get("value") is not None:
        return {"comparison": {"before": representative, "after": {**trend["window"], "value": trend["value"]}}}
    return {}


def goal_number_context(topic: Topic) -> str:
    state = topic.state
    goals = state.get("topic", {}).get("goals", [])
    if not goals:
        return ""
    saved = {
        row.short_id: row.query
        for row in viewable_saved_queries(
            team=topic.team, user=topic.owner, short_ids={goal["insight"]["short_id"] for goal in goals}
        )
        if row.query
    }
    triggers = [
        *state.get("pending_goal_research", []),
        *(row["research_seed"] for row in state.get("goal_findings", {}).values() if row.get("research_seed")),
    ]
    lines = []
    for goal in goals:
        insight = goal["insight"]
        if (query := saved.get(insight["short_id"])) is None:
            continue
        data = _comparison_for_goal(goal, triggers)
        population = data.get("population") or measurement_population(source_for(query), topic.team)
        scope = render_measurement_population(population, data.get("comparison"))
        lines.append(
            f"Goal and insight: {dumps({'goal': goal['text'], 'insight': insight}, ensure_ascii=False)}\n{scope}"
        )
        if comparison := data.get("comparison"):
            lines.append(
                "Server comparison totals and segments: "
                + dumps(
                    {
                        "before": comparison["before"],
                        "after": comparison["after"],
                        "segments": data.get("segments", []),
                        "event_property_keys": data.get("event_property_keys", {}),
                        "unit": (goal.get("trend") or {}).get("unit"),
                        "recorded_events": data.get("recorded_events"),
                    },
                    ensure_ascii=False,
                )
            )
    if not lines:
        return ""
    return (
        "Saved insight populations and measured goal rows from the server follow. "
        "For a question about a goal number, answer from these rows first. "
        "If the rows answer the question, do not run another query. "
        "If you need new data, use the saved insight query or apply its series, aggregation, property and test-account "
        "filters. Use the exact comparison windows in its time zone to verify a reported number. "
        "If the person asks for a different period, keep the same filters and say which dates you used. "
        "If a new result differs, explain what differs without overruling the saved finding.\n"
        + "\n".join(lines)
        + "\n\n"
    )
