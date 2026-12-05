#!/usr/bin/env python3
"""Send the Backend CI running-time events for a Depot CI run.

On GitHub Actions, PostHog/posthog-github-action sends `posthog-ci-running-time` and one
`posthog-ci-running-time-job` event per job. It reads the run from the Actions API by run id,
and GitHub has no run for a Depot run id. This script reads the workflow with
`depot ci workflow show` instead and sends the same events with the same property keys.
`workflow` and `runner` tell the two engines apart.
"""

import os
import re
import sys
import json
import math
import uuid
import datetime as dt
import subprocess
import http.client
import urllib.request
from collections import Counter
from collections.abc import Mapping
from typing import Any

JSONObject = dict[str, Any]

CAPTURE_URL = "https://us.i.posthog.com/i/v1/analytics/events"
SDK_INFO = "posthog-ci-depot-running-time/1.0"
EVENT = "posthog-ci-running-time"
DISTINCT_ID = "posthog-github-action"
RUNNER = "depot-ci"
REQUEST_TIMEOUT_SECONDS = 30
DEPOT_JOB_URL = re.compile(r"^(https://depot\.dev/orgs/([^/?]+)/workflows/([a-z0-9]+))")
# Depot's terminal job statuses in GitHub's conclusion vocabulary. `cancelled` and `skipped` already match.
CONCLUSION_BY_STATUS = {"finished": "success", "failed": "failure"}
# Depot posts one placeholder job per matrix that it expands from `fromJSON`. The placeholder runs nothing.
MATRIX_PLACEHOLDER_SUFFIX = ":_dynamicMatrix"
KNOWN_BOT_ACTORS = frozenset({"Copilot"})


def conclusion(status: str) -> str:
    return CONCLUSION_BY_STATUS.get(status, status)


def actor_type(actor: str) -> str:
    if not actor:
        return "unknown"
    if actor.endswith("[bot]") or actor in KNOWN_BOT_ACTORS:
        return "bot"
    return "human"


def seconds_between(started_at: str, finished_at: str) -> int:
    elapsed = dt.datetime.fromisoformat(finished_at) - dt.datetime.fromisoformat(started_at)
    return math.floor(elapsed.total_seconds())


def github_context(env: Mapping[str, str]) -> JSONObject:
    owner, _, repository = env["GITHUB_REPOSITORY"].partition("/")
    actor = env.get("GITHUB_ACTOR", "")
    run_number = env.get("GITHUB_RUN_NUMBER", "")
    return {
        "sha": env["GITHUB_SHA"],
        "ref": env["GITHUB_REF"],
        "workflow": env["GITHUB_WORKFLOW"],
        "runNumber": int(run_number) if run_number.isdigit() else None,
        "runId": int(env["GITHUB_RUN_ID"]),
        "repository": repository,
        "repositoryOwner": owner,
        "actor": actor,
        "actor_type": actor_type(actor),
        "eventName": env["GITHUB_EVENT_NAME"],
    }


def job_id(job: JSONObject) -> str:
    # A job key is `<workflow file>:<job id>`, with a `:matrix-NN` suffix on matrix cells.
    return job["job_key"].partition(":")[2]


def latest_attempt(job: JSONObject) -> JSONObject:
    # A retried job keeps its earlier attempts. The Actions API reports the latest attempt only.
    return max(job.get("attempts") or [job], key=lambda attempt: attempt.get("attempt", 0))


def job_events(jobs: list[JSONObject], context: JSONObject, groups: JSONObject) -> list[JSONObject]:
    events: list[JSONObject] = []
    for job in jobs:
        if job["job_key"].endswith(MATRIX_PLACEHOLDER_SUFFIX):
            continue
        latest = latest_attempt(job)
        finished_at = latest.get("finished_at")
        if not finished_at:
            continue
        # A skipped job never starts, and the Actions API reports it with a zero duration.
        started_at = latest.get("started_at") or finished_at
        events.append(
            {
                "event": f"{EVENT}-job",
                "properties": {
                    "name": job.get("job_display_name") or job["job_key"],
                    "duration_seconds": seconds_between(started_at, finished_at),
                    "conclusion": conclusion(job["status"]),
                    "started_at": started_at,
                    "completed_at": finished_at,
                    "runner": RUNNER,
                    **context,
                    "$groups": groups,
                },
            }
        )
    return events


def build_events(
    shown: JSONObject, workflow_url: str, status_job: str, env: Mapping[str, str], now: dt.datetime
) -> list[JSONObject]:
    context = github_context(env)
    group_key = f"{context['repositoryOwner']}/{context['repository']}/{context['runId']}"
    groups = {"workflow_run": group_key}
    jobs = shown.get("jobs") or []
    started_at = shown["workflow"]["started_at"]
    properties: JSONObject = {
        "duration_seconds": seconds_between(started_at, now.isoformat()),
        "url": workflow_url,
        "attempt": int(env["GITHUB_RUN_ATTEMPT"]),
        "started_at": started_at,
        "runner": RUNNER,
    }
    gate = next((job for job in jobs if job_id(job) == status_job), None)
    if gate is None:
        sys.stdout.write(f"::warning::Job '{status_job}' not found in the Depot workflow\n")
    else:
        properties["conclusion"] = conclusion(gate["status"])

    events = [{"event": EVENT, "properties": {**properties, **context, "$groups": groups}}]
    if "conclusion" in properties:
        events.append(
            {
                "event": "$groupidentify",
                "properties": {
                    "$group_type": "workflow_run",
                    "$group_key": group_key,
                    "$group_set": {"conclusion": properties["conclusion"]},
                },
                "distinct_id": f"$workflow_run_{group_key}",
                # Matches posthog-node 6, which the action uses.
                "options": {"process_person_profile": True},
            }
        )
    events.extend(job_events(jobs, context, groups))
    timestamp = now.isoformat(timespec="milliseconds")
    return [{"distinct_id": DISTINCT_ID, "timestamp": timestamp, **event} for event in events]


def capture_request(token: str, events: list[JSONObject], sent_at: dt.datetime) -> urllib.request.Request:
    sent_at_text = sent_at.isoformat(timespec="milliseconds")
    batch = [{**event, "uuid": str(uuid.uuid4())} for event in events]
    return urllib.request.Request(
        CAPTURE_URL,
        data=json.dumps({"created_at": sent_at_text, "batch": batch}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": SDK_INFO,
            "PostHog-Sdk-Info": SDK_INFO,
            "PostHog-Attempt": "1",
            "PostHog-Request-Id": str(uuid.uuid4()),
            "PostHog-Request-Timestamp": sent_at_text,
        },
        method="POST",
    )


REASON_CODE = re.compile(r"^[a-z0-9_]{1,80}$")


def not_stored(response_body: bytes, uuids: list[str]) -> Counter[str]:
    """Counts the sent events capture did not confirm, by result and reason. Capture answers with one result per event."""
    try:
        results = json.loads(response_body)["results"]
        outcomes = [results.get(event_uuid) for event_uuid in uuids]
    except (ValueError, KeyError, TypeError, AttributeError):
        return Counter({"unconfirmed (unreadable response)": len(uuids)})
    rejected: Counter[str] = Counter()
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            rejected["unconfirmed (no result for the event)"] += 1
        elif outcome.get("result") not in ("ok", "warning"):
            result = outcome.get("result") if outcome.get("result") in ("drop", "retry") else "unrecognized"
            details = outcome.get("details")
            rejected[
                f"{result} ({details if isinstance(details, str) and REASON_CODE.match(details) else 'no details'})"
            ] += 1
    return rejected


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to a redirect target on another host, so a redirect is a failed send.
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def send_batch(token: str, events: list[JSONObject]) -> Counter[str]:
    request = capture_request(token, events, dt.datetime.now(dt.UTC))
    uuids = [event["uuid"] for event in json.loads(request.data)["batch"]]  # type: ignore[arg-type]
    opener = urllib.request.build_opener(_NoRedirect)
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- the URL is the module constant above, not input
    with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        return not_stored(response.read(), uuids)


def main() -> int:
    env = os.environ
    match = DEPOT_JOB_URL.match(env.get("DEPOT_JOB_URL", ""))
    if not match:
        sys.stdout.write("::error::DEPOT_JOB_URL does not name a Depot workflow\n")
        return 1
    workflow_url, org, workflow_id = match.groups()
    shown = json.loads(
        subprocess.run(
            ["depot", "ci", "workflow", "show", workflow_id, "--org", org, "-o", "json"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    events = build_events(shown, workflow_url, env["STATUS_JOB"], env, dt.datetime.now(dt.UTC))
    failed = False
    for token_name in ("POSTHOG_API_TOKEN", "POSTHOG_DEVEX_PROJECT_API_TOKEN"):
        token = env.get(token_name)
        if not token:
            sys.stdout.write(f"::warning::{token_name} is not set, so its project gets no events\n")
            continue
        try:
            rejected = send_batch(token, events)
        except (OSError, http.client.HTTPException) as error:
            sys.stdout.write(f"::warning::Sending events with {token_name} failed: {error}\n")
            failed = True
            continue
        if rejected:
            summary = ", ".join(f"{reason} x{count}" for reason, count in sorted(rejected.items()))
            sys.stdout.write(
                f"::warning::Capture did not store {rejected.total()} of {len(events)} events sent with {token_name}: {summary}\n"
            )
            failed = True
            continue
        sys.stdout.write(f"Sent {len(events)} events with {token_name}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
