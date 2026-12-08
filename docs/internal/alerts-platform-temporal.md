# Alerts noop workers

The alerts platform registers four queues through `products/alerts_platform/backend/facade/temporal.py` and the shared `start_temporal_worker` command:

| Setting in `posthog/settings/temporal.py`         | Queue                                             | Workflow                               |
| ------------------------------------------------- | ------------------------------------------------- | -------------------------------------- |
| `ALERTS_PLATFORM_SHARED_ORCHESTRATION_TASK_QUEUE` | `alerts-platform-shared-orchestration-task-queue` | `alerts-platform-orchestrate`          |
| `ALERTS_PLATFORM_EVALUATION_TASK_QUEUE`           | `alerts-platform-evaluation-task-queue`           | `alerts-platform-evaluate`             |
| `ALERTS_PLATFORM_DELIVERY_TASK_QUEUE`             | `alerts-platform-delivery-task-queue`             | `alerts-platform-deliver`              |
| `ALERTS_PLATFORM_REGISTRAR_TASK_QUEUE`            | `alerts-platform-registrar-task-queue`            | `alerts-platform-register-occurrences` |

These queue names are hardcoded and stay separate even with `DEBUG=True`.
Shared orchestration registers the orchestration workflow, the source dispatcher and a synthetic demand-discovery activity.
The evaluation queue registers the evaluation workflow (`alerts-platform-evaluate`), the logs and insight source evaluations, the probe activity and the record-outcomes activity.
Each schedule tick starts orchestration, which discovers demand once and then pages source dispatchers until the demand is exhausted or its dispatch budget is spent.
Each dispatcher starts one evaluation child for its source. Evaluation runs the probe and starts its independent delivery child on the delivery queue.
Start one worker for each queue:

```bash
python manage.py start_temporal_worker --task-queue alerts-platform-shared-orchestration-task-queue --metrics-port 8104
python manage.py start_temporal_worker --task-queue alerts-platform-evaluation-task-queue --metrics-port 8102
python manage.py start_temporal_worker --task-queue alerts-platform-delivery-task-queue --metrics-port 8103
python manage.py start_temporal_worker --task-queue alerts-platform-registrar-task-queue --metrics-port 8105
```

Give every worker its own `--metrics-port`.
The option defaults to 8001, which the shared development worker already binds, so a worker that keeps the default stops with `Address already in use`.
The shared development worker does not poll these queues.
See [Temporal development guidance](../../posthog/temporal/README.md) for worker setup.

## Tick schedule

`python manage.py schedule_temporal_workflows` creates or updates `alerts-platform-check-due-schedule`
in every deployment that runs it. The normal deployment migration step runs this command, and `bin/migrate`
skips that step on hobby deploys and on local development. Only the `posthog-web-django` chart app enables
that migration job, and it has dev, US and EU values files, so registration reaches those three and nowhere
else. A new deployment that enables the job registers the schedule too. There is no per-region gate: the schedule is the same everywhere, and what differs between
deployments is which configurations have been backfilled.

The schedule starts `alerts-platform-orchestrate` with `{}` on the orchestration queue every minute (UTC).
There is no routing flag: the flow is tick → orchestration → evaluation → delivery.
It uses SKIP overlap, a one-minute catchup window, a 50-second workflow execution timeout,
and one workflow attempt. Creation does not trigger an immediate run; the next minute starts it.
Delivery has no schedule of its own: evaluation starts its delivery child, and the [held-delivery sweep](#held-deliveries) starts the ones it releases.
New schedules start unpaused. Registration updates existing schedules to this policy while retaining their state from Temporal, including manual pauses.
To stop future ticks, pause the schedule in Temporal; resume it there when ready. Pausing does not stop workflows already running.
Reverting the code that registers a schedule does not remove one already registered.

Verify the Postgres activity result and the delivery child's completion separately.
Parent completion does not prove either succeeded. Schedule creation also does not prove worker availability.

### Error tracking rollout

Keep `platform-alerts-source-error-tracking` closed until the evaluation binding, ingestion change-log producers, and delivery behavior are ready.
The same flag gates alert creation and change-log recording for user actions, automation, and ingestion lifecycle activities.
The separate `error-tracking-issue-change-log` flag no longer controls recording.
Target the alert flag by project group ID so local flag evaluation can enable recording.
Disabling the flag stops new change-log writes; re-enabling it does not backfill changes from the disabled period.
Ingestion-reopen notifications require the lifecycle workflow to record `previous_status`; manual reactivations do not depend on that producer.
Error tracking settings includes an **Alerts** tab behind `platform-alerts-source-error-tracking`.
It manages platform alerts separately from the existing **Alerting** setup, which keeps its HogFunction notifications.
New alerts default to all three supported triggers: issue created, reopened, and assigned. Spiking alerts and incident-manager destinations are not supported.
The error tracking flag also opens this source's configuration and destination APIs without requiring the global `platform-alerts` flag.
The first version supports Slack, Microsoft Teams, Discord, and webhook destinations. Email and in-app destinations are not available in this settings editor.
Error tracking owns its alert components and destination state. They use the generated platform API client and types, without importing platform frontend views or controllers.
Destination listing and creation share keyed Error tracking logic, so navigation preserves pending destinations and partial-save retry state.
Saving a new or existing alert retries pending destinations and keeps the editor open if any fail, including destination-only retries.
The Alerts list shows the types of enabled destinations configured directly on each alert.
An enabled alert that has been checked without matching changes shows **OK**, not **Not checked yet**. Check failures show **Errored** or **Broken**.
New alerts are enabled by default. Enable or disable an alert from the list.
The editor overview lists the alert's saved and pending destinations. **Add destination** opens a separate view, then returns to the overview after you add one.
**Triggers** opens the trigger switches, and **Filters** opens the issue and exception filters. Configure cooldown under **Advanced options** next to the save controls.
Issue filters read the change snapshot, and exception filters read the triggering event. All configured filters must match.
Issue description and fingerprint filters are unsupported and are not offered in the picker.

The `error-tracking-platform-alerts-*` MCP tools manage platform-backed alert configurations and their direct destinations.
These tools retain call metrics but omit argument, result, and span payload capture, including calls routed through exec.
Native Error tracking source configurations allow at most 20 property filters and 32 KiB of compact UTF-8 JSON.
The platform validates these limits on create and source-config updates, and the evaluator validates stored configurations before compiling their filters. Legacy HogFunction filters are unchanged.
They use the same `platform-alerts-source-error-tracking` flag and require both alert and Error tracking API scopes.
The Error tracking flag alone opens this source's configuration and destination APIs; the global platform or warehouse flag is not required.
Create the configuration first, then attach Slack, Microsoft Teams, Discord, or an HTTPS webhook. Creating a configuration alone sends no notification.
These tools keep per-issue grouping and support issue-created, reopened, and assigned triggers. They do not expose spiking, resolution, email, in-app, or incident-manager destinations.
Legacy `error-tracking-alerts-*` tools continue to manage HogFunction notifications separately.
Source registration and configuration APIs alone do not evaluate alerts.
An enabled configuration without its evaluation binding stays due and contributes to the overdue inventory.

Error tracking alerts do not send resolution notifications.
Internal notification instances may reset silently so later changes can notify and resting instances can release their slots.
The intended conversation lifetime is one thread per issue, per alert and destination, independent of those resets.
Persistent threads across resets still require delivery support; per-issue grouping alone does not provide it.

### Data quality rollout

`platform-alerts-source-data-quality` gates data quality alerts in the platform alerts API, in place of `platform-alerts`, and gates the `data-quality-alerts-*` MCP tools.
The `data-quality-alert-evaluate` workflow reads each check's latest status from Postgres every 5 minutes and runs no query of its own.
A `failed` or `errored` check fires, a check that passes again resolves, and a `skipped` check keeps its state.
A check that is deleted, disabled or orphaned, or that the alert's scope stops matching, resolves with a message that the alert no longer watches it.
The alert runs as its creator: it watches only the checks that person can see, and an open check the creator can no longer see keeps its state.
An alert whose creator is deactivated, or has left the project, records a failed check and sends nothing about the checks.
Saving an alert or adding a destination to it makes that person the creator, and clears a broken status so the alert runs again.
A create or a takeover is refused when the alert watches a check that person cannot see, so an alert on all checks or on a tag needs every matching check to be visible.
A member can read a data quality alert only when they can see every check it watches and every check behind its groups.
Past events of a group that the platform already removed still show the check ID and state, never the name.
Messages carry the check's name, status and severity. They never quote a check's error text.

### Project-wide routing permissions

Routing can redirect alerts from every source.
Reading receivers and routes requires view access to every registered alert source; tokens also require each source's read scope.
Changing routing additionally requires organization-admin access and each source's write scope on tokens.

Registering error tracking adds `error_tracking:read` for routing reads and `error_tracking:write` for routing writes.
Members also need error tracking access to read routing.
These requirements apply to projects with routing enabled even when `platform-alerts-source-error-tracking` is off.

Registering data quality adds `query:read` for routing reads and `query:write` for routing writes, and members need query access to read routing, whether or not `platform-alerts-source-data-quality` is on.

### Slack message formatting

- Sources can register a Slack renderer with `register_source_slack_renderer` through the delivery facade.
- Insight alert firings use the same attachment and control builders as their HogFunction templates.
- Error tracking issue notifications use an inbox-report-style card: issue title, change summary, alert/project links in compact metadata, and one issue navigation button. The layout applies to every project using Error tracking platform alerts; it does not change rollout targeting or legacy HogFunction templates.
- Severity and assignee appear in an optional metadata row when available, and in notification/screen-reader fallback text. Severity comes from the matching change snapshot. Evaluation resolves that snapshot's user or role IDs in batches, scoped to the project's organization; missing users, former members, users without a display name, and foreign roles are omitted. Empty display names do not fall back to account emails. Delivery reads the recorded metadata without issue or identity lookups.
- Long issue titles are clipped in the header and continued in the body. Dynamic names are escaped, and notification/screen-reader fallback text includes the issue, change, alert, and project when available.
- Sources without a custom renderer, and insight transitions other than firings, use the platform's default layout. Error tracking also keeps that layout for check failures, delivery tests, unknown triggers, and notifications containing images.
- Error tracking cards disable automatic URL linking in fallback text with `parse="none"`. The transport retains this renderer option through retries and root edits. Other renderers keep their existing parsing behavior. [Slack resets parsing on edits unless the option is supplied again](https://docs.slack.dev/reference/methods/chat.update/).
- The Slack transport preserves attachments for later message updates. If Slack rejects a chart image, it retries without the image and retains the remaining content.
- A renderer always sets `text`. A push notification and a screen reader read it, and an attachment does not carry it.
- A renderer that raises is counted on `alerts_platform_slack_renderer_failures_total` and the message goes out in the platform's layout.
- A card that lives in an attachment also stores one stand-in block. A reader from before attachments edits `blocks` and indexes its last element, so an empty list would fail that edit during a rolling deploy.

### Turning a production deployment on

A production tick is a shadow run. Delivery stops at `alerts-platform-deliver-preview`, which records what
would have been sent and contacts no destination, so a production tick never notifies anybody and never
writes a source product's rows. What it does cost is the evaluation queries its sources run, on top of the
ones the source's own production fleet is already running for the same alerts.

The tick's work is whatever `PlatformAlertConfiguration` rows exist, and nothing creates those on its own:
`python manage.py backfill_platform_alert_configurations [--team-id N]` for logs and `python manage.py backfill_platform_insight_alert_configurations [--team-id N]` for insight are the only bulk writers, and both are manual. The logs alerts API also copies one alert when it is created or turned back on, but only in a team that already has an enabled logs copy.
So the order below puts the schedule in place while there is no demand, and load arrives when the backfill
is run, one cohort at a time.

1. Bring up that deployment's three `alerts-platform-*` workers and confirm all three are ready and
   polling. Do this before the code that registers the schedule reaches the deployment. They cost nothing
   while they idle, because no schedule is starting work for them yet.
2. Let the deploy carry the code in. Migration-time reconciliation registers the schedule unpaused, and
   with no configurations backfilled each tick discovers empty demand and exits.
3. Backfill one team at a time with `--team-id` and watch that team's evaluation and preview metrics
   before widening.

Registering the schedule before the workers poll is untidy rather than dangerous: each tick is created,
nothing picks up its workflow task, and the 50-second execution timeout closes it. That repeats every
minute until the workers are ready, then stops on its own.

### Shared orchestration rollout and rollback

The deployment identity is `temporal-worker-alerts-platform-shared-orchestration`.
It uses the shared `posthog-cloud` image built by `container-images-cd.yml`, not a separate image build or repository.
Worker deployment configuration lives outside this repository. Deploying this code must be coordinated with starting the orchestration worker.
The three deployments in `PostHog/charts` must pass the matching `alerts-platform-*` queue names.
The worker command rejects an unregistered queue with `ValueError` at startup.
An old image with a new queue, or a new image with an old queue, cannot start.
Treat each worker's image and queue configuration as one deployment change; merging two PRs close together does not make their deployments atomic.
Schedule reconciliation routes directly to orchestration; merging the code alone does not start a worker process.

1. Hold automatic promotions and syncs for all three worker deployments before either the code or chart queue changes deploys.
   Record the current image, queue configuration, and schedule action for rollback.
2. Pause `alerts-product-check-due-schedule` if it exists, and stop manual starts and delivery-preview requests during the cutover.
   Before migration-time reconciliation runs with the new code, create `alerts-platform-check-due-schedule` in Temporal with its state explicitly paused.
   Use the action and policy from [Tick schedule](#tick-schedule). If the new schedule already exists, pause it instead.
   Pause state is preserved only for the same schedule ID; pausing the old ID does not pause a newly created schedule.
3. Keep the old images polling all three `alerts-product-*` queues until queued and running orchestration, source-dispatch, evaluation, and delivery work drains.
   Verify this in Temporal rather than waiting a fixed interval. Delivery can outlive its parent, and manual runs can have different timeouts.
4. Build the image containing the renamed worker registrations. Render each worker deployment with that image and its matching `alerts-platform-*` queue before allowing its promotion or sync.
   Do not restart a worker with only half of this change. Keep both schedules paused while the three deployments roll out.
   Verify all three workers start successfully and poll their configured queues, including `alerts-platform-shared-orchestration-task-queue`.
5. Run `python manage.py schedule_temporal_workflows` with the new code and verify the new schedule remains paused.
   Its action must start `alerts-platform-orchestrate` on the orchestration queue.
   Resume the new schedule only after all three workers are ready. Verify the Postgres probe result and delivery completion separately.
6. After the complete workflow chain succeeds, delete the paused `alerts-product-check-due-schedule` by hand and release the deployment holds.
   Reconciliation never deletes the old ID. Allow manual starts and delivery-preview requests again only with callers running the matching code.

For rollback:

1. Pause the new schedule and stop manual starts and delivery-preview requests. Keep the current workers running until all queued and running work drains.
2. Hold worker promotions and syncs. Restore each previous image together with its `alerts-product-*` queue configuration, then verify all three workers are ready.
3. Restore the recorded schedule configuration using the previous code. Immediately before this rename, its action starts `alerts-product-orchestrate` on `alerts-product-shared-orchestration-task-queue`.
   Do not restore the older `alerts-product-check-due` action unless the selected rollback image actually registers it.
   If the old schedule was deleted, reconcile it only after the old workers are ready, because creation starts it unpaused.
4. Resume the old schedule if it is paused, verify the probe and delivery complete, then delete the paused new schedule and release the deployment holds.
   Restore manual starts and delivery-preview requests with callers running the previous code.

Do not reconcile with the new code after rollback: it would recreate the new schedule unpaused.
Pausing or changing a schedule does not move or stop queued or running workflows.

### Manual local runs

For local development, start an orchestration run by hand.
The `execute_temporal_workflow` and `start_temporal_workflow` commands do not know these workflows and reject the name, so use the Temporal CLI in the dev stack:

```bash
docker exec posthog-temporal-admin-tools-1 \
    temporal workflow start --address temporal:7233 --namespace default \
    --task-queue alerts-platform-shared-orchestration-task-queue \
    --type alerts-platform-orchestrate \
    --workflow-id "alerts-platform-orchestrate-manual-$(date +%Y%m%d%H%M%S)" \
    --execution-timeout 50s \
    --input '{}'
```

The empty `--input '{}'` becomes an `OrchestrateInputs` with every field defaulted.
Watch orchestration, its source dispatcher children, their evaluation children, and the delivery great-grandchildren in the Temporal UI at <http://localhost:8081>.

Evaluation and delivery accept an empty `AlertsPlatformInputs` dataclass; orchestration accepts `OrchestrateInputs` with all fields defaulted.
Orchestration pages source dispatchers, which start evaluation children with one workflow attempt, on the queue and under the execution timeout of the source's binding.
Evaluation child IDs carry the tick ID, source and page, so each tick starts distinct evaluations.
Evaluation runs a Postgres connectivity probe; delivery runs an empty activity with no I/O.
Evaluation and delivery activities each have a 10-second start-to-close timeout and a 30-second schedule-to-close timeout.
Evaluation has one attempt; delivery retains at most three attempts.
Evaluation starts one delivery child on the delivery queue and waits for confirmation that it started, without waiting for completion.
The child ID includes the evaluation run ID, so repeated runs of the same evaluation workflow ID start different children.
`ParentClosePolicy.ABANDON` lets delivery continue after evaluation closes.
Delivery has a one-minute execution timeout for the noop.
Real notification delivery guarantees remain undecided.

## Names

The evaluation workflow is `alerts-platform-evaluate` (class `AlertsPlatformEvaluateWorkflow`), the probe activity is `alerts_platform_probe_postgres_activity`, and the schedule is registered by `create_alerts_platform_tick_schedule`.
These replace `alerts-product-check-due`, `alerts_product_check_due_activity` and `create_alerts_product_check_due_schedule`: discovery finds what is due and dispatchers hand it out, so this workflow only evaluates.
A workflow type rename breaks runs of the old type that are in flight at deploy time: no worker knows the old name, so they fail. Dev evaluations live under their execution timeout, and no production deployment was registering the schedule when this rename landed. A later rename has to account for whichever deployments have since opted in.
The schedule ID is `alerts-platform-check-due-schedule`, renamed from `alerts-product-check-due-schedule`.
Registration never deletes a schedule, so the rollout above deletes the old ID by hand.

## Tick loop and source dispatchers

One tick is one `alerts-platform-orchestrate` execution. It takes an `OrchestrateInputs`; the schedule passes `{}` and every field defaults.
The first run records the tick cutoff (the scheduled start time, or the workflow start time for manual runs) and a deadline 45 seconds after the run started.
Discovery runs once per tick. The loop then starts one `alerts-platform-source-dispatch` child per source with demand, ID `{tick_id}-{source}-p{page}`, on the orchestration queue.
The tick does not record inventory. A separate schedule, `alerts-platform-record-inventory-schedule`, starts the `alerts-platform-record-inventory` workflow every 5 minutes on the orchestration queue at the lowest Temporal priority.
It counts configurations and alerts for every source in two queries, each with a 500 ms statement timeout, and pushes the `alerts_platform_configurations` and `alerts_platform_alerts` gauges to the PushGateway under the `alerts_platform_inventory` job.
The push replaces the job's group, so the region holds one series per label set. A failed count is logged and the next run tries again.
Dispatchers are part of the tick: the orchestrator awaits each dispatcher's report and keeps the default `TERMINATE` close policy on that edge.
They run on the tick's own fleet because the tick awaits them. On the evaluation queue, an evaluation fleet with no free slots
leaves the dispatcher unpicked, and the tick waits on a report that cannot arrive. A dispatcher starts no activities,
so it costs the orchestration fleet a workflow task per source per page and nothing else.
The evaluations it starts still name the evaluation queue, so moving the dispatcher does not move them.
Each dispatcher has one attempt and an execution timeout of 30 seconds, or the time left before the tick's hard stop minus one second, whichever is shorter.
The hard stop is the run's own execution timeout when it has one, and the budget plus five seconds otherwise. Both deadlines travel in the input across continued runs.

The orchestrator passes a dispatcher every remaining ID for its source. The dispatcher decides how much to take and returns the rest.
Today it takes everything: no adapter has said yet how many alerts one evaluation can hold, so nothing remains and a tick is one page.
The limit that will matter is the evaluation workflow's own history, which depends on the adapter's query shape; it arrives with the first real adapter.
It starts one evaluation child per key with `ParentClosePolicy.ABANDON` and one attempt.
A source with an entry in `SOURCE_BINDINGS` (`temporal/sources.py`) starts the binding's workflow on the binding's `task_queue`, under its `evaluation_timeout`.
A source with no binding starts `alerts-platform-evaluate` on the evaluation queue, under the 75-second `NOOP_EVALUATION_TIMEOUT`.
Each source has its own timeout, so no source adopts the logs ceiling. Sources share the evaluation queue while their checks finish in seconds. A source whose checks hold a worker slot for minutes needs its own queue, so that it does not hold the slots the other sources need.
The timeout has to hold every attempt a source's activities allow, because an attempt cut off here is a batch that decided something and recorded nothing.
Evaluations are abandoned rather than awaited, so it does not have to fit inside the tick.
It waits for the child to start, never for it to finish, then returns the dispatched count and the remaining IDs.
Members are not passed to evaluation yet: evaluation keeps the probe path until claims exist.

After every page the orchestrator records a `TickPage` (page, run ID, dispatched, remaining, failed sources, undispatched).
When nothing remains it returns `OrchestrateResult(remaining=0, deadline_reached=False)`.
Before each page after the first, it checks the deadline. When work remains and the deadline has passed, or fewer than two seconds remain before the hard stop, it returns cleanly with the remaining count and `deadline_reached=True`; the next minute's tick discovers that work again.
A tick always runs its first page: the deadline is a stop rule, not an admission rule.
A tick that exits with remaining work is a load signal. A tick that hits the schedule's 50-second execution timeout is a breakage signal: a clean exit never times out.
The orchestrator calls `continue_as_new` only when Temporal reports `is_continue_as_new_suggested()`. The continued run receives the cutoff, deadline, demand and pages in its input and does not rerun discovery.
The schedule's execution timeout spans continued runs, so a rollover cannot extend the tick.

A dispatcher that overruns times out before the tick's hard stop rather than the tick being terminated mid-page. Evaluations already started by earlier dispatchers, and their delivery children, are abandoned and complete on their own.
The orchestrator settles its pages rather than failing on the first error, so one source's dispatcher failing or timing out does not stop the sources dispatching alongside it in the same minute.
A failed source is counted in the page's `failed_sources`, its keys in `undispatched`, and it is logged with its error.
Only a `ChildWorkflowError` counts as a source failure. Anything else, a cancellation or a bug in the orchestrator included, still fails the tick rather than being absorbed on every tick behind a report that says it completed. Nothing advanced its keys' due time, and discovery orders by that time,
so those keys are rediscovered and win a later tick; the tick reports them in `remaining` rather than re-paging them.
If the tick is terminated or times out anyway, Temporal terminates its in-flight dispatchers after the tick closes.
The previous `workflow.patched` gate around discovery is gone: the loop cannot run without discovery, and dev histories live under a minute.

## Synthetic demand discovery

The first orchestration activity, `alerts_platform_discover_demand_activity`, accepts a timezone-aware ISO-8601 cutoff.
Scheduled runs use `TemporalScheduledStartTime`; manual runs use the workflow start time.
Activity retries retain the same cutoff rather than reading the activity's clock.
The activity returns an `AlertDemand` containing configuration IDs grouped by the shared `SourceKind` enum in `products/alerts_platform/backend/facade/contracts.py`.
Only nonempty groups are returned. Discovery does not reserve or claim IDs.
Each source is bounded to its binding's `discovery_limit`, or to `DISCOVERY_LIMIT_PER_SOURCE` (1,000) without a binding, so the manifest stays near 55 KB per 1,000 keys, under the repository's 256 KB rule for Temporal payload fields.
The insight binding allows up to 2,000 keys (`ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK`), about 110 KB.
A source that admits fewer checks per tick sets a lower limit, because every key starts a workflow.
The bound keeps never-checked configurations (no `next_check_at`) first, then the oldest due, so a key it leaves out grows more overdue and wins a later tick.
`omitted_by_source` counts the due IDs left out. The tick adds that count to its `remaining` result, and the next tick discovers that work again.

For now, `logic/demand.py` supplies deterministic synthetic configurations relative to that cutoff:
two eligible logs configurations and one eligible insight configuration, plus future and disabled configurations that are excluded.
There are no configuration-table reads, new database entities, or real evaluations of these IDs.
The result feeds the tick loop above. Evaluation still runs the probe/delivery smoke path without receiving synthetic IDs.
TTL claims are not implemented here.
Discovery has a five-second start-to-close timeout, a ten-second schedule-to-close timeout, and at most three attempts.

## Batch keys

Discovery returns batch keys, not configuration ids. A key is `(source, team_id, slot)`, where `slot` is
`next_check_at` floored to the minute. A key costs a fixed amount and does not grow with a team's alert
count, so the manifest bound is about how many chunks a tick starts rather than how many alerts it found.

The key names the chunk by what it holds, so the evaluation workflow id is
`alerts-eval-{source}-{team_id}-{slot}` and stays the same when a later tick rediscovers the same work.
A slow evaluation therefore blocks its own re-dispatch without a claim on the configuration rows.

A metrics key can split into chunks, because one key is one start offset and one query budget however many checks it holds.
When a team has more due metrics checks in one minute than `ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY`, discovery mints `ceil(count / that setting)` keys for it.
Each configuration belongs to chunk `crc32(configuration id) % chunks`, and the key carries both numbers, so the batch reads only its own chunk without recounting.
A chunk above 0 adds `-c{chunk}` to the evaluation id, and chunk 0 keeps the unchunked id.
Keys are rebuilt every tick, so a check whose chunk moves when the count changes runs under another key on a later tick.
The fair-share batch pool decides how many of one team's chunks run at once.

Discovery orders by `next_check_at` ascending. A key the manifest bound leaves out grows more overdue
and wins a later tick; any stable ordering that is not by due time starves the same keys every tick.

Each dispatcher takes up to `MAX_EVALUATIONS_PER_DISPATCH` keys and hands the rest back as a later page.
The evaluation re-reads its own configurations from the key, which it has to do anyway to get thresholds
and filters, so it sees a fresher set than discovery did.

Flooring to the minute loses nothing that load spreading provides: `compute_shard_offset_seconds` returns
whole multiples of the 60-second schedule interval, so spreading moves an alert between minutes rather
than within one.

A source can set `schedule_group` on an outcome to spread by team and group instead of by configuration, through `compute_team_shard_offset_seconds`.
A team's alerts with one group and one cadence then share a batch key.
Logs sets the group to the query shape (window, evaluation periods, projection eligibility), so alerts that can share a cohort query land in one batch, and alerts that cannot spread across slots.
That keeps a batch under `MAX_COHORTS_PER_CYCLE` in the common case, where one slot per team would push a team with many shapes over it.

## Source evaluation bindings

`products/alerts_platform/backend/temporal/sources.py` maps a `SourceKind` to the workflow name that evaluates it.
A source in that map gets its own workflow started by name, carrying one batch key and the tick cutoff.
A source absent from it keeps the noop `alerts-platform-evaluate` path, which receives no key.
The alerts product imports nothing from a source: the binding holds a name, and `test_every_source_evaluation_binding_names_a_registered_workflow` fails if that name is not registered on the evaluation queue.

Every source kind has a binding, such as `logs` to `logs-alert-evaluate` and `traces` to `traces-alert-evaluate`.

### Start spread

The dispatcher starts every key of a tick in the same second, so without a spread every batch queries at the top of the minute.
A binding's `start_spread` gives each key an offset inside that window, and the evaluation sleeps for it before it reads anything.
The offset is `crc32("{source}:{team_id}")` modulo the window, with `:{chunk}` appended for a chunk above 0, so it is fixed per key and the same in every process.
A team's batches therefore stay one minute apart.
The dispatcher adds the offset to the child's execution timeout, so the binding's `evaluation_timeout` stays the time the work gets.
Queries are unaffected because they read against the tick cutoff, not the wall clock.

| Source            | Spread     |
| ----------------- | ---------- |
| `logs`, `metrics` | 20 seconds |
| `insight`         | 45 seconds |
| others            | none       |

The wait counts towards completion lag, so a source's spread plus its typical batch time has to stay inside its completion-lag SLO.
A source's evaluation calls `wait_for_start_offset` from `facade/temporal.py` first.
Runs started before the spread carry an offset of 0, never record the `alerts-platform-start-offset` patch, and replay unchanged.

## Logs source evaluation

`logs-alert-evaluate` evaluates one batch key, a team's alerts due in one minute, and previews one delivery per notification or incident edge.
The evaluation is a plain function in `products/logs/backend/alert_source_cycle.py`, so a test calls it without Temporal.

It writes its own state and never the logs product's rows.
`LogsAlertConfiguration` and `LogsAlertEvent` keep the history the retired `logs-alert-check` workflow wrote before the platform owned every logs alert.
State transitions land on `PlatformAlert` and schedule advancement on `PlatformAlertConfiguration`.
Delivery stops at `alerts-platform-deliver-preview`, which records what would have been sent and contacts no destination.

The lifecycle decision comes from `products/alerts_platform/backend/facade/lifecycle.py` configured with `LOGS_ALERT_POLICY`,
which is the shared machine the logs product's own state machine is a thin adapter over.
Going to the shared machine directly keeps the platform's lifecycle out of a source product's import path.

It evaluates against the tick cutoff rather than the clock, so a retried attempt selects the same alerts,
resolves the same windows and derives the same evaluation keys as the attempt it replaced.
The due predicate is applied a second time here, because discovery ran earlier in the tick and a configuration
can have been disabled or broken since.

### Every check produces an outcome

A check the source cannot evaluate still records what it decided, and the two cases decide differently.

| Case                            | State                                   | Schedule                                                   |
| ------------------------------- | --------------------------------------- | ---------------------------------------------------------- |
| Filter config no data satisfies | BROKEN                                  | The next cadence step, though discovery stops selecting it |
| Query failed                    | The shared machine's error path decides | The next cadence step                                      |

A skip that records nothing leaves its due time where it was, so discovery hands the same check back every tick.
That is the whole reason these exist: the work is not lost, it is repeated, and a permanently broken alert repeats it forever.
The source reports the skip; the platform stays the only writer of `next_check_at`.

The failure case goes through `evaluate_alert_check` with an errored `CheckInput`, so the shared machine raises
`consecutive_failures` and escalates to BROKEN at five, and `classify_alert_error` decides whether the error is
transient. A transient error advances the schedule but holds the counter, because a cluster outage must not
disable every alert that ran during it.

`suppressed` is the single definition of what holds a configuration back, and it is a BROKEN `check_status` alone.
Both `discover_demand` and `due_checks` exclude on it. Discovery has to, because a broken alert that still mints
a batch key spends the manifest bound on work its own evaluation then drops.

`check_status` lives on the configuration, not on an instance, for grouped and ungrouped configurations alike,
because a failed check returns no group to attribute the failure to.
A check that could not evaluate reports its failure on the outcome as a `CheckFailure`, with no groups, for every source.
`record_outcomes` writes the machine's ERRORED or BROKEN onto `check_status`, leaves every instance alone, and writes one history row with the empty grouping key and the nil UUID as `alert_id`, which stands in for "no instance" because the sort key rejects Nullable.
So a failed grouped check posts one error message, not one per group.
The check input hands the shared machine the configuration's status in place of each instance's state while it is not OK,
so the machine reads what it read when both shared one field.

A configuration's `snooze_until` mutes every instance, and an instance's own `snooze_until` mutes one group.
The check input and the read API show each instance the later of the two.
`POST /api/projects/:id/platform_alerts/:id/snooze_group/` sets or clears an instance's snooze on a grouped alert the platform owns.
Unlike a snooze of the whole alert, it leaves the group's firing open and the schedule alone, so the group's incident edges still go out.
`record_outcomes` reads each instance's mute again when it writes a verdict, so a check that was already running when a snooze landed records its fire or resolve as muted instead of announcing it.
A configuration with `send_resolved` false sends no message when a firing ends, whatever the source's policy says.
`record_outcomes` records its resolve as a check, and clears a resolve a mute held, so no message destination hears it.
The state and the firing still end, and an incident destination still gets its resolve, because the delivery decides that from the states.

A configuration's `grouping` holds `max_instances` (100 by default), the most instance rows it keeps.
A source calls `check.admit(keys)` with its groups in priority order: a group that already has an instance is always admitted, so it can resolve, and new groups fill the remaining room front first.
The count it turned away travels on the delivery as `overflowed`, and the first message of that delivery says how many groups were not tracked.
`record_outcomes` enforces the cap again and drops a group past it, counted on `alerts_platform_groups_over_cap_total`.
An instance that is not firing, not muted, and that no check returned for longer than both 24 hours and its cooldown is deleted, which frees its slot.
Nothing is reaped while the configuration's checks fail, because a failed check returns no groups and every instance would look gone.

Logs is the first source that groups, by `service_name` and `severity_text` only.
A grouped logs alert leaves the batched cohort and runs `GroupedAlertCheckQuery`, one query per alert, with its open groups ordered first and the rest worst first.
A group with no instance whose check decides nothing is left out, so a quiet service costs no row, and an open group the query does not return is checked against a zero count so it can resolve.
A grouped check that writes no group row writes one row for the whole configuration, with the empty grouping key and the nil `alert_id`, so its check time still moves.

Insight groups by breakdown value, with `keys` set to `["breakdown"]`.
`check_alert_per_series` judges every series on its own, where production's `check_alert_for_insight` stops at the first series that breaches, and the adapter runs each value through the shared machine against its own instance.
Only threshold alerts can group; a detector scores its series together.

`alerts_platform_checks_skipped_total{source,reason}` counts these by reason.

### What a check leaves behind

Every check writes one row to `platform_alert_events` in ClickHouse for each group its outcome
reports, including a check that confirmed the alert.
An outcome carries what describes the whole check (the evaluation key, the failure count, `disable`,
the next due time) once, and a `GroupOutcome` per group for what describes one instance (its state,
firing and value). A source that does not group reports one group with the empty key.
Postgres could not take that volume without a per-check retention flag, and a TTL'd ClickHouse
table needs no such flag, so nothing has to decide which checks are worth keeping.

The row is self-sufficient.
`alert_name`, `condition_snapshot` and `source_config_snapshot` are read when the outcome is
recorded, so a threshold edited between a check and a retried send cannot change what a message
claims was breached, and a rename cannot make one thread contradict itself.
The snapshots are taken at write time rather than shipped with the outcome, because a source's copy
of `source_config` is a filter tree and shipping one per outcome would cost Temporal payload on
every batch.

The write happens after the Postgres transaction commits, not inside it.
`insert_events` never raises: the alert's state and schedule are already written by then, so a
ClickHouse outage costs a gap in history rather than an alert left due with its state unwritten.
`alerts_platform_history_rows_dropped_total` counts that gap.

Some rows come from no check.
`copy_logs_alert_history_to_platform` and `copy_insight_alert_history_to_platform` copy a source stack's own alert history into the table, so it outlives the source's rows.
A copied row's evaluation key is `legacy:<row id>`, after the source history row it came from, so a rerun copies only the rows the table lacks, and a copy never shares a key or a deduplication token with a row the platform recorded.
Its condition and settings snapshots are empty, because the source kept no snapshot of what it checked against and today's settings would read as the ones the check ran under.
It has no firing start, so delivery never reads a copy as the opening of a firing it resolves.
These rows go through `insert_backfilled_events`, which raises on a ClickHouse failure, because a copy that dropped rows silently would report history that never landed.

`platform_alert_events` is a plain `ReplicatedMergeTree`, because every row is a distinct check
and nothing supersedes anything.
A `ReplacingMergeTree` would have made every count over the table wrong on any part a merge had
not reached, and ClickHouse never promises a merge will run.

ClickHouse has no unique constraint, so the insert carries an `insert_deduplication_token` naming
the batch by its contents.
A retried batch arrives under a token the engine has already seen and is dropped.
A reader still deduplicates on `(configuration_id, alert_id, evaluation_key)`, because the token only covers a retry
of the same batch and the engine only remembers a bounded window of them.
The key needs the configuration, because every configuration-wide row has the nil `alert_id` and alerts on one schedule share evaluation keys.

`labels` is empty for an alert that does not group.
For a grouped alert it is the group's identity, not the alert's filter scope; service and severity live in
`source_config_snapshot`, which is where a message should read them.

### A mute holds the announcement, not the check

A snooze and a schedule restriction both mute. Neither stops a check.
The alert evaluates on its cadence, transitions as its data says, and records what happened; only the
announcement is held. `enabled=False` and BROKEN are the only states that stop a check.

This is how a muted alert keeps telling the truth. Under the older behavior an incident that started and ended
inside a quiet-hours window left no trace at all, and the alert's state stayed at whatever the last check before
the window decided.

The semantics arrive as `AlertPolicy.mute_gates_notification_only`, which the platform's
`PLATFORM_LOGS_ALERT_POLICY` sets and production logs does not. The two stacks therefore disagree about a muted
alert on purpose, and a comparison against the logs stack has to expect it.

Three consequences worth stating:

- `update_last_notified_at` is held with the announcement, so the cooldown keeps measuring real notifications.
  An alert is never gated by a send that did not happen.
- A mute holds FIRE and RESOLVE only. ERROR and BROKEN describe the alert's health rather than its condition,
  and BROKEN stops future checks, so an announcement held there would never be released.
- `next_check_at` stays on the cadence through a blocked window. Parking it at the end of the window is what the
  older skip behavior did, and it also made every restricted alert for a team come due in the same minute.

`AlertCheckOutcome.muted_notification` carries what was held, and
`alerts_platform_notifications_muted_total{source,reason}` counts it by `snooze` or `quiet_hours`.

### Incident edges ignore cooldown and mute

A paging destination such as PagerDuty holds an incident open until it receives a resolve, so it needs one
resolve for every trigger. Cooldown and mute hold back announcements while the state still moves, so a paging
destination cannot follow announcements.

`decide_incident_action` in `facade/lifecycle.py` reads the state before and after a transition: entering a
firing is a trigger, leaving it for any reason is a resolve. It shares its firing rule with
`decide_firing_episode`, so a policy that parks a firing alert in SNOOZED keeps its incident open there, and
a snooze under any other policy ends the firing and resolves the incident.
The legacy logs stack's `incident_edge` wraps the same rule.

- The source decides the action under its own policy and puts it on `AlertDeliveryRequest.incident_actions`,
  keyed by grouping key, because the history row does not record the policy.
- The source sets an action only when the alert can reach an incident manager: one of its own destinations
  subscribes to its incident events, or any enabled team route reaches an enabled PagerDuty or incident.io receiver.
  The route check is team-wide and ignores labels, because each group routes on labels the source does not know when it decides.
  It fails open when the routing flag cannot be read, since a dropped resolve leaves an incident open.
  An alert that can reach no incident manager starts no extra delivery.
- A source sends a delivery whenever a check announces or moves a firing. A delivery that exists only for its
  incident actions has `sends_messages=False`, and none of its rows reach a message destination.
- `announcement()` also returns the held CHECK row of a group in `incident_grouping_keys`.
- A mute never holds an incident edge: a fire inside quiet hours or a snooze triggers the incident.
- Delivery routes each action to the event id in `event_ids_by_incident_action`, which only an incident
  manager destination subscribes to. A message destination never sees an incident action.
- The PagerDuty transport sends a trigger or a resolve with the `dedup_key`
  `<configuration_id>:<grouping_key>:<episode_started_at>`, so a resolve closes the incident of its own
  firing episode. It names the platform in `source`, because a team on the pilot also gets the HogFunction
  path's incident.
- The incident.io transport sends only incident actions, as `firing` and `resolved` events.
  Its `deduplication_key` is the PagerDuty `dedup_key`, so a resolve closes the alert of its own firing episode.
- A routed incident receiver hears every trigger and resolve of the groups its routes match, whatever event kinds
  the route lists (`deliver_routes` in `delivery/routing.py`).
  If the routing flag cannot be read while such a route exists, delivery raises and the activity retries.
  A delivery without incident actions skips the routes instead.
- An insight alert announces no resolve, but it still sends incident actions for an alert the platform owns.
  A PagerDuty destination on `$insight_alert_incident_opened` and `$insight_alert_incident_closed` opens and resolves its incident.
  One on `$insight_alert_firing` keeps its HogFunction, which only triggers.

A fire a mute swallowed is still owed an announcement.
`_firing_is_unannounced` in `facade/lifecycle.py` decides that, and its docstring holds the rule.
Without it an alert reaches the end of its quiet hours already FIRING, and `renotify_while_firing`
is false, so nobody is ever told.
A recovery that happened entirely inside a mute is not announced when the mute lifts, which is what
Datadog does and what a person muting an alert expects.
Production logs gets the same reset on snooze expiry, by way of the SNOOZED branch in
`evaluate_alert_check`; under mute semantics the state is never SNOOZED, so the reset needs its own
signal.

### Evaluating and writing are separate activities

`evaluate_logs_alerts_activity` reads and decides; it writes nothing.
It is a sync `def`, so Temporal runs it on the worker's own activity executor and the thread it blocks is a slot Temporal is accounting for.
An async activity handing the work to its own thread pool releases its slot the moment the activity times out, while the thread stays on a query Temporal can no longer see.
Being sync also means Django's connection recycling is the activity's own job, which `@close_db_connections` does for it.
The workflow then calls `alerts_platform_record_outcomes`, the platform's own activity, which persists the batch.
Order matters more than the split does: Temporal holds the deliveries the batch decided on before any write
can advance a schedule past them, so an attempt lost between the two costs its queries and nothing else.
A source starts the write by name rather than importing it, so the products stay apart.

The write is safe to run twice. An attempt that commits leaves every configuration due after the cutoff,
and a replay skips those rows rather than advancing them again and skipping a cycle.
It runs in one transaction, so no alert is marked as notified while its schedule still says the check is due.

`MAX_DELIVERIES_PER_CYCLE` bounds an outcome together with the delivery it belongs to.
Recording an outcome whose preview the batch cannot carry would leave an alert firing with nothing announcing it,
and a firing alert does not fire again. Dropping the pair leaves it due, the way a truncated cohort already behaves.
`alerts_platform_deliveries_deferred_total` counts them.

Cohorting, the batched ClickHouse query, projection routing, the byte ceiling and ingestion-freshness gating
all come from the existing logs code, so a preview says what production would have sent.

### The query budget sits under the activity timeout

Four bounds, largest first: the logs binding's `evaluation_timeout` (75s) over the source's `EVALUATION_BUDGET` (62s) over `EVALUATE_START_TO_CLOSE` (30s) over `BATCH_QUERY_BUDGET_SECONDS` (25s) over `MAX_QUERY_SECONDS` (20s).
Temporal bounds an attempt by whichever of start-to-close and schedule-to-close expires first, so schedule-to-close is derived as start-to-close plus a queue tolerance rather than written as a literal.
A literal close to start-to-close lets queue time shorten the run below the query budget, which is the same inversion arriving by another route, on exactly the load that causes queueing.
`test_the_evaluation_timeout_ladder_holds` asserts the whole ladder in one place.
The order is the point. ClickHouse has to be what ends an overrunning query: with the activity timeout below the query's own limit,
the activity times out while the cluster is still running the query, the attempt's thread stays on it, and the retry starts an identical query alongside the first.
Above it, a slow query arrives as one failed cohort the batch reports and the rest of the batch continues.

A batch can run several cohort queries one after another, so a single per-query limit does not bound the batch.
Each query is given the time left before the batch deadline, capped at `MAX_QUERY_SECONDS`; below `MIN_QUERY_SECONDS` no further query starts
and the cohort keeps its due time, counted in an `unqueried` log line.
The budget covers the cohort queries only. The per-alert destination lookup is outside it, so a wide fan-out can still spend the activity's own timeout.
The cap reaches ClickHouse as `max_execution_time` on `BatchedAlertCheckQuery`, with `timeout_overflow_mode` set to throw,
because a partial count could resolve an alert that is actually breaching.

Delivery previews carry a list of group transitions with one entry and an empty grouping key.
Logs does not group yet; the list is the shape that lets fan-out change the evaluation and nothing downstream.

### Metrics

The path emits through Temporal's own meter, so every series carries the worker, queue and activity attributes
the runtime attaches. `products/alerts_platform/backend/temporal/metrics.py` holds them and a source reaches them through
`facade/platform_metrics.py`.

| Metric                                                    | What it answers                                                                                                                                                                 |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `alerts_platform_checks_total{source,outcome}`            | How many checks the platform decided, and what they decided                                                                                                                     |
| `alerts_platform_state_transitions_total{source,from,to}` | Which transitions it reached                                                                                                                                                    |
| `alerts_platform_deliveries_previewed_total{source}`      | How many deliveries it recorded instead of sending                                                                                                                              |
| `alerts_platform_deliveries_deferred_total{source}`       | How many the payload bound left for a later tick                                                                                                                                |
| `alerts_platform_outcomes_recorded_total`                 | How many decisions reached the tables                                                                                                                                           |
| `alerts_platform_batch_duration_ms{source}`               | What one batch key costs                                                                                                                                                        |
| `alerts_platform_scheduler_lag_ms{source}`                | How far past its due time a check was evaluated                                                                                                                                 |
| `alerts_platform_discovery_omitted_total{source}`         | How many due batch keys a tick left out under the discovery limit                                                                                                               |
| `alerts_platform_tick_duration_ms{deadline_reached}`      | How long a tick ran from its scheduled minute. Past 60 s, the schedule skips the next tick                                                                                      |
| `alerts_platform_tick_start_delay_ms`                     | How late a tick's first workflow task ran after its scheduled minute                                                                                                            |
| `alerts_platform_tick_keys`                               | How many batch keys a tick's discovery found due, including those its limits left out                                                                                           |
| `alerts_platform_tick_schedule_actions{outcome}`          | The tick schedule's lifetime counts of started, overlap-skipped and late-dropped ticks, pushed every 5 minutes. A rise in `skipped_overlap` or `missed_catchup` is a lost tick  |
| `alerts_platform_checks_deferred_total{source}`           | How many checks a full evaluation pool turned away. Insight counts each check once per tick, however many times it polls. Logs counts a batch's checks once, after its last try |
| `alerts_platform_pool_free_slots{source,pool}`            | How many slots an insight pool (`evaluation` or `chart_render`) had free at each admission attempt. A batch that waits on a full pool adds a sample every poll                  |
| `alerts_platform_check_missed_ticks{source}`              | How many whole ticks an admitted insight check waited past its due tick. Checks at 2 or more are also logged with their team and configuration id                               |
| `alerts_platform_checks_unfinished_total{source}`         | How many admitted insight checks reached no outcome                                                                                                                             |
| `alerts_platform_history_rows_dropped_total{source}`      | How many check rows a failed history write lost                                                                                                                                 |

Histogram buckets are registered in `posthog/temporal/common/worker.py`; a histogram missing from
`ALERTS_PLATFORM_LATENCY_HISTOGRAM_METRICS` gets Prometheus defaults instead.
Every call site goes through `safe_record`, so a metric failure cannot fail a check.

### Seeding the shared tables

`PlatformAlertConfiguration` starts empty, so discovery finds nothing and no evaluation runs until configurations are copied in.
Run the copy once per environment from any pod that carries the application image and a database connection:

```bash
python manage.py backfill_platform_alert_configurations
```

Pass `--team-id` to copy one team's configurations only.
Pass `--sample-percent` to copy a sample of teams. Logs samples whole teams, not alerts, because one query checks a cohort of a team's alerts, so a sample of alerts spread across every team costs nearly as many queries as copying all of them. The sample is chosen by team id, so a rerun copies the same teams and a larger percentage only adds teams.
An alert the copy rejects is logged and counted as failed, and the run carries on.
A copy the platform owns is the alert itself. Every edit, from the logs API or the platform's, writes the copy, and its check evaluates the copy as stored without reading the logs row.
A copy the logs stack still owns is a seed, not a sync.
Each of its checks reads the logs alert's current filters, threshold, window, N-of-M, cooldown, quiet hours and snooze, so an edit counts from the next check without a rerun.
It switches itself off on its next check when its logs alert is deleted or disabled.
A new logs alert gets its copy when the logs API creates it, and the platform owns it from the start, unless the alert belongs to an environment.
A second run updates rather than duplicates, because `legacy_configuration_id` carries the row each copy came from.
A second run of either backfill, logs or insight, leaves an enabled copy's `next_check_at` alone unless it has none yet or its cadence changed, because the platform owns its schedule once the row exists. The logs product parks its own next check at the end of quiet hours, while the platform checks through them and only mutes. A new or re-enabled copy still takes the source's due time, which spreads a large copy's first checks the way the source spreads them.
Each run also copies the logs alert's snooze onto its platform alert row, so a snoozed alert stays silent, and an alert unsnoozed since the last run is unsnoozed here too.

Insight alerts are copied the same way:

```bash
python manage.py backfill_platform_insight_alert_configurations
```

It copies every insight alert, on every cadence.
A real-time check gets production's real-time budget: a 7-minute evaluation with one retry inside it.
An AI or forecast detector check runs on the AI queue, whose worker holds the AI gateway credentials, with production's retries: a check whose gateway call reaches no result is retried, and only its last attempt records the error.
A paused check is not retried. An AI detector check pauses for a withdrawn rollout or consent, or for no AI credits left. A forecast detector check pauses for a withdrawn rollout or consent, a gateway 402 or 403, or no usable gateway. A paused check records an errored check and leaves the alert enabled, as production does.
An AI detector alert runs `AI_DETECTOR_ALERT_POLICY` on both stacks, so it announces a firing once and stays quiet until a clear check ends the firing.
Production marks each quiet firing check with `firing_not_renotified`, so the investigation safety net and the cutover do not treat it as a held notification.
Every other check gets one 12-minute attempt.
AI and forecast detector checks call the AI gateway on both stacks while both run, and each call is billed to the project, so the backfill leaves those alerts out.
Pass `--include-ai-detector` to copy both kinds, with `--team-id` or `--ids-file` for an internal project, until the insight cutover.
An AI or forecast detector alert created or turned back on later waits for the next backfill run with the flag.
A copy the insight stack still owns is switched off at its next check, whatever its detector, because the insight cutover is final and its alert's edits no longer reach it.
The AI queue's worker needs `CLICKHOUSE_ALERTS_PLATFORM_INSIGHT_USER` and its token file too, or those checks query as the worker's own ClickHouse user.
Run it only after the evaluation worker's chart sets `CLICKHOUSE_ALERTS_PLATFORM_INSIGHT_USER` and its token file.
Insight checks tag their queries with `ClickHouseUser.ALERTS_PLATFORM_INSIGHT`, a user of their own, so the parallel run never takes from the per-user budget of the user that production insight alerts query as.
Without that env the tag resolves to the worker's default user, which other workloads on the same servers already push against its concurrent query limit.
Logs checks use their own user, `alerts_platform_logs`, on the logs cluster.
Traces checks use `ClickHouseUser.ALERTS_PLATFORM_TRACES` (`alerts_platform_traces`), also on the logs cluster. The worker needs `CLICKHOUSE_ALERTS_PLATFORM_TRACES_USER` and its password or token file, or those checks query as the logs cluster's own user.
Logs checks also wait for room in a fleet-wide pool of batches, `ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES` (default 5). A batch runs its cohort queries one after another, so this bounds the parallel run's concurrent logs queries however many teams are copied. A batch the pool turns away waits on a workflow timer and tries again for up to 20 seconds, so it usually still runs within its own minute. The wait holds no worker slot, because it is a timer in the workflow rather than a sleep in the evaluation activity. A batch still without a slot after that keeps its due time and a later tick picks it up, so a pool that is too small shows up as scheduler lag for `source=logs` and as `alerts_platform_checks_deferred_total{source="logs"}`.

Two pools bound insight checks:

- `ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS` caps the queries that run in ClickHouse at once. A check holds one of these slots only while its query runs. A check that gets no slot within 45 seconds records nothing and stays due for a later tick. A stored series values shadow comparison takes a slot of its own after the check is recorded, without waiting, and is skipped when none is free. Shadow comparisons hold at most a fifth of these slots, rounded down, so the rest stay free for checks. A cold build runs under its precomputation job ID. If the comparison's attempt times out, the in-flight INSERT can finish within the build deadline and its result can serve other checks.
- `ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHECKS` caps the checks admitted at once, and defaults to the query cap. An admitted check also locks itself, so a later run never starts the same check while it runs. An admitted check holds an evaluation worker slot until it ends, including while it waits for a query slot, so keep this cap inside the workers' activity slots.

Each worker reads both caps from its own environment, so set them to the same values on every worker that runs insight checks, the AI detector worker included.
A batch refills the check slots its finished checks free, in rounds within its tick, so the caps limit concurrency rather than checks per minute.
`ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK` bounds how many teams' batches start each minute. Sixty times its value must cover the batch keys due per hour. Otherwise the checks due at the top of the hour start later and later, while ClickHouse stays idle.
Raise the query cap from its default of 10 only while the daily count of refused queries, `exception_code = 202` in `query_log`, stays flat for `alerts_platform_insight`. Do not size it from per-second concurrency, which overcounts because short queries that run back to back inside one second read as concurrent. Code 202 also covers the server-wide limit, so a rise is a reason to look rather than proof that the cap caused it.
Scheduler lag for `source=insight` and the `capacity` skip reason on the skipped-check counter show a pool that is too small. Capacity skips mean ClickHouse refused the query for load.
The platform's insight queries carry a `client_query_id` that starts with `alerts-platform-insight:` in `query_log`.

The stored series values shadow, behind the `alerts-series-values-precompute` flag, has a rollout condition of its own.
Keep the flag at 0% until every evaluation worker runs the code that starts these comparisons, and turn it off before rolling that code back.
A worker on older code records a check without starting its comparison, and a worker on newer code then fails to replay that workflow's history.
A comparison runs after its check is recorded and the check's deliveries have started, in a workflow of its own on the evaluation queue, so a notification never waits for it.
While it builds, it holds an evaluation worker's activity slot, for up to `SHADOW_BUILD_BUDGET_SECONDS` plus `SHADOW_READ_MAX_SECONDS`.
It runs once, so a worker that shuts down loses only that comparison.
Watch the evaluation workers' activity slots when the flag widens.

Serving stored series values to checks is a separate rollout, behind the `series-values-serve` flag.
Product analytics owns both flags and decides for each check whether it is served, compared or run on events only.
The alert code does what that decision says.
A check is served only when the flag is on for its project and the flag's payload lists every filter kind its query uses.
The payload also gives `settled_hours`, for example `{"kinds": ["event_name"], "settled_hours": 6}`.
A stored day is read only when it was built at least that many hours after it ended.
A check reads the stored days from the start of its range up to the first day that is missing or was built sooner, and reads the rest from events.
It then records `partly_served`, and `not_served_reason` says why the rest was not stored: `not_ready` or `not_settled`.
Where `alerts-series-values-precompute` is on for the project, a partly served check still starts a comparison, because the comparison is what builds the missing days.
That comparison records `served` and counts no buckets, because its reference already holds the stored days the check read.
With the flag off no comparison starts, so turning the flag off stops every comparison and its build.
A check whose range reaches today reads the day that ended at the last midnight UTC.
That day ended less than 24 hours ago, so a value of 24 or more always leaves it on events.
With a lower value, a comparison must first rebuild that day at least `settled_hours` after midnight UTC.
The check can then be served for its whole range until the next midnight UTC.
A payload without `kinds` or without `settled_hours` serves nothing.
A stored count belongs to the types of the properties its filter reads.
After one of those types changes, the counts stored under the old type are no longer read, and a comparison builds new ones.
Serving never builds stored values.
Only a comparison builds them, so keep `alerts-series-values-precompute` on wherever serving is on.
A check served for its whole range is not compared.
It records the outcome `served` on the comparison event.
A check that was not served although serving is on records the reason in `not_served_reason`.
A check answered from the serving cache records the outcome of the check that filled the cache, which is stored with the cached result.
A cached result stored without an outcome records `unknown_outcome` and is not compared.
The comparison event is recorded when either flag is on for the project.
A comparison of a threshold alert also records whether serving would have changed the check's decision.
It first works out which buckets a served check would have read from stored values, by the rule above: the days from the start of the range that were stored and settled before the comparison built anything.
`settled_hours` comes from the `series-values-serve` payload when that flag is on for the project, and is 6 otherwise.
It then runs the alert's own decision on the stored values for those buckets and the check's values from events for the rest.
`decision_changed` says whether that decision differs from the one the check made.
A breach of the other bound counts as a different decision, so a check that breached its upper bound and would breach its lower bound records a change.
The event does not record the check's own decision.
`as_served_buckets` counts the check's days that a served check would have read from stored values, and `as_served_settled_hours` is the `settled_hours` used.
A day bucket in a project that is not on UTC can be read partly from stored values and partly from events.
The comparison tries that bucket both ways, and `decision_changed` is true when either one changes the decision.
When one try breaches the lower bound and the other breaches the upper bound, at least one of them differs from the check's decision, so that counts as a change.
That is an estimate, because the comparison has no hourly values for the bucket, so `as_served_split_bucket` marks those comparisons.
When that bucket has no stored value yet and the alert compares it, the decision cannot be replayed.
The replay does not ask whether the query's filter kinds are trusted, because its answer is what decides which kinds to trust.
A query with no filter kind is never served, whatever the flag trusts, so it records `not_served`.
`decision_changed` is empty when the decision is not known.
When the comparison tried to replay the decision, `decision_unknown` says why it could not.
`not_served` means a served check would have read none of the check's days from stored values.
`split_bucket` means the alert compares a bucket that would be read partly from stored values and has no stored value.
Any other value names the error that stopped the check's own decision from running again.
No replay is tried, and `decision_unknown` is empty too, for a detector alert, a check that was partly served, a comparison that is unavailable, and the shapes below.
A query with modifiers is never served, so its comparison records no decision.
A cumulative or smoothed insight records none either, because each of its values is built from several buckets.
A comparison whose stored read runs out of time records `unavailable` with the reason `query_timed_out`, like one refused for load, and is not reported as an error.
When a served read fails, the check runs again on events, unless the query was cancelled or refused for load.
Served results are cached apart from results on events, so turning the flag off returns checks to the events path at once.
A served check reads a stored day as it was last built.
Events that arrive after that build are missing from the count until the day is rebuilt.
Events deleted after that build stay in the count until then.
Choose `settled_hours` from how late events arrive.
With 24 or more, a check whose range reaches today is never served for its whole range, so it is still compared.

Both backfills first ran as parallel runs beside the logs and insight stacks' own checks, widened by `--sample-percent` in steps because a full logs backfill once hit ClickHouse's per-user concurrent query limit. The logs and insight cutovers ended both parallel runs.

Pass `--disable` to either backfill, with `--team-id` for one team, to switch its copies off.
Since the cutovers a copy is the alert itself, so this stops the alert's checks.
It keeps their rows, state and history. Checks already running finish.
Pass `--ids-file` to either backfill, with one alert id per line, to copy only those alerts or, with `--disable`, to switch only their copies off.
Running the backfill again turns them back on at the source alert's next due time.
An hourly alert on the platform checks on a UTC grid, where the insight stack checked it at the alert's creation minute.

## Evaluation fleet capacity

Every source in `SOURCE_BINDINGS` evaluates on `alerts-platform-evaluation-task-queue`, so all sources draw on one set of worker activity slots.
The fleet's slots are its pod count times `MAX_CONCURRENT_ACTIVITIES`.
The deployment's values set both for each region. Neither is a Temporal limit, so both can grow.

### What holds a slot

| Pool                  | Setting                                              | Default       | Holds an evaluation worker slot                                                   |
| --------------------- | ---------------------------------------------------- | ------------- | --------------------------------------------------------------------------------- |
| Insight checks        | `ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHECKS`        | the query cap | For the whole check, including while it waits for a query slot                    |
| Insight queries       | `ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS`   | 10            | None of its own: a query runs inside a check's slot                               |
| Insight chart renders | `ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHART_RENDERS` | 3             | While the export workflow draws the chart, up to the export's render timeout      |
| Logs batches          | `ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES`          | 5             | While the batch runs. The wait for a pool slot is a workflow timer and holds none |
| Metrics batches       | `ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES`       | 5             | While the batch runs. Slots are shared fairly between teams                       |
| Metrics queries       | `ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES`       | 5             | None of its own: a query runs on a thread inside its batch's slot                 |
| Traces batches        | `ALERTS_PLATFORM_TRACES_MAX_INFLIGHT_BATCHES`        | 5             | While the batch runs                                                              |

Billing and warehouse checks have no pool of their own. Their keys per tick bound them.

The pools that hold slots must fit inside the fleet's slots together, with room left for activities outside any pool, such as planning and recording.
A pool larger than its share does not fail loudly.
Its work waits for a worker while holding its pool slot, so the pool turns away other checks it had room for.
That shows as `alerts_platform_checks_deferred_total{source}` and as scheduler lag for the source.
When a source's pool grows, or a new source adds one, add it to this sum for every region first.

### Ways to grow

1. Add pods. Slots grow with the pod count, and the cost is each pod's CPU and memory request. This is the first choice.
2. Raise `MAX_CONCURRENT_ACTIVITIES`. Activity threads in one process share the GIL, and query parsing is CPU-heavy, so more slots per pod give each check less CPU. A region lowered this value for that reason, so raise it only while watching activity and workflow task latency.
3. Give a source its own queue and fleet when its checks hold a slot for minutes, as [the dispatcher section](#tick-loop-and-source-dispatchers) describes.
4. Stop holding a slot while waiting. Wait on a workflow timer, as the logs pool wait does, or run the slow work as its own workflow, so no activity blocks on it.

Chart renders are the open case for the fourth option.
A render activity holds a slot here while the export runs on another queue.
Sending the firing first and editing the chart into the Slack message afterwards would need no slot here. The late chart already does that when the render pool is full.

### Limits outside the fleet

More slots do not raise these limits:

- **ClickHouse.** Each source queries as its own user, so the user's concurrent query limit bounds the source's query pool, whatever the slot count. Size the insight query cap from refused queries, as the rollout steps above describe.
- **The export fleet.** A chart render runs as an export workflow on `analytics-platform-task-queue`. That fleet also runs other exports and autoscales on its own slot use, up to a maximum pod count. A larger render pool moves load there, so check its slot use at peak before raising the render pool.
- **The render browser.** The export draws the chart in Browserless, an external browser service with its own limit on concurrent sessions.
- **Snuffle.** Metrics checks send PromQL to Snuffle, so its capacity and the metrics ClickHouse cluster bound the metrics query pool. A batch runs up to `ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH` queries at once, each holding a query token, so the query pool and not the batch pool sets the load on ClickHouse.

### Sizing a new source

1. Write down what one check holds a slot for, and for how long.
2. Give the source a pool whose cap protects the system it queries.
3. Add the cap to the sum of slot-holding pools, and check that every region still fits. Add pods before raising a cap past the free slots.
4. Give the source its own queue if its checks hold a slot for minutes.
5. Watch `alerts_platform_checks_deferred_total` and scheduler lag for the source while its share grows.

## Occurrence registrar

Appearance alerts read the occurrence registry, `PlatformOccurrence`, and never a source's own store.
A source that detects new identities itself pushes facts with `record_occurrence`.
A source that only reports what it saw registers a feed, and the registrar records what the feed saw.

`alerts-platform-register-occurrences-schedule` starts `alerts-platform-register-occurrences` on the registrar queue every minute.
It uses SKIP overlap, a one-minute catchup window, a ten-minute execution timeout and one workflow attempt.
The workflow lists each source with a feed and each project with an enabled appearance alert on it, then reads up to eight projects at once.
Each project's activity reads span after span for up to 60 seconds, so a project that is far behind, such as one seeding its lookback, catches up over several runs.

The registrar runs on a worker of its own because a feed read is a ClickHouse scan that can take its whole query budget.
On the evaluation queue, that scan would hold a slot a check needs.
A read the feed cannot finish halves the span the project's cursor keeps, down to five minutes, and a read that finishes doubles it back.
So a busy project still advances, and a failed run records nothing but leaves the next run a smaller read.

A check reads facts by when the registrar recorded them, not by when they happened, so a fact recorded late is still read by the next check.

## Held deliveries

A source can hold an evaluation's delivery instead of starting it, for example while an agent investigates a firing.
It puts the request on `PlatformAlertOutcome.held_delivery` with a reason and a deadline, and leaves it out of the deliveries it starts.
`record_outcomes` writes the hold to `PlatformAlertDeliveryHold` in the same transaction as the outcome.

`release_hold` in the facade stamps a hold once, under a row lock.
It returns the request only for a release with `send`, and only to the releaser that won.
That releaser starts the delivery with `start_deliveries`, so the delivery keeps its usual id, then calls `record_hold_delivery_started`.
A retry from the same releaser gets the request back. Another releaser gets nothing.
`reschedule_hold` moves an unreleased hold's deadline.
`deliver_evaluation` also refuses an evaluation whose hold is unreleased or released with `suppress`.

`alerts-platform-release-expired-holds-schedule` starts `alerts-platform-release-expired-holds` every minute on the delivery queue, with SKIP overlap and a 5-minute execution timeout.
The workflow finds up to 200 holds past their deadline, releases each with `send` as the safety net, and starts their deliveries.
It re-reads each hold's deadline and configuration under the row lock, so a hold rescheduled after the find stays held. It skips a hold another transaction has locked, and a later run finds it again.
It also starts any released send whose delivery nobody recorded as started 5 minutes after the release, so a releaser that failed between the release and the start still delivers. It starts those with `ALLOW_DUPLICATE_FAILED_ONLY`, so a delivery that completed and lost only its start mark does not run again.
`alerts_platform_holds_expired_total` counts only holds a run released at their deadline, not recovered starts or retries.
It stops adding requests once they would outgrow one activity payload, and leaves the rest for the next run.
It suppresses, rather than sends, the hold of a disabled configuration, so turning the alert back on never sends an old firing. It still sends a hold whose alert went back to its source, because the request records the owner at check time.
The find step also deletes holds older than 90 days, which is how long the history rows they annotate live.
A rise in `alerts_platform_holds_expired_total` means a source holds deliveries and does not release them.

## Postgres connectivity probe

Each evaluation activity issues one explicit `SELECT 1` and checks for `(1,)` through Django's `default` main writer connection.
It inherits runtime credentials and connection/pooler settings without overrides, new aliases, or a separate pool.
It does not use replicas, persons services, or application tables.
One probe per tick means one intended activity attempt, not exactly-once SQL execution.
Connection setup and transaction control can issue additional statements.

The probe uses `execute_with_timeout(1000, database="default")` for a one-second transaction-local statement timeout.
The transaction commits on success and rolls back on failure, so the timeout does not persist on pooled connections.
Connection acquisition, SQL, and force-close cleanup run in the same executor thread, outside the default thread-sensitive executor.
`close_db_connections` closes initialized connections without a cleanup health-check query after failure.

Django `OperationalError` and `InterfaceError` become a sanitized `AlertsPlatformPostgresProbeFailure` activity failure.
Evaluation starts delivery after that failure or an activity start-to-close/schedule-to-close timeout.
Cancellation and unrelated errors propagate without starting delivery.
This handoff requires the parent and its worker to remain available; termination before child startup is not covered.

A successful evaluation workflow does not prove that the database probe succeeded.
Activity success/failure logs and attempt duration remain separate from delivery outcomes; #97445 owns lifecycle telemetry.
Activity duration includes executor wait, connection setup, transaction work, and cleanup, not just SQL execution.
On activity timeout, the replay-safe workflow log records an unknown database outcome and continuation to delivery, without a completed query duration.
A late activity completion does not replace that timeout observation.

The SQL timeout does not cover connection acquisition or pooler waiting.
Temporal's activity bounds limit the workflow's wait, but timeout or cancellation cannot kill a running database thread or guarantee SQL has stopped.
Cleanup runs when that thread finishes; this probe does not change connection defaults or add a watchdog.

Before production rollout, deployment owners must verify the runtime database identity and main writer route in dev using the deployment's credentials.
Verify a successful probe, statement timeout and transaction reset through the configured pooler, and delivery continuation after failure or timeout.
`SELECT 1` alone does not verify the intended database identity, application grants, schema, or write readiness.
These tests do not replace deployment verification.

Worker registration does not deploy workers. The dev schedule sets the orchestration workflow's
50-second execution timeout; manually started workflows must set their own timeout.

## Activity logs

The evaluation and delivery queues use an activity-only interceptor that emits `alerts_platform_activity_started` and `alerts_platform_activity_finished` through the shared write-only logger.
Discovery has SDK metrics and traces but does not use this logging interceptor.
The shared logger's async methods keep log processing and writes off the activity event loop.
Each retry emits its own start and finish events.
The shared logger supplies `activity_id`, `activity_type`, `attempt`, `task_queue`, `workflow_id`, `workflow_namespace`, `workflow_run_id`, and `workflow_type`.
Finish events add a monotonic `duration_ms` and an `outcome` of `success`, `failure`, or `cancellation`.
Start, success, and cancellation events use INFO; a failed attempt uses WARNING and includes only the exception class in `exception_type`.
A failed attempt does not mean the workflow has exhausted its retries.

When a valid OpenTelemetry span is active, both events include hexadecimal `trace_id` and `span_id` fields.
The interceptor does not log inputs, headers, exception messages, or locals, and does not capture exceptions separately.
Telemetry errors cannot replace an activity's result, exception, or cancellation.
Cancellation before the activity starts still propagates; cancellation while writing its finish log cannot replace the completed activity's outcome.
Evaluation and delivery workflow logging are unchanged.

## Metrics

The shared worker exposes these SDK histograms with `task_queue` labels:

- `temporal_activity_schedule_to_start_latency`: time from the current attempt's scheduling to its start. Earlier attempts and retry backoff are excluded.
- `temporal_activity_execution_latency`: worker-side execution time for an attempt, including interceptor overhead. This is not an end-to-end evaluation or delivery duration.

Both histograms use milliseconds and the SDK's default buckets.
Prometheus exposes their `_bucket`, `_sum`, and `_count` series.
Native metrics retain the `temporal_` prefix. The `alerts_platform_` prefix is the convention for the platform's own custom metrics.
Do not add workflow or run IDs as metric labels.

A worker killed before completion cannot emit a finish log or execution sample.
Activities that never start produce no worker-side timing sample.
Missing finish events are not evidence of success.

## Tracing and deployment verification

All three deployments must set `TEMPORAL_OTEL_PLUGIN_ENABLED=true`, a nonempty `OTEL_SERVICE_NAME`, and the appropriate OTLP gRPC exporter configuration.
For example, configure `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` for the collector and any required credentials or TLS settings.
The shared startup command initializes Temporal's replay-safe provider, and the client registers `OpenTelemetryPlugin(add_temporal_spans=True)`.
Do not add the legacy tracing interceptor or another provider.

The activity logs use the plugin's active attempt span.
Orchestration, evaluation, child delivery, and their activity spans retain their trace relationships even when delivery runs after evaluation finishes.
Retries have separate activity attempt spans.

Tests verify local logging, queue-labelled SDK metrics, and trace relationships without an application database or an external collector.
Charts rollout must separately configure all three deployments and verify Prometheus scraping and delivery to the tracing collector.
This change does not configure deployments or dashboards.

## Missed checks and the check SLO

Per-path counters (`checks_skipped`, `checks_deferred`, `checks_unfinished`) only see the early returns someone thought to count.
Two signals catch a missed check whatever held it back:

- `alerts_platform_configurations_overdue{source, owner}` is pushed by the inventory every tick.
  It counts enabled configurations that are not BROKEN and whose `next_check_at` is older than their grace.
  The grace is twice the check interval with a 2-minute floor, or a fixed 2 hours for a calendar recurrence.
  The same push carries `_unscheduled` (no `next_check_at`), `_oldest_due_seconds`, and `_broken`.
- `alerts_platform_check_completion_lag_ms{source}` is recorded by `record_outcomes` after its transaction commits, once per configuration it wrote.
  It measures wall time from the due time to the commit, for every source, so a source that records no scheduler lag of its own is still measured.
  A replay that writes nothing adds no sample.

The SLO, measured over 1 hour:

- p90 completion lag is at most 60 seconds for logs, metrics, traces, and error tracking, and at most 300 seconds for insight.
- `alerts_platform_configurations_overdue{owner="platform"} == 0`.
  Source-owned configurations are listed too, but their due times belong to the source's own stack.

`checks_deferred` counts rediscovery events, not distinct late checks: a check deferred on three ticks counts three times.
Read lateness from the overdue gauge, not from that counter.

The alert rules for these signals are vmalert rules in the private PostHog/charts repo, in `alerts/specs/alerts-platform.yaml`.
All of them are `warning`.
