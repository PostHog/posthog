#!/usr/bin/env python3
"""Scrub person properties from every person that has them in a PostHog project.

Finds all persons carrying any of the given properties, then removes those properties.

Discovery runs one paginated JSONHas scan through the query API
(https://posthog.com/docs/api/queries), which matches a property key regardless of its
value - including null and empty values. On projects too large for that scan (the query
API rejects it with a resource-limit error), it falls back to one paginated `is_set` scan
per property through the persons API (https://posthog.com/docs/api/persons); that fallback
can miss persons whose only target properties hold null values.

Scrubbing happens either by:

  - events mode (fewest requests): sends `$delete_person_property` capture events
    with `$unset` through capture v1 - one event per person covers all matched
    properties, batched --batch-size events per request.
  - api mode: calls `POST /api/projects/:id/persons/:uuid/delete_property/` - one request
    per person covers all matched properties, but still one request per person, so prefer
    events mode for large scrubs.

Scrubbing is processed by the ingestion pipeline, so it is eventually consistent: persons
can keep showing the property for a short while after the script finishes.

--output NAME writes two files: NAME-findings.json (the affected-persons report, written once
discovery finishes) and NAME-log.txt (every line the operator sees on stderr, written as it
happens - a dry run, an aborted confirm, a completed scrub, or a crash mid-run all leave a
complete transcript up to that point).

Usage:
  export POSTHOG_PERSONAL_API_KEY=phx_...   # needs query:read and person:read (+ person:write for api mode)
  export POSTHOG_PROJECT_API_KEY=phc_...    # only needed for events mode
  python products/support/scripts/scrub_person_properties.py my_secret_prop other_prop \\
      --host eu --project-id 123 --mode events --dry-run

--host accepts a full instance URL or the PostHog Cloud region shorthands us/eu.

When a personal API key can't be created (e.g. an impersonated staff session), pass a
browser session instead: --session-id (env POSTHOG_SESSION_ID) with the value of the
`sessionid` cookie from devtools. The script fetches a CSRF token automatically, and
before running anything - reads included - requires typing the authenticated user's
email, so acting on behalf of an impersonated user is always a conscious choice.
"""

import os
import sys
import json
import uuid
import argparse
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional
from urllib.parse import urlencode

import requests
from lib.console import close_log_file, confirm, format_status_counts, log, printable, resolve_output_base, set_log_file
from lib.errors import PostHogScriptError
from lib.posthog_api import (
    build_session,
    hogql_string_literal,
    log_session_expiry,
    request_with_retries,
    resolve_host,
    run_hogql_query,
    send_capture_batch,
)

# api mode deletes the properties for one person per request (all matched properties in one $unset list);
# report a status-code histogram every this many so a long run shows steady progress.
API_REPORT_EVERY = 50


def iter_persons(
    session: requests.Session, host: str, project_id: str, property_filters: list[dict[str, Any]], page_size: int
) -> Iterator[dict[str, Any]]:
    """Page through the persons list API for the given property filters."""
    params = {"properties": json.dumps(property_filters), "limit": str(page_size)}
    url: Optional[str] = f"{host}/api/projects/{project_id}/persons/?{urlencode(params)}"
    page = 0
    while url:
        response = request_with_retries(session, "GET", url)
        if response.status_code != 200:
            raise PostHogScriptError(f"Persons query failed (HTTP {response.status_code}): {response.text[:500]}")
        data = response.json()
        page += 1
        log(f"  page {page}: {len(data['results'])} persons")
        yield from data["results"]
        url = data.get("next")


def make_record(uuid: str, distinct_ids: list[str], matched: list[str]) -> dict[str, Any]:
    return {"uuid": uuid, "distinct_ids": distinct_ids, "matched_properties": matched}


def find_affected_persons_hogql(
    session: requests.Session, host: str, project_id: str, properties: list[str], page_size: int
) -> dict[str, dict[str, Any]]:
    """Find affected persons with one paginated JSONHas scan over all properties.

    JSONHas matches a key regardless of its value, so properties holding null or an empty
    string are found too - the persons API `is_set` filter misses those.
    """
    condition = " OR ".join(f"JSONHas(properties, {hogql_string_literal(p)})" for p in properties)
    log(f"Scanning persons where any of the properties exist (JSONHas): {', '.join(properties)}")
    affected: dict[str, dict[str, Any]] = {}
    # Keyset pagination on id - the query API rejects OFFSET for personal-API-key queries
    last_id: Optional[str] = None
    page = 0
    while True:
        keyset = f" AND id > toUUID({hogql_string_literal(last_id)})" if last_id else ""
        rows = run_hogql_query(
            session,
            host,
            project_id,
            f"SELECT id, properties FROM persons WHERE ({condition}){keyset} ORDER BY id ASC LIMIT {page_size}",
            # Resource-limit failures on huge projects are deterministic; fail fast to the fallback
            max_retries=2,
        )
        page += 1
        log(f"  page {page}: {len(rows)} persons")
        for row_uuid, properties_json in rows:
            if isinstance(properties_json, dict):
                person_properties = properties_json
            else:
                person_properties = json.loads(properties_json) if properties_json else {}
            matched = sorted(p for p in properties if p in person_properties)
            if matched:
                affected[str(row_uuid)] = make_record(str(row_uuid), [], matched)
        if len(rows) < page_size:
            break
        last_id = str(rows[-1][0])

    # One distinct_id per person is enough to address scrub events; fetch them in bulk
    uuids = list(affected)
    for start in range(0, len(uuids), page_size):
        chunk = uuids[start : start + page_size]
        id_list = ", ".join(f"toUUID({hogql_string_literal(u)})" for u in chunk)
        rows = run_hogql_query(
            session,
            host,
            project_id,
            f"SELECT person_id, any(distinct_id) FROM person_distinct_ids "
            # Explicit LIMIT: without one, the query API caps results at 100 rows and silently drops the rest
            f"WHERE person_id IN ({id_list}) GROUP BY person_id LIMIT {len(chunk)}",
            max_retries=2,
        )
        for person_id, distinct_id in rows:
            affected[str(person_id)]["distinct_ids"] = [distinct_id]
    return affected


def find_affected_persons_api(
    session: requests.Session, host: str, project_id: str, properties: list[str], page_size: int
) -> dict[str, dict[str, Any]]:
    """Find affected persons with one paginated persons-API `is_set` scan per property.

    Persons matching several properties are deduped, and matched properties are recomputed
    from each returned person object since it carries the person's full current property set
    (so null-valued keys are scrubbed too, as long as some scan surfaced the person).
    """
    affected: dict[str, dict[str, Any]] = {}
    for prop in properties:
        log(f"Scanning persons where '{prop}' is set")
        filters = [{"key": prop, "type": "person", "operator": "is_set", "value": "is_set"}]
        for person in iter_persons(session, host, project_id, filters, page_size):
            matched = sorted(p for p in properties if p in (person.get("properties") or {}))
            if not matched:
                continue  # ClickHouse/Postgres lag - property was just unset
            record = affected.setdefault(
                person["uuid"], make_record(person["uuid"], person.get("distinct_ids") or [], [])
            )
            record["matched_properties"] = sorted(set(record["matched_properties"]) | set(matched))
    return affected


def find_affected_persons(
    session: requests.Session, host: str, project_id: str, properties: list[str], page_size: int
) -> dict[str, dict[str, Any]]:
    """Return affected persons keyed by uuid, each annotated with the target properties it has."""
    try:
        return find_affected_persons_hogql(session, host, project_id, properties, page_size)
    except PostHogScriptError as err:
        log(f"WARNING: JSONHas scan via the query API failed: {printable(str(err))}")
        log(
            "Falling back to per-property is_set scans via the persons API. "
            "Persons whose only target properties hold null values may be missed."
        )
        return find_affected_persons_api(session, host, project_id, properties, page_size)


MAX_DISTINCT_ID_BYTES = 200


# The stdlib form of `posthog.dataclasses.frozen`: importing `posthog` would load Celery and Django in this standalone script.
@dataclass(frozen=True, kw_only=True, slots=True)
class _EventScrubResult:
    persons_scrubbed: int
    batch_requests: int
    not_scrubbed: Counter[str]


def scrub_via_events(
    host: str, project_api_key: str, affected: list[dict[str, Any]], batch_size: int
) -> _EventScrubResult:
    """Send batched $delete_person_property events with $unset."""
    session = requests.Session()
    events = []
    not_scrubbed: Counter[str] = Counter()
    for person in affected:
        # Capture v1 trims whitespace from a distinct_id, which could route the event to a different person, and drops
        # one over 200 UTF-8 bytes.
        distinct_id = next(
            (d for d in person["distinct_ids"] if d and d == d.strip() and len(d.encode()) <= MAX_DISTINCT_ID_BYTES),
            None,
        )
        if distinct_id is None:
            log(f"  skipping person {person['uuid']}: no distinct_id capture would route to this person")
            not_scrubbed["no usable distinct_id"] += 1
            continue
        events.append(
            {
                "event": "$delete_person_property",
                "uuid": str(uuid.uuid4()),
                # any of the person's distinct_ids routes the event to the same merged person
                "distinct_id": distinct_id,
                "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "properties": {"$unset": person["matched_properties"]},
            }
        )

    sent = 0
    request_count = 0
    for start in range(0, len(events), batch_size):
        chunk = events[start : start + batch_size]
        rejected = send_capture_batch(session, host, project_api_key, chunk, capture_internal=True)
        sent += len(chunk) - rejected.total()
        request_count += 1
        log(f"  sent {sent}/{len(events)} scrub events ({request_count} batch requests)")
        if rejected:
            log(f"  capture did not process {rejected.total()} events in this batch: {format_status_counts(rejected)}")
        not_scrubbed += rejected
    return _EventScrubResult(persons_scrubbed=sent, batch_requests=request_count, not_scrubbed=not_scrubbed)


def scrub_via_api(
    session: requests.Session, host: str, project_id: str, affected: list[dict[str, Any]]
) -> tuple[Counter[str], list[str], int]:
    """Call delete_property once per person, unsetting all its matched properties in one request.

    Returns (status_counts, failures, values_deleted). status_counts is keyed by HTTP status code
    (as a string), plus an "error" bucket for requests that never got a response; only a 2xx counts
    the person's matched properties as deleted. A read-only key returns 403, and a request naming
    any property under field-level access control fails as a whole (400) - drop the restricted
    keys from the run to scrub the rest.
    """
    status_counts: Counter[str] = Counter()
    failures: list[str] = []
    values_deleted = 0
    total = len(affected)
    batch_counts: Counter[str] = Counter()
    batch_start = 1
    for index, person in enumerate(affected, start=1):
        props = person["matched_properties"]
        url = f"{host}/api/projects/{project_id}/persons/{person['uuid']}/delete_property/"
        try:
            response = request_with_retries(session, "POST", url, json={"$unset": props})
        except PostHogScriptError as err:
            status_counts["error"] += 1
            batch_counts["error"] += 1
            message = f"{person['uuid']} / {', '.join(props)}: {err}"
            failures.append(message)
            log(f"  FAILED: {printable(message)}")
        else:
            code = response.status_code
            status_counts[str(code)] += 1
            batch_counts[str(code)] += 1
            if 200 <= code < 300:
                values_deleted += len(props)
            else:
                message = f"{person['uuid']} / {', '.join(props)}: HTTP {code} {response.text[:200]}"
                failures.append(message)
                log(f"  FAILED: {printable(message)}")
        if index % API_REPORT_EVERY == 0 or index == total:
            log(f"  persons {batch_start}-{index} of {total}: {format_status_counts(batch_counts)}")
            log_session_expiry(session, host)
            batch_counts = Counter()
            batch_start = index + 1
    return status_counts, failures, values_deleted


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrub person properties from every person that has them in a PostHog project.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("properties", nargs="+", help="Person property keys to scrub")
    # Env-backed args resolve after parsing so --help never prints API keys from the environment
    parser.add_argument(
        "--host",
        default=None,
        help="PostHog instance URL, or region shorthand 'us'/'eu' for PostHog Cloud "
        "(env: POSTHOG_HOST, else https://us.posthog.com)",
    )
    parser.add_argument("--project-id", default=None, help="Numeric project ID (env: POSTHOG_PROJECT_ID)")
    parser.add_argument(
        "--personal-api-key",
        default=None,
        help="Personal API key (phx_...) for reading persons and api-mode scrubbing (env: POSTHOG_PERSONAL_API_KEY)",
    )
    parser.add_argument(
        "--project-api-key",
        default=None,
        help="Project API key (phc_...) for events-mode scrubbing (env: POSTHOG_PROJECT_API_KEY)",
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Browser `sessionid` cookie value, as an alternative to --personal-api-key "
        "(e.g. for impersonated staff sessions; env: POSTHOG_SESSION_ID)",
    )
    parser.add_argument(
        "--mode",
        choices=["events", "api"],
        required=True,
        default=argparse.SUPPRESS,
        help="events: batched $unset capture events (1 request per --batch-size persons); "
        "api: delete_property endpoint (1 request per person)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Only report who would be affected; change nothing")
    parser.add_argument("--batch-size", type=int, default=500, help="Events per batch capture request (events mode)")
    parser.add_argument("--page-size", type=int, default=500, help="Persons fetched per page when scanning")
    parser.add_argument(
        "--output",
        metavar="NAME",
        help="Base name for output files (no extension): writes <NAME>-findings.json (the affected "
        "persons report) and <NAME>-log.txt (the full run log, written as it happens)",
    )
    parser.add_argument("--yes", "-y", action="store_true", help="Skip the confirmation prompt")
    args = parser.parse_args()

    args.host = resolve_host(args.host or os.environ.get("POSTHOG_HOST") or "https://us.posthog.com")
    args.project_id = args.project_id or os.environ.get("POSTHOG_PROJECT_ID")
    args.personal_api_key = args.personal_api_key or os.environ.get("POSTHOG_PERSONAL_API_KEY")
    args.project_api_key = args.project_api_key or os.environ.get("POSTHOG_PROJECT_API_KEY")
    args.session_id = args.session_id or os.environ.get("POSTHOG_SESSION_ID")
    if not args.project_id:
        parser.error("--project-id (or POSTHOG_PROJECT_ID) is required")
    if args.batch_size <= 0:
        parser.error("--batch-size must be greater than zero")
    if args.page_size <= 0:
        parser.error("--page-size must be greater than zero")
    if not args.personal_api_key and not args.session_id:
        parser.error(
            "either --personal-api-key (POSTHOG_PERSONAL_API_KEY) or --session-id (POSTHOG_SESSION_ID) is required"
        )
    if args.mode == "events" and not args.dry_run and not args.project_api_key:
        parser.error("--project-api-key (or POSTHOG_PROJECT_API_KEY) is required for events mode")
    return args


def main() -> int:
    args = parse_args()
    if args.output:
        args.output = resolve_output_base(args.output)
        set_log_file(f"{args.output}-log.txt")
    try:
        return run(args)
    finally:
        close_log_file()


def discover_affected(
    session: requests.Session, args: argparse.Namespace, properties: list[str]
) -> list[dict[str, Any]]:
    """Scan for affected persons, log a summary, and write the --output findings report."""
    log(f"Finding persons in project {args.project_id} with any of: {', '.join(properties)}")
    affected_by_uuid = find_affected_persons(session, args.host, args.project_id, properties, args.page_size)
    affected = sorted(affected_by_uuid.values(), key=lambda p: p["uuid"])

    per_property = {prop: sum(1 for p in affected if prop in p["matched_properties"]) for prop in properties}
    log("")
    log(f"Affected persons: {len(affected)}")
    for prop, count in per_property.items():
        log(f"  {prop}: {count} persons")

    if args.output:
        findings_path = f"{args.output}-findings.json"
        with open(findings_path, "w") as f:
            json.dump({"properties": properties, "affected_persons": affected}, f, indent=2)
        log(f"Wrote report to {findings_path}")

    return affected


def log_preview(affected: list[dict[str, Any]]) -> None:
    preview = affected[:10]
    log("")
    log("Sample of affected persons:")
    for person in preview:
        distinct_id = person["distinct_ids"][0] if person["distinct_ids"] else "<no distinct_id>"
        log(f"  {person['uuid']}  {printable(distinct_id)}  -> would unset: {', '.join(person['matched_properties'])}")
    if len(affected) > len(preview):
        log(f"  ... and {len(affected) - len(preview)} more (use --output to save the full list)")


def confirm_scrub(args: argparse.Namespace, affected: list[dict[str, Any]], pair_count: int) -> bool:
    """Prompt to confirm the scrub (unless --yes); return whether to proceed."""
    if args.yes:
        return True
    prompt = (
        f"\nAbout to permanently scrub {pair_count} property values "
        f"from {len(affected)} persons via {args.mode} mode. Type 'scrub' to continue: "
    )
    if confirm(
        prompt, "scrub", eof_message="Confirmation requires interactive input; pass --yes for non-interactive runs."
    ):
        return True
    log("Aborted.")
    return False


def execute_scrub(
    session: requests.Session, args: argparse.Namespace, affected: list[dict[str, Any]], pair_count: int
) -> int:
    if args.mode == "events":
        result = scrub_via_events(args.host, args.project_api_key, affected, args.batch_size)
        log("")
        log(f"Done: sent {result.persons_scrubbed} scrub events in {result.batch_requests} batch requests.")
        log("Ingestion is asynchronous - properties disappear once the events are processed.")
        if result.not_scrubbed:
            log(f"  {result.not_scrubbed.total()} persons not scrubbed: {format_status_counts(result.not_scrubbed)}")
            return 1
        return 0

    status_counts, failures, values_deleted = scrub_via_api(session, args.host, args.project_id, affected)
    log("")
    log(
        f"Done: {values_deleted}/{pair_count} property values deleted "
        f"({len(affected)} requests). Status breakdown: {format_status_counts(status_counts)}"
    )
    forbidden = status_counts.get("403", 0)
    if forbidden:
        log(f"  {forbidden} forbidden (HTTP 403): the credential can't delete these - likely a read-only key.")
    bad_request = status_counts.get("400", 0)
    if bad_request:
        log(
            f"  {bad_request} rejected (HTTP 400): often field-level access control on one of the "
            "properties - a request naming any restricted property fails as a whole."
        )
    if failures:
        log(f"  {len(failures)} failure(s) - see the FAILED lines above for details")
        return 1
    return 0


def run(args: argparse.Namespace) -> int:
    properties = sorted(set(args.properties))
    session = build_session(args)
    affected = discover_affected(session, args, properties)

    if not affected:
        log("Nothing to scrub.")
        return 0

    pair_count = sum(len(p["matched_properties"]) for p in affected)
    log_preview(affected)

    if args.dry_run:
        log("")
        log("DRY RUN: no changes made.")
        return 0

    if not confirm_scrub(args, affected, pair_count):
        return 1

    return execute_scrub(session, args, affected, pair_count)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PostHogScriptError as err:
        log(f"Error: {printable(str(err))}")
        sys.exit(1)
    except KeyboardInterrupt:
        log("\nInterrupted.")
        sys.exit(130)
