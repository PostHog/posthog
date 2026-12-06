# Workflows scenario runner

The scenario runner tests the Workflows and CDP delivery path end to end, under failure and under load.
It starts the real Node roles, drives traffic through production's intakes, breaks the stack on purpose with named valves, and judges the outcome against what the providers actually received.
Each run ends in one scorecard, so runs compare across commits.

This document covers how to run a card, the runner's modules and seams, the call path of one run, the contract at each seam, the scorecard schema, and how to provision the project that stores scorecards.
The code lives in `nodejs/tests/scenarios/`.
Where this document and that code disagree, the code is right and this document needs a fix.

## Run a card

On a worktree box with the `nodejs` package installed:

```bash
pnpm --dir nodejs exec tsx tests/scenarios/main.ts run smoke
```

- A card is an id, resolved to `nodejs/tests/scenarios/cards/<id>.yaml`, or a path to a YAML file.
- Several cards run one after the other on one stack: `main.ts run <card> <card>...`. Every card must load before any runs.
- `--profile <file>` runs the cards with a profile from outside the repository instead of the shipped `synthetic` profile. It keeps its own `name`, which the scorecard records as `profile_name`; the profile hash tells it from the shipped one.
- `--seed <n>` replaces the seed for the workload sample and seeded fault targets. Each card must declare `seedable: true`. Use a decimal integer from 0 to 4294967295. A pair uses the same seed for its control and faulted run.
- A profile's `alerts` block names an alert rules file, a label map and the rules to leave out, with paths relative to the profile. The runner evaluates them with vmalert and VictoriaMetrics on the local stack and on cloud run hosts. It records each transition with its value and its time since the drive and each valve, and reports each rule as evaluated, unevaluable with the selectors that matched no series, or excluded. It reports a gap for each failed read and each stretch where vmalert missed evaluations. A transition seen only after a gap also carries the latest time it can have happened, and a firing that may have come after the judge started does not count as fired. The profile hash includes both files' contents. Supply your own rules and label map.
- `--pair` runs each card twice on one stack: first a control, the same card, seed, profile and offered load with its valves removed and without the checks that need a fault, such as `bounced_suppressed`, then the card itself. The control's `card_hash` is the hash of the card it ran. `--pair` takes only cards that apply valves and judge `no_loss`, on the local target or on a run host whose run manifest asks for the pair. Locally it refuses a card with `pg.failover`, which runs only on a run host. Both scorecards carry the `pair_` properties of the scorecard schema, so a fault that lost a message reads apart from a load this setup did not pass. The attribution reads:
  - `fault` when the control passed and the faulted run failed `no_loss`.
  - `open` when the control failed, so the faulted run's result is not put down to the fault. A failed control reads `open` before any of the faulted run's checks below.
  - `unjudged` when the control or the faulted run did not judge `no_loss` or is `invalid`, its evidence or its saved scorecard could not be written, the faulted run did not run, applied no valve, or a valve was not observed, or the control did not offer every unit it targeted, since equal totals can hide a different traffic mix.
  - `none` when the control passed and the faulted run held `no_loss` with its faults observed.
  - A scorecard that cannot be saved turns its run `invalid`. The runner then reads the pair again, rewrites the other run's saved scorecard once, and publishes that reading on both scorecards. When that rewrite fails too, the other run turns `invalid` and its saved file keeps the first reading.
  - A message the control accepted and lost still fails the control's own `no_loss`. The pair records what each run offered and drained, and never states a capacity: that comes only from a separate fault-free sweep with an explicit pass criterion.
- `--target dev` runs a card from `cards/dev/` against the dev deployment at `https://app.dev.posthog.dev`, the only host its offers and dev reads go to. Offers go to capture v1 there, one event per request, and the runner reads the receipts back through the query API. It needs `DEV_TARGET_OFFERS_TEAM_ID`, `DEV_TARGET_OFFERS_TOKEN`, `DEV_TARGET_WORKFLOW_ID`, `DEV_TARGET_RECEIPTS_TEAM_ID`, `DEV_TARGET_MONTHLY_RUNS`, the workflow runs the offers organization may use in a month, and `DEV_TARGET_KEY_FILE`, a file only its owner can read that holds a personal API key. A dev card runs only `capture_webhook` traffic, at most 10 units a second, 2,000 units, and a 10-minute drive, with no parked flows and no liveness probe, and allows at least 5 minutes to converge, because receipts take minutes to become queryable. The loader refuses anything else before the first send.
  - The workflow triggers on `scenario_offer` events in the offers project. Its webhook captures one `scenario_receipt` event per offer into the receipts project, carrying the offer's `run_id` and `unit_id` properties.
  - The key reads the offers project, its workflow and the workflow's metrics, and runs queries in the receipts project. Before the first offer, the runner checks that the workflow exists and that `DEV_TARGET_OFFERS_TOKEN` is the offers project's token, so offers cannot land in another project.
  - Before the first offer, the runner reads the workflow's runs this month. It calls the run `invalid` when dev quota limited any of them, or when 2,000 more runs could pass `DEV_TARGET_MONTHLY_RUNS`. It counts this workflow only, so the offers organization runs no other workflow.
  - The offers project is on UTC, and the workflow has one exit action, no action with `on_error: abort`, and `exit_only_at_end`, so every run it triggers ends at that exit. A run counts as unfinished until then. The runner refuses to start while runs from the past hour are unfinished.
  - The runner stops offering at 2,000 units, whatever the card asks for. Capture's answer for each event is the intake's answer: a `drop` or a refused request counts against `refused_at_intake`.
  - `cards/dev/` holds `dev-smoke`, eleven offers at one per second, and `dev-ramp`, which ramps through 1, 2, 4 and 8 offers a second for 2 minutes each with `stopOnBreak`. Dev numbers say how this run went on dev; they are no measure of what production can take.
  - On a `stopOnBreak` dev card, the live judge of each step but the last also halts the drive when dev quota limited a run of the workflow, or when more runs are unfinished than the step offers in a minute. `ramp_broke_by` is then `target`. The halt keeps load off dev and is no bar: the last step is not checked, since the drive ends with it. The unfinished count is approximate, because the trigger and exit counts are read separately and a run can cross the window's start or be canceled; the 2,000-unit budget and the 10 units a second cap bound what it misses.
  - A dev scorecard has no `topology_hash`, since the runner reads no processes there.

For each card the runner prints its status and reason, its evidence directory, and whether the scorecard was recorded.

| Exit code | Meaning                                                                                                                          |
| --------- | -------------------------------------------------------------------------------------------------------------------------------- |
| 0         | `passed`                                                                                                                         |
| 1         | `failed`: an invariant broke, or the stack did not converge                                                                      |
| 2         | `invalid`: the run could not judge, or a card, the profile or the scorecard variables did not load                               |
| 3         | The scorecard variables are set and the scorecard was not read back. A run interrupted after the capture keeps its status's code |

With several cards the exit code is the highest of their codes.

**The runner owns the box's dev databases.**
Roles run against the dev `posthog` and `cyclotron_node` databases, and every reset deletes every unfinished job in `cyclotron_jobs`.
Do not run cards on a box whose dev stack holds work you want to keep.

**Several worktrees share one dev stack.**
Every worktree starts its compose services under the one `posthog` project, so they share one Postgres, one Kafka and one ClickHouse.
`hogli wait` only sees the stack its own worktree started, so from a second worktree the runner starts the stack again.

- Start the stack from a worktree only through `main.ts run`, never with `hogli up` by hand. A service's compose definition holds the absolute paths of the worktree that runs `up`, so a plain `hogli up` from another worktree recreates the running `db` container and kills the migrations and connections of every other worktree on it.
- The runner starts the compose services with `up --pull always --no-recreate`. A running container stays as it is, and a missing one is created from the current image. The runner prints the existing services it kept. It refuses to start, with a `StackNotReadyError` and exit 2, while a container of the project is not running, unless it is a finished one-shot job such as `kafka-init`, with restart policy `no` and exit code 0, which compose runs again as it is: a stopped container would start again with the mounts of the worktree that made it, even a removed one, and the volumes it had. It never decides from what runs, because two worktrees that start at once would both see an empty project. A kept container that stops after this check is started again by compose as it is. So the runner reads the kept containers' start times just before `hogli up` and again once `hogli wait` answers, and refuses the run with a `StackNotReadyError` when one changed, unless that container is a one-shot job that has finished again, with restart policy `no` and exit code 0. The check covers one start only: a later run finds the stack up and uses it without the check, so recreate the services the error names before you run again.
- So a change to an existing service's compose definition, such as its image, its environment or a new port, is not applied, and the card tests the old service. To apply it while you hold the stack, recreate that service yourself before the run, from your worktree, once its dependencies are up: `docker compose -p posthog -f docker-compose.dev.yml -f docker-compose.profiles.yml up -d --no-deps --force-recreate <service>`. `--no-deps` keeps compose from recreating the shared `db` with it. Recreate a stopped container the same way before the run, or start the whole stack with `hogli start` while no other worktree uses it. `hogli down` does not do it, because it leaves the compose services running.
- A stack whose ClickHouse or ZooKeeper container still keeps its data on an anonymous volume, from before the named volumes, is refused with a `StackNotReadyError`. `bin/start` copies that data to the named volumes and expects compose to recreate the containers on them, so a kept container would go on writing to the old volume. Start the stack once with `hogli start` while no other worktree uses it, then run again. The check reads whether the named volume exists, not what the container mounts, so a container left running or restarted on its old volume after the move is not caught.
- Before it starts a role, the runner waits up to 60 seconds for Postgres to answer with the migrated `posthog_hogfunctiontemplate` and `cyclotron_jobs` tables. When they are not there in time, the run stops with a `StackNotReadyError` that names the missing table, and exits 2. A cancelled run stops the wait.

**Evidence** stays on the box, under `$XDG_CACHE_HOME/posthog-scenarios/<run id>/` (`~/.cache` when the variable is unset), outside the repository:

| File              | Holds                                                                                                                                     |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `journal.json`    | Every unit the generator offered, the intake's answer, and what it expects                                                                |
| `truth.json`      | Every request the provider edge took or answered, and its answer; a request it read and dropped unanswered has status 0                   |
| `faults.json`     | The seed used, and each valve entry that began to apply: its dose, its timeline times, any error, and the unit ids an edge fault answered |
| `writer-cpu.json` | Each read of the Aurora writer's CPU for a writer CPU bar: its window, and a point a minute or why it has none                            |
| `counters.json`   | For a `counter_drift` card, the email counters read from ClickHouse, or why they could not be read                                        |
| `logs/<role>.log` | Each role's log lines from this run                                                                                                       |
| `scorecard.json`  | The run's verdict and its scorecard event, written before the runner publishes it                                                         |
| `live.jsonl`      | The run's phases, probe samples and valve timeline, appended every second, and each alert transition                                      |
| `alerts.jsonl`    | For a profile that names `alerts` and a run that reaches its judge, each alert transition, each gap in the evidence and each rule's state |
| `topology.json`   | The processes, consumer groups, databases and hosts the run's roles used                                                                  |

Each role also appends to one log across runs, `posthog-scenarios/<role>.log`.

The runner touches `live.jsonl` every second until it writes the run's `end` record, and stops when the run ends on any other path, so a file that stops changing without an `end` record marks a run that died.

Before the drive, the runner reads the topology again until every part a valve targets and every consumer group its roles run shows in it and two reads agree, for up to 30 seconds. A target that never shows makes the run invalid. A topology still changing at the deadline does not, because pooled sessions keep moving between roles on the cloud host, and the run records the last read. Databases come from the sessions each role holds open under its scenario session name.

### Run a card in the cloud

`cyclotron-failover-under-load`, `cyclotron-failover-at-scale`, `cyclotron-scale` and `cyclotron-breaking-point` get a full verdict only on a run host: a per-run cloud stack with its own Aurora cluster, a pooler, and one host that runs the card. A local run of one of them leaves part of the card unjudged, as the **Locally** line below says.
A controller on a person's machine starts the run and ends it:

```bash
pnpm --dir nodejs exec tsx tests/scenarios/cloud/main.ts run <cloud profile> <card id> [--seed <n>]
pnpm --dir nodejs exec tsx tests/scenarios/cloud/main.ts cleanup <cloud profile> <run id>
```

- **Who runs it:** a person with write access to the dev AWS account, on a machine with the `aws` CLI and the `nodejs` package installed. Not a worktree box.
- **Before the first run:** the dev baseline infrastructure is applied, and the cloud profile names a measured runner profile kept outside this repository.
- **Run host disk:** the host launches from the baseline's launch template, which sets its root disk and requires IMDSv2. The profile's `baseline` names that template by `hostLaunchTemplateId` and a version number in `hostLaunchTemplateVersion`, and `hostRootVolumeGb` repeats the template's root disk size, which prices the disk.
- **Which card:** a card id under `tests/scenarios/cards`, committed at the run's commit, because the host runs the cards of that commit. The controller reads the card at that commit and loads it with the runner profile before it leases anything, so a card that is missing there or does not load costs nothing. The run manifest names the card, and the host reads it from there.
- **Seed override:** `--seed <n>` requires the committed card to declare `seedable: true`. The controller puts the override in the manifest so both runs of a pair use it. The scorecard records the effective `seed` and its `seed_source`.
- **Which commit:** the controller runs only from a commit on master, because the run host installs only merged code. It asks git first: it fetches the commits of PostHog's master, without their trees or files, back to a day before the commit, into an empty scratch repository, and checks that the commit is an ancestor. The scratch repository shares nothing with the checkout, so the fetch leaves the checkout as it was and spends none of GitHub's API quota. Only a yes from git counts. When git cannot confirm the commit, the controller asks GitHub's compare API without a token. A rate-limited answer prints GitHub's message and rate-limit headers, waits for its `retry-after`, or for its reset when the quota is spent, or else a minute, never more than a minute, and retries once.
- **What a run does:** the controller admits the run against its cost cap and leases it for a fixed time. It creates the run stack, prepares the database, starts the card on the run host and waits for it. Then it tears the stack down and publishes the scorecard.
- **Run id:** a fresh UUID, or the value of `SCENARIO_RUN_ID` in the controller's environment, so a caller can know the id before the run starts. The caller gives a lowercase UUID v8, the version for ids a caller derives itself, one per run. The harness mints v4 ids for its own runs, local and cloud, so a given id never names one of them, and its scorecard never replaces theirs. Any other value refuses the run before the lease writes anything. A given id's lease writes `manifest.json` first, create-only, so a second lease on that id refuses and leaves the first run as it was. A lease that fails deletes only the expiry schedules it created, so a lease of the same id against another evidence bucket, which finds the schedule names taken, leaves the first run's schedules in place.
- **If the controller dies:** schedules registered before the first billable resource delete the stack. `cleanup` tears down a run by hand.
- **Snapshots made outside the run:** the run host keeps its run tag off its volume, so a schedule outside the run that snapshots the volume copies no run tag, and teardown never counts that snapshot. Teardown still judges the volume itself, by id: the controller records each of the host's volume ids under `host-volumes/` in the run's evidence once the stack is created, and teardown records any further volume the live host reports. A later `cleanup` reads those records, so it still finds a volume that outlived its host. A schedule that snapshots the whole host can copy the host's run tag onto its snapshots. Teardown counts a run-tagged EBS snapshot as made outside the run when it carries a tag key under `aws:backup:` or `aws:dlm:`, which only AWS Backup and Data Lifecycle Manager can set. It prints the snapshot and its maker, leaves it to the schedule's owner, and still judges the run. Any other run-tagged EBS snapshot is a leftover, so its run is `invalid` and keeps its stack-delete schedules.
- **Order of the first runs:** EU `current` first, as calibration: a run whose load is not admitted reports the baseline rates to tune the profile. Then US `current`, then both `historical-stress` profiles.
- **Each run:** one profile, one lease, one cap.
- **Pair:** a card with `pair: true` runs as a pair, the control and then the card under one lease, on one stack. The lease writes `pair: true` and a fresh `controlRunId` into the run manifest, and the host runs the card with `--pair`: the faulted run takes the manifest's `runId`, and the control its `controlRunId`. A runner refuses a manifest that asks for a pair without a `controlRunId` of its own.
  - The controller refuses the card before it leases anything when `--pair` would refuse it, or when the pair does not fit the lease less its teardown allowance. The pair counts the dev stack's first start once, at its 60-minute limit, and for each run its drive, its `convergeWithin`, and a fixed 15 minutes to reset, seed and upload, a reserve set by hand rather than from measured runs. It checks again before it starts the card, against the time the setup left, and calls the run `invalid` without starting it when the pair no longer fits. The cost estimate already prices the whole lease.
  - The controller expects exactly one control scorecard and one faulted scorecard, under those run ids, and calls the run `invalid` otherwise. When only the control's arrived, the status reason carries its pair reason, such as a restart its reset needs. It publishes the faulted scorecard, with the pair's attribution, and exits as the runner did, with the worse of the two runs, so an `invalid` control still exits 2. When a check of the controller's own finds the run `invalid`, the attribution reads `unjudged`; a runner's own attribution stays as it was. The reader capacity spans both runs, within the run's own window.
  - `pair` and `unpaired` stay out of the card hash, so a card that gains either keeps its history, and locally `pair` changes nothing without `--pair`.
- **Evidence:** the host uploads its evidence with a checksum manifest to the run's prefix in the evidence bucket.
- **Reader idle limit:** `readerAcu.idleMax` in the cloud profile is the highest ACU at which the reader still counts as idle. The controller refuses to run under a value below `readerAcu.min`, because no reader could pass it, and refuses a failover card under a value at or above `readerAcu.max`, because every reader would pass it. It still cleans up with that profile. The field is optional, so a profile without it still loads and runs other cards, but the controller refuses a failover card before it leases anything. The lease copies it into the run manifest as `readerIdleMaxAcu`, and `readerAcu.min` as `readerMinAcu`, and the host's `pg.failover` valve reads both from there.
- **Live log:** while the card runs, the host copies the run's `live.jsonl` to `live.jsonl` under the run's prefix, whole lines only, waiting 5 seconds between copies, and once more when the card ends. For a pair, the faulted run's log lands there, and the control's at `control/live.jsonl`. That last copy can land after the run is marked done, and teardown can cut it short, so the run's evidence is the complete log. A failed copy never fails the run, and each copy has a time limit. `SCENARIO_LIVE_COPY=off` in the host's environment turns the copy off, and the run behaves as it did before the copy existed.
- **Reader capacity:** a card with a `pg.failover` valve is judged on the reader's capacity around the failover request, T0. Only the 5 minutes right before T0 are judged. The run is `invalid` when a maximum or an average of one of them is above `readerAcu.max`, which no reader can reach, when the average of one of them is above `readerAcu.idleMax`, when its maximum or its average is under `readerAcu.min`, or its average is above its maximum, since a running reader cannot report either, when it has a maximum above the limit but no average, so nothing shows it stayed under the limit, when CloudWatch has no capacity at all for one of them, or when the minute right before T0 has no maximum. A maximum above the limit with an average under it is a short burst and passes. The scorecard's `acu_pre_t0_above_idle` lists every minute before T0 whose maximum or average was above the limit, and `acu_pre_t0_max` keeps the highest maximum before T0. `acu_after_t0_max` lists the reader's maximum for each minute from the minute of T0 to its last measured minute, with `null` for a minute CloudWatch left out, so it shows how the promoted reader's capacity climbed. `acu_pre_t0_avg` lists the averages of the 5 judged minutes, with `null` for a minute CloudWatch left out, and `reader_at_t0` reads `warm` when the average of the minute right before T0 is above the idle limit, `cold` when it is at or under it, and `unknown` when that minute has no average or the profile sets no idle limit. Both are kept when the run is `invalid` for another reason. A card whose `pg.failover` dose sets `warmReader: true` permits the failover at any valid reader capacity, so its run is not `invalid` for the idle limit; every other reason still holds, and `reader_at_t0` says whether the reader was warm. A card whose `pg.failover` valves disagree on `warmReader` is refused before the lease. Any cloud run, failover or not, ends `invalid` when CloudWatch's capacity answer is malformed, because its capacity read fails. The run controller and the `pg.failover` valve read that answer through one check: every series asked for comes back once with a `Complete` status and no `NextToken`, with one finite value of at least 0 per timestamp, and every timestamp is an ISO time on the read's one-minute period, inside the window it asked for, in ascending order. Both reads go through the AWS CLI, which follows `NextToken` itself and merges the pages, so the check sees the whole series; its `NextToken` refusal covers an answer that still carries one. The failover is measured onto the reader as it sits, not onto a reader at its minimum: the scorecard's `reader_acu_at_t0` is the reader's maximum ACU in the last full minute before the minute of T0, and the controller prints it. It is `null` when the run has no T0, when the runner's T0 falls outside the run, when CloudWatch has no maximum for that minute, or when the capacity read failed, which the controller prints as such. Other cards skip that judgment, and the reader's capacity still prices the run.
- **Enhanced Monitoring:** the stack monitors the writer every second and the reader at the production setting, so the failover card measures the reader as production runs it. The profile's optional `readerMonitoringIntervalSeconds` sets another reader interval: 1, 5, 10, 15, 30 or 60 seconds. The admission estimate prices each instance's monitoring logs at its interval.
  An older controller rejects a profile that sets `readerMonitoringIntervalSeconds`, so remove the field from the profile before you clean up a stack with an older controller.
- **Locally:** the failover card is `invalid` at its valve and the scale card at its CPU bar, because only a run host carries the run manifest. The local stack has no Aurora writer, so `writer_cpu_under` is not judged there. A local ramp still runs through its steps on its other bars and checks. It is `failed` when one of them breaks and `invalid` when all of them hold, and its status reason names the bar that was not judged.

### Seed sweep

Run `email-worker-killed-after-accept` once per seed as a pair. Run each pair to completion before starting the next.
Start with the card's default seed 8, then use 13, 21 and 34.
Version 3 killed the worker after the first SES acceptance once the trigger armed. Use it as the timing-picked baseline.
Version 4 waits for the first acceptance that qualifies under the seed, including when you omit `--seed`.
Eligibility is stable for a given seed, unit ordinal and attempt since the trigger armed. The order of qualifying requests can affect which send the trigger holds.
The sweep is judged when all four controls hold and each faulted run has a judged `no_loss` result.
Leave a seed open when its control fails or either run is unjudged.
For every seed, record the pair's verdict, whether the faulted run broke `no_loss`, which units the fault hit, how many times each was resent, and the unit and invocation ID counts.
Compare the hit units by ordinal across seeds and report whether the hit set changed. A resend with the same invocation ID reproduces that delivery fault.

## Glossary

| Term              | Meaning                                                                                                                                                                                                                                             |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Card**          | One versioned scenario: seed state, traffic, a valve schedule, the invariants that fail the run and the measurements it records. A YAML file.                                                                                                       |
| **Profile**       | The traffic rates and role settings a card runs with. The repository ships an invented `synthetic` profile; a measured profile is kept outside the repository and passed by path.                                                                   |
| **Traffic kind**  | One named way to offer units, such as `event_email`. It owns the flow it seeds and the deliveries it expects for each unit, so cards never list flows or expectations.                                                                              |
| **Generator**     | The runner's traffic driver. It seeds teams and flows and offers units through production's intakes.                                                                                                                                                |
| **Unit**          | One piece of work the generator offered: an event produced to Kafka, or one intake API call. Its id is `<run id>-<n>`, so a late delivery from another run never matches.                                                                           |
| **Delivery**      | One message a unit should cause, keyed by unit and action: one email or one webhook call.                                                                                                                                                           |
| **Valve**         | One named, dosed failure, such as `role.kill` or `ses.throttle`.                                                                                                                                                                                    |
| **Provider edge** | One HTTP server that stands in for every external provider: the SES API, a forward proxy, the SNS certificate host and a webhook receiver. It records what it received as the **truth**.                                                            |
| **Journal**       | The Judge's record of every unit: the intake's answer and the deliveries, skips or refusal it expects.                                                                                                                                              |
| **Converged**     | No job for the card's teams is unfinished in the hogflow and email queues, retries scheduled for later included, and every expected delivery has at least one record in the truth. Whether each delivery ended the right way is for the invariants. |
| **Invariant**     | A check that fails the run.                                                                                                                                                                                                                         |
| **Measurement**   | A recorded number. It never fails a run.                                                                                                                                                                                                            |
| **Status**        | `passed`; `failed`, an invariant broke; `invalid`, the run could not judge. Whether the scorecard was stored is reported separately.                                                                                                                |
| **Scorecard**     | One run's stored result: status, provenance and scalar results, written as one event. Evidence stays on the box.                                                                                                                                    |
| **Marker**        | The `SCENARIO_RUNNER` variable in the environment of every role the runner starts. It finds a crashed run's leftovers and tells the runner's roles from strangers.                                                                                  |
| **Stranger**      | A CDP process or a member of the events consumer group that this runner did not start.                                                                                                                                                              |
| **Target**        | Where a run executes: `local`, a worktree box, now; `cloud`, a prod-shaped slice in a cloud environment, later.                                                                                                                                     |

## Context

The runner reaches the stack only through seams that exist today, so it changes no production code:

- Every role boots by `PLUGIN_SERVER_MODE`, one process per mode, each on its own `HTTP_SERVER_PORT`.
- SES goes to `SES_ENDPOINT`, which the SES client in `email.service.ts` is built from.
- Every other provider, the SNS certificate fetch included, goes through `fetch` in `nodejs/src/common/utils/request.ts`, which sends every request through `HTTPS_PROXY` when `EXTERNAL_REQUEST_PROXY_TEAMS` is unset. Roles trust the edge's certificate authority through `NODE_EXTRA_CA_CERTS`.

**The clock is real.**
Every card declares `clock: real`.
Cards that advance delays, time windows, schedules and Cyclotron's due predicates need a scheduling clock, the first production change the runner will need (see [Follow-ups](#follow-ups)).

The runner is TypeScript inside the `nodejs` package and reuses the CDP test fixtures, such as `FixtureHogFlowBuilder` and `insertHogFlow`.
It borrows the personhog test harness's conventions: a journal, bounded convergence, failure injection as data, and known defects as gates.

## Modules and seams

```mermaid
flowchart TB
    CLI["main.ts run &lt;card&gt;..."] --> Runner
    Runner["Runner: up, run, down"] -->|load| Cards["Cards: load"]
    Runner -->|up, reset, health| Environment["Environment: up, reset, role, actuate, health, exits, down"]
    Runner -->|seed, drive| Generator["Generator: seed, drive"]
    Runner -->|start, releaseAll| Valves["Valves: start, releaseAll, timeline"]
    Runner -->|"open, converge, check, evidence, measure()"| Judge["Judge: open, record, converge, check, evidence; measure()"]
    Runner -->|scorecard properties| Scorecard["Scorecard: publish"]
    Generator -->|record| Judge
    Generator -->|events, intake calls| Roles["Node roles: one process group per CDP mode"]
    Valves -->|kill, freeze, drop connections| Environment
    Valves -->|faults| Edge["Provider edge: SES v2, proxy, SNS, webhooks, truth"]
    Valves -->|running_on_queue| Probe["Cyclotron probe: unfinishedJobs, runningJobs"]
    Environment -->|start, signal| Roles
    Environment -->|startEdgeProcess| Edge
    Roles -->|SES, HTTPS| Edge
    Judge -->|truth| Edge
    Judge -->|unfinished jobs| Probe
    Probe -->|SQL counts| Jobs[("cyclotron_jobs")]
    Scorecard -->|capture, read back| Store[("Scorecard project")]
```

Cards say what a run does, the Generator and Valves do it, the Judge decides, and the Scorecard keeps the result.
The Environment holds everything that differs between a local box and a cloud slice, and the provider edge runs the same in both places, so a card never knows where it runs.

| Module              | Seam                                                                                           | Owns                                                                                                                                                                               |
| ------------------- | ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Runner**          | `up`, `run(card)`, `down`                                                                      | The run lifecycle: reset, seed, drive with valves alongside, converge, judge, write evidence, publish. Watching dependency health and role exits during the run. The status.       |
| **Cards**           | `load`                                                                                         | The YAML schema (zod), the checks across a card and its profile, profiles, and the card and profile hashes.                                                                        |
| **Environment**     | `up`, `reset`, `edgeUrl`, `role`, `actuate`, `dependencyHealth`, `exits`, `groupLag`, `down`   | Starting the stack for one target, leftovers and strangers, applying profile settings, every actuation, restarting killed roles, dependency health, and recording role exits.      |
| **Provider edge**   | `startEdgeProcess`, `hold`, and HTTP: SES v2, CONNECT proxy, `/_faults`, `/_truth`, `/_health` | Faking providers, applying dosed faults, emitting signed SNS feedback, and the append-only truth.                                                                                  |
| **Valves**          | `start`, `releaseAll`, `timeline`                                                              | The valve definitions, scheduling by `at` or `when`, translating each valve into an Environment action, and the timeline of requested, applied, observed and released.             |
| **Generator**       | `seed`, `drive`                                                                                | The traffic kinds: seeding teams, email integrations and flows, sampling the profile, offering units, and recording each unit with the Judge.                                      |
| **Judge**           | `open`, `record`, `converge`, `check`, `evidence`, and the `measure()` function                | The journal, convergence, and the invariant and measurement definitions.                                                                                                           |
| **Run target**      | `open(card, runId)`, which returns the run's `truth`, `probe`, `seed` and `offers`             | Where a run's load goes and where its evidence comes from: the local stack, or the dev deployment, where offers go to capture and the truth is the receipts the query API returns. |
| **Cyclotron probe** | `unfinishedJobs`, `runningJobs`                                                                | Two SQL counts against `cyclotron_jobs`. They reach past Cyclotron's seam on purpose, and the probe is the only place that does.                                                   |
| **Scorecard**       | `scorecardOf`, `publish`                                                                       | The scorecard properties, the provenance they carry, and capturing the event and reading it back.                                                                                  |

**One definition per name.**
Each valve, traffic kind, invariant and measurement is one definition that holds its name, its parameter schema and its implementation, in Valves, Generator and Judge.
`load` checks a card's names and parameters against those definitions, so there is no separate list of names to keep in sync.

### Where the code lives

```text
nodejs/tests/scenarios/
  main.ts          the CLI: run <card>... [--profile <file>] [--target local|dev] [--pair]
  runner/          Runner, status rules and exit codes
  cards/           *.yaml cards, schema.ts, load.ts, definitions.ts
  profiles/        synthetic.yaml, invented numbers only
  environment/     the local Environment: stack, roles, supervisor, processes
  provider-edge/   startEdgeProcess() for the runner, startProviderEdge() for Jest
  generator/       traffic kinds, seed and drive
  valves/          valve definitions and scheduling
  judge/           journal, convergence, invariants, measurements
  probe/           the Cyclotron probe
  scorecard/       properties, provenance, capture and read back
  store/           the run store: one HTTP service over Postgres that keeps every run
```

The CLI runs with `tsx`, as `pnpm --dir nodejs exec tsx tests/scenarios/main.ts`; there is no package script.
`nodejs/src/cdp/_tests/fake-ses.ts` is a thin adapter over `startProviderEdge`, so the email service's Jest suites and the runner share one SES implementation.
Nothing in the runner runs in production.

## First slice

The first slice is local only, on real time.

- **Roles.** `cdp-processed-events`, `cdp-cyclotron-worker-hogflow`, `cdp-cyclotron-worker-email`, `cdp-api`, `cdp-cyclotron-v2-janitor`, `cdp-ses-webhooks`, `cdp-intake-transactional-email`, `cdp-intake-workflow-webhook`. Every card runs against all eight. `cdp-ses-webhooks` runs cdp-api's SES webhook consumer, which records SES feedback.
- **Intake.** The roles run the production intake path: cdp-api answers every team's transactional sends once the intake topic acks them, and the transactional email intake consumer inserts them into the job queue. cdp-api answers a workflow's incoming webhook the same way, and the workflow webhook intake consumer inserts its run. The environment creates the intake topics and their dead-letter topic, including any a profile names, before the roles start. A send counts as accepted on that answer, and loss and duplicates are judged at the provider edge. A card converges only once the intake consumers have read every record on their topics, and on a profile with feedback shares the SES webhook consumer too. A profile cannot move the intake topics, run a second intake replica, or turn on the dead-letter drain, because convergence reads only the intake groups' lag, and the SES webhook group's on a profile with feedback shares, over one partition per topic. On a profile with feedback shares, each convergence pass also reads the edge's truth head before and after it reads the lag. The head waits for the feedback still in flight, so the lag includes those notifications, and a send that lands during the pass gets its feedback in before the run counts as quiet. That quiet point is a sample: a send already on its way can land after the last read, so the run's feedback counts are floors. A test fails when a CDP plugin server mode has neither a role nor a reason in `MODES_WITHOUT_A_ROLE`.
- **Traffic.** Events into event-triggered flows with email and webhook steps, transactional email sends, and incoming webhooks into webhook-triggered flows. Every job lives in the hogflow and email queues of `cyclotron_jobs`: a flow's webhook step runs inside the hogflow worker and retries by rescheduling its own row. The flows read the recipient from event properties, so the slice seeds no persons.
- **Valves.** `role.kill`, `role.freeze`, `pg.drop_connections`, `ses.reject`, `ses.throttle`, `dest.status`.
- **SES feedback.** cdp-api verifies SES feedback and queues it, and the `cdp-ses-webhooks` consumer records it. The runner changes no setting to shorten that path.
- **Origin.** `local-agent` only.

### Traffic kinds

| Kind                             | Intake                                                                                                                                                                                                                                                                                           | Flow                                                                                                                           | Expected per unit                                                     |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------- |
| `event_email`                    | An event on the events topic, with the recipient in `properties.email`                                                                                                                                                                                                                           | Event trigger, then an email step                                                                                              | One email delivery                                                    |
| `event_webhook`                  | An event on the events topic                                                                                                                                                                                                                                                                     | Event trigger, then a webhook step to `https://hooks.example.com/u/<unit id>/<action id>`                                      | One webhook delivery                                                  |
| `transactional_email`            | cdp-api's template route `/transactional_email`, with `{ to, distinct_id, variables, idempotency_key }` and a JWT the generator mints per team and flow. The unit id is the key, so a 5xx answer is retried with it, with a backoff from 0.5 to 5 seconds, until 60 seconds after the first send | API trigger, then an email step reading `properties.to`                                                                        | One email delivery                                                    |
| `transactional_email_attachment` | Uploads one deterministic synthetic attachment per team through `/transactional_email/attachments/uploads`, then sends through `/transactional_email/send` with `{ kind: 'code_send' }` and the same 5xx retry loop as `transactional_email`                                                     | API trigger, then a transactional email step reading `properties.to` (no parks)                                                | One email delivery                                                    |
| `bounce_followup`                | An event on the events topic, with the recipient in `properties.email`. Once the send is accepted, a follow-up: wait for cdp-api's 200 to the bounce feedback in the truth and for zero lag on the `cdp-ses-webhooks` consumer group, then a template-route send to that address                 | Event trigger, then an email step; the follow-up goes through the transactional flow                                           | One email delivery; the follow-up refused with `recipient_suppressed` |
| `workflow_webhook`               | cdp-api's public route `/public/webhooks/<flow id>`, with `{ unit_id }` and the unit id as its `Idempotency-Key` header. A 5xx answer is retried with that key, with the same backoff and deadline as `transactional_email`                                                                      | Webhook trigger that maps `unit_id` into the event, then a webhook step to `https://hooks.example.com/u/<unit id>/<action id>` | One webhook delivery                                                  |

### First cards

Each card is drawn from a failure class on the delivery path.
`smoke` ships with the runner; each other card lands with the valves and traffic kinds it uses, and only cards in `cards/` can run.

| Card                               | Traffic                                                                | Valves                                                                                                                                                                                                                                 | Invariants                                                                                                                  | Failure class                                                                                                                                    |
| ---------------------------------- | ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `smoke`                            | `event_email`, `event_webhook`, `transactional_email`                  | none                                                                                                                                                                                                                                   | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | Baseline: proves the judging loop                                                                                                                |
| `email-worker-killed`              | `event_email`, `transactional_email`                                   | `role.kill` on the email worker, `when` 1 job runs on `email`                                                                                                                                                                          | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`                                                            | A worker dying mid-batch                                                                                                                         |
| `email-worker-killed-after-accept` | `event_email`, `transactional_email`                                   | `role.kill` on the email worker after SES accepts the first seed-selected send from 197 seconds, before the worker hears the answer                                                                                                    | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `no_loss`                                                 | A worker dying between the provider's accept and its answer                                                                                      |
| `workflow-webhook-intake-killed`   | `workflow_webhook`                                                     | `role.kill` on the webhook intake consumer at 5 minutes, in the 5x step of a 1x, 2x, 5x, 10x, 128x ramp; paired                                                                                                                        | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0), `no_loss`                                        | Webhook triggers lost as their intake consumer restarts                                                                                          |
| `email-worker-terminated`          | `event_email`, `transactional_email`                                   | `role.terminate` on the email worker after SES accepts the first seed-selected send from 197 seconds; the answer comes 10 seconds later, within the worker's own stop deadline, and SIGKILL waits for the profile's `terminationGrace` | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `no_loss`                                                 | A rollout stopping a worker mid-send                                                                                                             |
| `hogflow-worker-frozen`            | `event_email`, `event_webhook`                                         | `role.freeze` on the hogflow worker for 60 seconds, `when` 1 job runs on `hogflow`                                                                                                                                                     | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`                                                            | A frozen pod losing sends                                                                                                                        |
| `pg-connections-dropped`           | `event_email`, `event_webhook`                                         | `pg.drop_connections` share 1, swept every 100 ms for 60 seconds from 10 seconds, in a 90-second drive                                                                                                                                 | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`                                                            | A dropped Postgres connection stranding jobs                                                                                                     |
| `destination-errors`               | `event_webhook`                                                        | `dest.status` 503 share 0.5, then 429 share 0.5, then 400 count 5, each for 10 seconds, 21 seconds apart                                                                                                                               | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`                                                            | Destination 429 and 503 retry storms                                                                                                             |
| `ses-throttled`                    | `event_email`, `transactional_email`                                   | `ses.throttle` 1 per second for 60 seconds                                                                                                                                                                                             | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`                                                            | SES throttling                                                                                                                                   |
| `ses-bounce-suppresses`            | `bounce_followup`                                                      | `ses.reject` with type `bounce` on every send, for 2 minutes                                                                                                                                                                           | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `bounced_suppressed`                                      | Dropped SES feedback, so no suppression                                                                                                          |
| `ses-ambiguous-send`               | `event_email`, `event_webhook`                                         | `ses.ambiguous` and `dest.ambiguous`, each accepted on at most 3 requests from 37 seconds and refused on at most 3 from 47 seconds, for 5 seconds each; a client that retries can spend all 3 on one send                              | `at_least_once`, `duplicate_sends` (gate 0), `resent_after_possible_send` (gate 0), `refused_at_intake`, `no_loss`          | A provider's answer lost, after or before it took the request                                                                                    |
| `cyclotron-enqueue-replay`         | `event_email`, `event_webhook`                                         | `pg.enqueue_refused` on 1 enqueue from 37 seconds, then `pg.commit_reply_lost` on 1 committed enqueue from 50 seconds, in a 70-second drive                                                                                            | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `no_loss`                                                 | An enqueue refused, or committed and its answer lost                                                                                             |
| `cyclotron-failover-under-load`    | `event_email`, `event_webhook`, `transactional_email`                  | `pg.failover` on `cyclotron` at 15 minutes for 30 minutes, in a 75-minute drive                                                                                                                                                        | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `resident_backlog_intact`                                 | A Cyclotron writer failover under load                                                                                                           |
| `cyclotron-failover-at-scale`      | `event_email`, `event_webhook`, `transactional_email`                  | `pg.failover` on `cyclotron` with `warmReader: true` at 15 minutes for 30 minutes, in a 60-minute drive at 10x, run paired; 15 minutes shorter than `cyclotron-failover-under-load`, so both runs of the pair fit the lease            | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `resident_backlog_intact`, `no_loss`                      | A Cyclotron writer failover at 10x load at any valid reader capacity; `reader_at_t0` says whether the reader was warm                            |
| `cyclotron-scale`                  | `event_email`, `event_webhook`, `transactional_email`                  | none; the rates ramp through 1x, 2x and 5x, then hold 10x for 30 minutes, with the bars `writer_cpu_under` 70% and `pickup_p99_under` 5 seconds                                                                                        | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake`, `resident_backlog_intact`                                 | Cyclotron falling behind at 10x load                                                                                                             |
| `cyclotron-autovacuum-soak`        | `event_email`, `event_webhook`, `transactional_email`                  | none; it holds 10x for 80 minutes, with the same bars as `cyclotron-scale`, and records the vacuum samples of `cyclotron_jobs`                                                                                                         | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0), `resident_backlog_intact`                        | Autovacuum falling behind a long 10x load                                                                                                        |
| `cyclotron-breaking-point`         | `event_email`, `event_webhook`, `transactional_email`                  | none; 80 teams, and the rates ramp through 10x, 20x, 40x, 80x, 160x, 240x and 320x for 2 minutes each and stop only at a hard failure, with the same bars as `cyclotron-scale`                                                         | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0), `resident_backlog_intact`                        | The load at which Cyclotron first breaks                                                                                                         |
| `ses-feedback-under-load`          | `event_email`, `transactional_email`                                   | `role.freeze` on `cdp-ses-webhooks` for 2 minutes from 4 minutes; the rates ramp through 1x, 2x, 5x and 10x for 2 minutes each, on a profile with feedback shares                                                                      | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | The SES webhook slowing, refusing or losing notifications under its feedback load                                                                |
| `events-reader-throttled`          | `event_email`, `event_webhook`                                         | `pg.read_throttle` on `reader` at 100 bytes a second with 4 minutes of latency, for 5 minutes from 30 seconds, in an 8-minute drive, with a liveness probe on every role                                                               | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | A slow read pooler stalling the events consumer until its liveness probe restarts it                                                             |
| `events-reader-pool-exhausted`     | `event_email`, `event_webhook`                                         | `pg.read_pool_exhausted` on `reader` with a 2-minute wait, for 5 minutes from 30 seconds, in an 8-minute drive, with a liveness probe on every role                                                                                    | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | A read pooler with no free server connection, so the events consumer meets its wait timeout instead of rows                                      |
| `reader-pooler-imbalance`          | `event_email`, `event_webhook`                                         | `pg.read_throttle` on `reader` as in `events-reader-throttled`, on one of 2 poolers                                                                                                                                                    | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | One slow read pooler behind a load balancer, which keeps each connection on the pooler it first reached                                          |
| `heavy-workflows-steady`           | `event_email`, `event_webhook`                                         | none; one team with 100 idle workflows of 50 KB of actions each, for 6 minutes, with the bar `pg_read_bytes_per_minute_under` 2 MB                                                                                                     | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | The events consumer reading every cached workflow in full on each background refresh                                                             |
| `heavy-workflows-reader-throttled` | `event_email`, `event_webhook`                                         | `pg.read_throttle` on `reader` at 10 KB a second, for 5 minutes from 1 minute, over the same idle workflows, in an 8-minute drive, with a liveness probe on every role                                                                 | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0)                                                   | A read pooler too slow for full refreshes but fast enough for version checks                                                                     |
| `transactional-burst-contention`   | `transactional_email`, `transactional_email_attachment`, `event_email` | none; ramps 1x (20s) to 3x (40s) with 512 KiB synthetic attachments and high-rate event email inserts on `synthetic-transactional-baseline`                                                                                            | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0), `no_loss`                                        | Baseline plain transactional latency under concurrent attachment and broadcast insert bursts (correctness-gated; no latency bar)                 |
| `transactional-cyclotron-failover` | `transactional_email`                                                  | `pg.writer_down` on `cyclotron` for 10 seconds from 37 seconds, in a 75-second drive; paired                                                                                                                                           | `at_least_once`, `duplicate_sends` (gate 0), `refused_at_intake` (gate 0), `no_loss`                                        | Cyclotron writer outage under keyed transactional load, verifying duplicate-free recovery of accepted sends and measuring any intake 503 retries |
| `transactional-worker-sigkill`     | `transactional_email`                                                  | `ses.ambiguous` (`accepted: false`, count 2) from 37 seconds, then `role.kill` on `cdp-cyclotron-worker-email` on `edge_accepted` from 50 seconds; paired                                                                              | `at_least_once`, `duplicate_sends` (gate 0), `resent_after_possible_send` (gate 0), `refused_at_intake` (gate 0), `no_loss` | Email worker SIGKILL after SES accepts (duplicate guard) combined with ambiguous SES drops (`unknown` visibility alongside plain latency)        |

`chaos-under-load` runs event email, event webhooks and transactional email at steady profile rates against the provider edge. It gives ambiguous provider responses, refused enqueues, lost commit replies and an email worker kill separate windows. Each run judges `no_loss` and `resent_after_possible_send` from the edge's delivery records and measures `counter_drift`. The pair compares the whole-run verdicts. The `faults.json` evidence shows which valves fired and the targets observed in each window. To run the pair locally, use `pnpm --dir nodejs exec tsx tests/scenarios/main.ts run chaos-under-load --pair`.

`workflow-webhook-intake-killed` sets `pair: true`, so the cloud controller runs it as a pair. Run by id without `--pair`, it runs only the faulted case, with no control to attribute a loss to. To run the pair locally, use `pnpm --dir nodejs exec tsx tests/scenarios/main.ts run workflow-webhook-intake-killed --pair`.

A workload profile can set `terminationGrace`, a duration: the grace a `role.terminate` entry gives the role when its dose names none, as a deployment's termination grace period does. The loader refuses a `role.terminate` entry with no grace on a profile without one. The `synthetic-rollout` profile is `synthetic` with a local `terminationGrace`, for the `role.terminate` cards; `synthetic` stays as it is, so its profile hash in a run's fingerprint does not change.

A workload profile can set `scale` to a positive power of two no greater than 1. The loader multiplies all offered rates and load targets by that factor before deriving the card's targets or applying ramp steps. The scorecard records `profile_scale`. With `scaleBasis: measured_peak`, it describes the workload as a fraction of the observed peak in `profile_load_description`. The scorecard records any synthetic inputs the profile lists in `profile_synthetic`. The labels `backlog_padding` and `transactional_email_parks` require a backlog and positive transactional email parks, respectively.

`events-reader-throttled` slows every answer of the read database below what the events consumer needs. A hog flow read that outlasts the loader's hard cap blocks the consumer loop, the liveness probe kills the consumer, and the restarted consumer blocks on its first load. The card stays red on master until the consumer survives a slow reader; its reason names the liveness kills. `events-reader-pool-exhausted` and `reader-pooler-imbalance` cover two related read pooler failures: a pool with no free server connection, and one slow pooler among several.

A `cyclotron-breaking-point` run that holds every step through 320x ends as a ceiling at 320x, which is a valid result and not a failure of the card.
The event pipeline rate limits each workflow (`CDP_RATE_LIMITER_REFILL_RATE`, 100 runs a second by default) and drops the runs over it, so one workflow carrying a ramp's top step would measure that limit and not Cyclotron. Every seeded team runs one workflow per traffic kind, and units pick their team at random, so a kind's load splits over `setup.teams` workflows, as traffic from many customers does. The loader refuses a card whose event or capture traffic would send any workflow more than 80% of the limit at its top step, reading the limit from the profile's settings or the server default, because the card may load on a machine other than the run host. The roles drop an inherited limit from the run host's environment, so they run with the limit the loader checked. The loader names the team count that would fit. It also refuses an event kind listed twice, because each listing seeds its own workflow and every unit would run twice. Transactional sends and incoming webhooks are not rate limited by workflow.

`setup.hogflows` seeds `count` more active workflows in each team, triggered by an event no traffic kind sends, whose `actions` serialize to about `actionsBytes` each: 1 KB to 1 MB, for at most 1000 workflows a team. The events consumer loads and refreshes them as it does any active workflow of a team it sees events for, so they add read volume without adding runs. `heavy-workflows-steady` fails on master while the background refresh rereads every cached workflow in full, and passes once a refresh rereads only the workflows whose row changed.

Every email worker takes a token from one shared SES bucket (`CDP_SES_RATE_LIMIT_REFILL_PER_SECOND`, 100 a second by default) for each job it dequeues, so a ramp could measure that bucket and not the email queue. For a card that sends email on a profile with a `load` block, the loader refuses a top step whose email claim target, scaled and raised by the load tolerance, passes 50% of the refill, and names the refill that fits. It also refuses a `CDP_SES_RATE_LIMIT_CAPACITY` under one consumer batch for each email replica. Each replica claims tokens for every row it sees, so on a shallow queue one job can cost up to one token per replica. The check leaves that worst case out, because no run measures it. A `load` block on a card that sends email must name `claimsPerSecond.email`. A profile without a `load` block names no email claim rate, so the loader does not check it. The roles drop an inherited `CDP_SES_RATE_LIMIT_REFILL_PER_SECOND`, `CDP_SES_RATE_LIMIT_CAPACITY` and `CONSUMER_BATCH_SIZE` from the run host's environment, so they run with the values the loader checked; set them in the profile instead.
A profile's `load` targets are its fleet's rates, measured with all of its traffic. At load, the loader derives each card's own targets from them: each claim rate, and `newJobsPerSecond`, scales by the share of it that the card's traffic makes. Per unit, `event_email` makes 1 + `parks` hogflow claims and one email claim, `event_webhook` and `workflow_webhook` each make 1 + `parks` hogflow claims, `transactional_email` makes 1 + `parks` email claims, and each makes one new job. A card that drives all of the profile's traffic keeps the profile's targets, and the faulted run and its paired control share the same targets. The loader refuses a card whose traffic makes none of a rate the profile targets, and names the queue, because load admission would judge the card on load it never drives. It also refuses a load profile with a traffic kind that has no claim model, such as `bounce_followup`. The SES limiter check above uses the card's derived email target. The derived targets are 1x rates, so a ramp is admitted on them times its first step's scale, as for the profile's own targets. A run with a `load` block writes them, each with its profile target and share, to `load-targets.json` in its evidence directory, and its scorecard keeps only the shares. A profile copy whose targets were already lowered by hand for one card, but that keeps the full traffic list, is now scaled twice: run the card on the measured profile instead.

On `cyclotron-breaking-point`, a refusal over the `refused_at_intake` gate or a harness limit at step N halts the drive by the end of step N+1, and step N+2 never starts before step N is judged. A broken bar places the break at step N but the drive goes on. Lost and duplicated deliveries are judged after convergence and recorded per step, and only a step that lost more than 5% of its deliveries ends the ramp there.

## Call paths

### One invocation

```mermaid
sequenceDiagram
    autonumber
    participant M as main.ts
    participant C as Cards
    participant R as Runner
    participant E as Environment
    M->>C: load every card and the profile
    M->>M: read the scorecard variables
    Note over M: any problem: exit 2, nothing started
    M->>R: up
    R->>E: up
    Note over E: take the run lock, stop leftovers,<br/>refuse strangers and held ports,<br/>start the dev stack, the edge and the roles
    loop each card
        M->>R: run(card)
        R-->>M: status, evidence, recorded
    end
    M->>R: down, in a finally
    R->>E: down
    Note over M: exit with the highest code
```

### One run of a card

```mermaid
sequenceDiagram
    autonumber
    participant R as Runner
    participant E as Environment
    participant G as Generator
    participant V as Valves
    participant J as Judge
    participant N as Node roles
    participant P as Provider edge
    participant S as Scorecard
    R->>E: reset(profile settings)
    E->>N: stop, clear, start with the settings
    R->>G: seed(card)
    G->>N: teams, email integrations, flows
    R->>J: open(seed)
    par drive
        loop each unit
            G->>N: Kafka event or intake call
            N-->>G: ack, 2xx or refusal
            G->>J: record(unit, answer, expected)
            N->>P: SES sends, webhooks
        end
    and valves
        R->>V: start(entries)
        V->>P: fault with a dose
        V->>E: actuate
    end
    R->>V: releaseAll
    R->>J: converge, bounded by convergeWithin
    loop until converged or the bound
        J->>P: /_truth?after=seq
        J->>N: unfinished jobs, through the probe
    end
    R->>J: check, then measure() over the evidence
    R->>R: write the evidence
    R->>S: publish the scorecard event
    S-->>R: recorded or not
```

During drive and convergence the Runner polls `Environment.dependencyHealth()` every 5 seconds.
A failed check runs again at once.
A dependency that fails on a confirming check gets a confirming check of its own, even when the run is stopping and even after it recovered, up to two confirmations per poll and none after a loss.
The probes run in a child process of the runner, so a drive that saturates the runner's event loop does not time them out.
The runner sends the child its targets over IPC, so no connection string shows on the child's command line.
When the child exits, or answers no check within 30 seconds, that check fails and the next check starts a fresh child.
A child that the run host has no file descriptor to start fails the check with that limit, not with a lost dependency.
The provider edge runs in a child process of its own, and its probe is a `GET /_health` that must answer 200, over a connection the child keeps alive between checks.
So a runner whose event loop is busy does not delay the edge's answer.
A dependency went away when both checks failed and neither the run host nor the runner's event loop explains it.
A check that ran out its 2-second timeout while the loop was busy for half or more of the check is unheard, because a host that busy can starve the probe process too.
A check that failed because the run host ran out of local ports or file descriptors is a harness limit that names the resource, not a lost dependency.
That check keeps the host's 20 largest groups of TCP sockets by state and peer in `probes.json`, since whatever held the ports is gone once the run ends.
An error that carries a refusal, reset or unknown-host code, an HTTP status or a Postgres server error is an answer, however late the busy loop delivered it.
An untyped error past the budget, such as ioredis's `Connection is closed.`, is not: on a busy loop it reads as unheard, with its error kept in `probes.json`.
The dependency is unheard only when both of its checks were unheard.
A dependency that answers the second check recovered.
`probes.json` keeps one entry for each confirmed failed check: the dependency, its kind, the time of its first failed check, the reason from the check that supports its kind, and the busier check's share of loop time.
It reads `Environment.exits()` from `Judge.open` on, to tell an exit a valve caused from an unexplained one.
`Valves.releaseAll` also runs in a `finally`, so no valve outlives its card.

### An email worker killed mid-batch

```mermaid
sequenceDiagram
    autonumber
    participant V as Valves
    participant Q as Cyclotron probe
    participant E as Environment
    participant W as Email worker
    participant W2 as Restarted worker
    participant K as Janitor
    participant P as Provider edge
    participant J as Judge
    loop until "when" holds
        V->>Q: jobs running on queue email
        Q-->>V: count
    end
    W->>P: SendEmail, part of a batch
    P-->>W: 200
    V->>E: actuate(kill, email worker)
    E->>W: SIGKILL the process group
    E-->>V: old process gone (observed)
    E->>W2: restart after 2 seconds
    Note over W,K: unfinished jobs stay "running"<br/>with a stale heartbeat
    Note over K: waits out the stall timeout
    K->>Q: stalled jobs back to available, scheduled later
    W2->>P: SendEmail again
    P-->>W2: 200
    J->>Q: no unfinished jobs, scheduled ones included
    J->>P: /_truth: every delivery recorded
    Note over K,J: at least once, duplicates gated
```

The janitor puts a stalled job back as `available` with a future `scheduled` time, so convergence waits for every unfinished job, not only the due ones.

### SES feedback: a bounce reaches suppression

```mermaid
sequenceDiagram
    autonumber
    participant G as Generator
    participant W as Email worker
    participant P as Provider edge
    participant API as cdp-api
    participant C as cdp-ses-webhooks
    participant X as Edge proxy
    participant J as Judge
    Note over P: ses.reject(bounce) for the unit's address
    G->>W: event unit, through its flow
    W->>P: SendEmail with the tracking header
    P-->>W: 200
    P->>API: POST the SES webhook, signed: a Permanent bounce<br/>with the destination, original headers and tags
    API->>X: fetch the certificate through the proxy
    X-->>API: certificate, signed by the edge CA
    Note over API: verify, queue the notification
    API-->>P: 200
    API->>C: the queued notification
    Note over C: record the hard bounce
    G->>P: wait for the feedback's 200 in the truth, bounded
    G->>C: wait for its consumer group to catch up, bounded
    G->>API: transactional send to the bounced address
    API-->>G: 422 recipient_suppressed
    G->>J: record(unit, refusal, expected refusal)
```

The first send goes through the event path, so cdp-api has never looked the address up, and its suppression cache keeps misses per process.
cdp-api answers 200 once the feedback is queued, before anything records it, so the follow-up waits until the `cdp-ses-webhooks` consumer group has caught up; the follow-up's refusal is what proves the suppression was written.
Suppression needs the signed tracking code, which only the `X-PostHog-Tracking-Code` header carries, and touches only the recipients in `mail.destination`, so the edge copies both from the send into the feedback.

### How a run gets its status

```mermaid
sequenceDiagram
    autonumber
    participant R as Runner
    participant E as Environment
    participant V as Valves
    participant J as Judge
    participant S as Scorecard
    alt a dependency died, a valve was never released, or the generator fell short
        E-->>R: dependency down
        V-->>R: applied, not released
        Note over R: invalid
    else a role exited without a valve causing it
        E-->>R: exit not caused by a valve
        Note over R: failed: role exited
    else not converged within the bound
        J-->>R: unfinished jobs, undelivered units
        Note over R: failed: not converged
    else an invariant broke
        J-->>R: first violation, unit ids
        Note over R: failed
    else a bar failed at a ramp step
        J-->>R: breaking point: step, offered rate, value
        Note over R: failed
    else only a valve was never observed, an invariant could not be judged, or a bar could not be read or its step was over the host CPU ceiling
        V-->>R: requested, not observed
        Note over R: invalid
    end
    R->>R: write the evidence first
    R->>S: publish
    alt variables set and not read back (no interrupt after the capture)
        S-->>R: problem
        Note over R: exit 3, evidence kept
    end
    Note over R: a crash leaves no scorecard.<br/>The next up stops its leftovers.
```

## Local and cloud

|                | Local (first slice)                                                                                                                            | Cloud slice (later)                                                                                                  |
| -------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Who runs it    | Agents, on a worktree box                                                                                                                      | People, by hand                                                                                                      |
| Infrastructure | The dev stack's `workflows` intent without the `nodejs` unit: Postgres, Kafka (Redpanda), Redis, ClickHouse, PersonHog, Django and its workers | A per-run namespace rendered from production's chart values at slice size, with its own Cyclotron database and Kafka |
| Node roles     | One child process group per CDP mode, in place of the dev stack's combined `nodejs` process                                                    | One deployment per mode, as in production                                                                            |
| Actuation      | `SIGKILL`, and `SIGSTOP` and `SIGCONT`, on a role's process group; `pg_terminate_backend` on role connections                                  | Pod kills, freezes and network faults through the cloud's failure tooling                                            |
| Provider edge  | A child process of the runner, on port 4566                                                                                                    | The same server as its own process, in a pod                                                                         |
| Profile        | `synthetic` by default; a measured profile by `--profile <file>`                                                                               | A measured profile                                                                                                   |
| Measurements   | Each role's `/_metrics`, process CPU and memory included, and latency from the journal                                                         | The same metrics and the profile's optional alert coverage                                                           |

For cloud runs, put the alert YAML files in `alerts/` beside the runner profile and use paths such as `alerts/rules.yaml`. The controller ships the files and their SHA-256 checksums in the run inputs. The host checks the input manifest against the digest supplied at launch. It verifies the alert files and pulls the digest-pinned evaluator images before it starts the card.

Cards, Valves, the Generator, the Judge and the Scorecard are the same code on both targets.
Only the Environment has two implementations, and only it knows how a role is found and how it is broken.

## Contracts

The card format and the scorecard event are the external contracts: other people and tools read them, so they change only with a schema version.
The other interfaces are internal seams; each module keeps the responsibilities in the module table.

### Cards

The schema is `Card` in `cards/schema.ts`.
A card names its profile, its seed, the number of teams to seed, its traffic kinds and their duration, its valve entries, `convergeWithin`, its invariants and measurements, and its gates.
`pair: true` asks the cloud controller to run the card as a pair; see **Pair** under the cloud run.
`unpaired` names why a card runs alone, and a card with `pair: true` takes none. Every shipped card that applies valves sets one of them, and the card suite fails a card that sets neither, or whose `pair` the controller would refuse.
`drive.minOffered` is the share of target units that must count as offered for the run to judge, 0.9 by default.
`drive.ramp` splits the drive into steps, each with a `scale` that multiplies every traffic kind's profile rate and a `for`; the steps add up to `drive.for`, and each scales higher than the one before.
Each step starts and ends at a fixed offset from the drive's start, so a stalled generator cannot move a later step past the drive's end.
A card without a ramp drives at 1x throughout.
`drive.warmUp` drives the card's traffic for that long before its baseline starts, so flows that park can reach a steady claim rate first. The warm-up counts inside `drive.for` and ends before it, and a card with a ramp takes none. The baseline then runs from the end of the warm-up to the first valve, or to the drive's end in a run without valves, such as the paired control. The run's `scorecard.json` records `warmUp` and `baseline`, each a `from` and `to` time. Admission's rates open at the baseline's own start too, so a quiet warm-up does not dilute them. Each counter's value there is estimated by linear interpolation between the scrapes on either side of it. When a process restarts between those two scrapes, its rate opens at the first scrape after the restart instead, and its scraped coverage counts from there too.
`liveness` probes each role's `/_health` the way the kubelet does, with a `period`, a `timeout`, a count of `failures` in a row and an `initialDelay` after each start. Probes start on a ticker of `period`: one that outlasts it is followed at once, and the next keeps the ticker. Once the probe fails that many times, the supervisor kills the role and relaunches it, and the run fails with the role killed by its liveness probe. A card without `liveness` probes nothing, so a role that stalls keeps running.
`bars` lists pass bars that every ramp step must stay under:

- `writer_cpu_under` with `percent`: the highest CloudWatch `CPUUtilization` minute of the run cluster's writer. Only whole minutes inside a step count, and every one of them needs a reading. After the run converges, the read waits up to 5 minutes for CloudWatch to publish the drive's last whole minute, a read in flight included, and stops at once when the run is interrupted. It reads only on a run host. On a run host, a missing or unreadable minute ends a ramp at a harness limit.
- `pg_read_bytes_per_minute_under` with `bytes`: the bytes the main read database sent the events consumer through the edge's read proxy in each step, divided by the step's minutes. The proxy samples its count once before the drive starts, every 5 seconds after that, and once more when the run stops, and stamps each sample with the time it read the count. A step counts from its last sample at or before the step starts to its first sample at or after it ends, so a read between two samples counts in each step it may belong to. The last step counts through the final sample, which must come at or after the step ends, so the reads of convergence count against it but its minutes do not grow. A card with this bar or the `pg_read_bytes` measure routes the events consumer's reads through the proxy without a fault. Without a sample on each side of a step, the bar is not judged. The bar is judged after the run, so a `stopOnBreak` card cannot name it.
- `pickup_p99_under` with `seconds` and `queues`: the p99 of `cdp_cyclotron_job_lateness_seconds` on each named queue, from the worker scrapes. A p99 beyond the histogram's largest bucket breaks a bar at or under that bucket and leaves a higher bar unread, and a named queue with no pickup in a step reads as the step's length, or as no lateness on a card that stops on a break when the intake accepted no unit in that step, and the last step also counts pickups after the drive ends. Each named queue's worker must answer its scrapes: one that is never scraped, or whose scrapes stop for more than 15 seconds, leaves the step unread. A scrape interval that straddles a step boundary counts in both steps, so late pickups at a step's end break that step rather than hide in the next step's larger volume.

The first step where a bar fails is the bar's breaking point, and the run fails. A bar that cannot be read in a step makes the run `invalid`.
A ramped card is admitted on its first step, at the profile's own rates.
When the profile sets `host.cpuCeiling`, each step is also checked against it before its bars are read.
A step whose run host was busy at or over the ceiling is not judged, and neither is any later step, because a saturated run host starves the roles it runs.
A step with fewer than two host CPU samples inside it is not judged either, and each step reads only the samples inside it.
A breaking point from an earlier step still stands.

`drive.stopOnBreak: true` makes a ramp of two or more steps record where the system breaks rather than a pass or fail at one load.
It stops the ramp only on a hard failure, which `ramp_stop` names:

- `intake_refused`: refusals went over the `refused_at_intake` gate.
- `step_loss`: a step lost more than 5% of the deliveries its accepted units expected.
- `backlog_undrained`: jobs stayed unfinished past `convergeWithin`.
- `harness_limit`: the harness could not drive or read a step, as below.

A broken bar, a lost or duplicated delivery under that limit, and any other failed invariant do not stop the ramp: the run records them and drives to its last step.
Only `intake_refused` and `harness_limit` cut the drive short.
`step_loss` and `backlog_undrained` are judged after convergence, because a running drive cannot tell a lost unit from a late one.

- The generator offers no unit of a step after the step's end. A unit it could not offer in time still counts as due, so a stalled generator shows as a shortfall rather than as load in the next step. A card without `stopOnBreak` keeps one schedule: a unit that fell due during a stall is offered late, up to the drive's end.
- The generator moves to the next step at the planned boundary while the verdict of the step before is in. When it is not, the generator keeps driving the current step at its own rate until that verdict is in, so a hard failure at step N halts the drive by the end of step N+1, and step N+2 never starts before step N is judged. The stretched step keeps its real start and end, and `ramp_steps` says it waited. Later steps start that much later and keep their planned length.
- After each step but the last, once 15 seconds of scrapes past its end are in, the runner judges the step's bars over the step, while the generator drives the next step. A broken bar is kept for the verdict and placed at the step that broke, and the drive goes on. The first step's admission is checked first, over the window the first step actually ran, against the profile's load targets times the first step's scale, because a profile measures its targets at 1x, so a ramp that fails its admission stops no later than the second step. The final judge checks the admission over the same window. A live judge that fails stops the drive as a `run_host` harness limit. A stop does not cancel the judgment of a step that already ended: the run converges from the drive's end, the runner then waits for that judgment, and then judges the invariants on the delivery records it pulls. A delivery that missed the convergence deadline but arrived before that pull counts as delivered: the run still fails convergence, but no step is named for that delivery. The lowest step that broke or could not be read is where the drive stopped.
- The final judge keeps each live break, and keeps a live pass for a step unless its own read breaks it, so a final read that fails after the drive does not undo a verdict the live judge already reached.
- A refusal at intake over the card's `refused_at_intake` gate stops the drive inside its step, without waiting for the step to end.
- An event counts as offered in its step once Kafka acknowledged it by the step's end, or by the stop when the drive stopped early, however late the generator's last timer ran. The live judge counts a transactional unit once it was sent, and the final count once cdp-api answered. A broken bar and the ramp report the step's rate from the same count, whether the live or the final judge read the break.
- A step whose generator offered fewer than `minOffered` of its units, or had none to offer, or whose bar could not be read, stops the drive as a harness limit, except a last step that a stop ended before its planned length: `ramp_broke_by` names the `generator` that could not offer the step, or the `run_host` that could not read it.
- A step in which the runner's event loop lagged more than 250 ms at p99 stops the drive as a harness limit with `ramp_broke_by` `runner`. The runner offers every unit and stamps when it offered it, so a busy loop offers late and skews the delivery latency the judge measures from that stamp. Host CPU cannot show it, because one saturated core leaves the host mostly idle. Each step in the scorecard's `units.steps` records the lag as `loopLagP99Ms` and the runner's own CPU time as `runnerCpuMs`.
- The units already in flight are still journaled, and the run converges and is judged as usual. Steps after the stop are not driven and not judged.
- Invariants are judged after convergence. A `refused_at_intake` count over its gate breaks at the step that offered the unit that took it over. Units offered at the same moment are ordered by step.
- Each step records the deliveries its accepted units expected, how many were lost, how many the provider accepted, and how many of those it accepted more than once, with a loss rate over the expected deliveries and a duplicate rate over the accepted ones. A step whose loss rate is over 5% breaks there as `step_loss`. Smaller losses and duplicates over their gate fail the run with a status reason that gives the counts, the rate and the steps, such as `the ramp ran to its last step, but lost 1 of 60 deliveries (1.67%): 1 in the 10x step`. A delivery still unrecorded at the convergence deadline while no job is unfinished counts as lost. While a job stays unfinished, an unrecorded delivery may only be late, so the steps record no losses and, without an earlier hard failure, the ramp stops as `backlog_undrained`.
- The run's breaking point is the earliest break across bars, gates, invariants and harness limits, and the scale before it is the last sustained scale. Within one step, a lagging runner comes first, since its busy loop also makes the generator offer short, then a generator shortfall, then a bar, then a gate or invariant, then a metric the run host could not read or a halt the dev target called.
- A refusal count over its gate whose crossing unit falls in no step leaves no sustained scale, also beside a break in a step, because it could have failed at any scale.
- A first step that fails its admission is a harness limit at that step, with no sustained scale, because no scale was measured against the profile.
- A drive that ends partway through a step, such as an interrupted one, is a harness limit at that step, never a ceiling, and that limit outranks a bar the run host could not read in the step.
- A run that broke is `failed`, a run that held through its last step is `passed`, and a run that stopped at a harness limit with nothing broken is `invalid`. The ramp judges the bars, the invariants a unit crossed and the offered share step by step, so its end sets the status, and a later step that fell short or could not be read does not make a run that broke earlier `invalid`. An invariant no unit crossed, such as `resident_backlog_intact`, still fails the run. An invariant that could not be judged, such as `no_loss` while SES feedback is still in flight, does not hide a break or a harness limit either: the status reason adds it after the ramp's own reason. A ramp that reached its ceiling with no loss or duplicate recorded, but with such an invariant, reads `invalid`, and its status reason names only what was not judged; `ramp_end` still says `ceiling`. The ramp owns the convergence too, so a unit that never delivered does not make a run that stopped at a harness limit `failed`. A run that held through every step but left a job unfinished past `convergeWithin` reaches no ceiling: `ramp_end` is `broke` with no scale, `ramp_broke_by` is `convergence`, and `ramp_stop` is `backlog_undrained`.

```yaml
id: email-worker-killed
version: 1
clock: real
profile: synthetic
seed: 2
setup:
  teams: 1
drive:
  for: 30s
  traffic:
    - name: event_email
    - name: transactional_email
valves:
  - valve: role.kill
    target: cdp-cyclotron-worker-email
    dose: {}
    when:
      name: running_on_queue
      params:
        queue: email
        atLeast: 1
    for: 1s
convergeWithin: 2m
invariants:
  - name: at_least_once
  - name: duplicate_sends
  - name: refused_at_intake
gates:
  duplicate_sends: 0
  refused_at_intake: 0
measure:
  - name: role_cpu_seconds
  - name: role_rss_max_bytes
  - name: delivery_latency_ms
```

A valve entry names a valve, its target (a role, `postgres`, `ses` or `hooks.example.com`), its dose, `at` (an offset from the start of the drive), `when`, or both, and `for`.
With both, `at` arms the entry: `when` starts to wait only once that offset passes.
On a profile with `load` or `host` admission, the loader refuses an entry that can fire less than 30 seconds into the drive, an entry with `when` and no `at` included, because admission needs that fault-free baseline before the first valve. When the load targets name claim rates, the floor is 37 seconds: the roles are scraped 5 seconds after each scrape ends, and a scrape can take 2 seconds, so the last scrape before the valve can lag it by 7. On a card with `drive.warmUp`, both floors count from the end of the warm-up, and the loader refuses an entry inside the warm-up on any profile. It also refuses an `at` at or past the drive's end.
`when` takes one predicate: `running_on_queue` with `queue` and `atLeast`, or `edge_accepted` with `channel: ses`.
An optional `share` on `edge_accepted` uses the card seed to select eligible sends, then holds the answer to the first eligible send.

`load` returns the card, the profile and their hashes, or throws one `CardError` that lists every problem at once.
It rejects:

- unknown valve, traffic kind, invariant, measurement and bar names, and parameters or doses that fail their definition's schema;
- a bar declared twice on a `stopOnBreak` card, because each live verdict is looked up by the bar's name;
- ramp steps that do not add up to `drive.for`, or a step that does not scale higher than the one before;
- a `stopOnBreak` card with valves, because its drive can stop before they are due;
- a `stopOnBreak` ramp with a step of `0ms`, because a held step repeats its own length;
- `bounced_suppressed` on a card with no `ses.reject` entry of type `bounce`, because only a hard bounce blocks transactional email;
- a card whose traffic is answered at its intake rather than on Kafka, such as `transactional_email`, without `refused_at_intake`, because such a unit counts as offered whatever its intake answered;
- an `edge_accepted` entry on any valve but `role.kill` or `role.terminate` on the email worker, because the held send is an email worker's;
- an `edge_accepted` entry under a profile that runs more than one email worker, because the valve stops replica 0 and another replica may own the held send;
- a `role.kill`, `role.terminate` or `role.freeze` on `cdp-ses-webhooks` under a profile that runs more than one `cdp-ses-webhooks`, because the valve stops replica 0 and another replica can keep consuming SES notifications;
- a `role.terminate` entry armed on `running_on_queue`, because a worker given SIGTERM drains its running jobs before it exits, so the read jobs may have finished by the signal; arm it on `edge_accepted` or `at`;
- a profile setting no role or the load producer reads, and traffic rates that fail their kind's profile schema.

**Hashes.**
The profile hash is the SHA-256 of the unscaled profile serialized with sorted keys. With `alerts`, the hashed object also includes the SHA-256 of the rules and label map bytes.
The card hash is the SHA-256 of the card without `gates`, `pair` and `unpaired`, and the profile hash, serialized the same way.
Gates, `pair` and `unpaired` stay outside the card hash; anything else that changes what runs changes it.
`runner_version` leaves out the YAML files in `cards/` and `profiles/`, so a committed gate edit keeps the fingerprint and the card hash, and runs on either side of it compare.
An edit to a shipped profile keeps the fingerprint too, and changes the profile hash, which the card hash carries.
Every other committed edit under `nodejs/tests/scenarios/` outside `generator/`, `valves/` and `store/` still changes `runner_version`, a test file or the loader included.
The run store only records runs, so its edits leave `runner_version` alone; the calls that report to it live in `runner/` and `cloud/` and still count.

**Profiles.**
A profile has a `name`, per-traffic-kind rates under `traffic`, and role environment under `settings`.
Settings whose name starts with `KAFKA_PRODUCER_` configure the runner's load producer, which sends the generator's events to Kafka.
Every role gets every setting too, but no CDP role reads that prefix: the roles build their producers from `KAFKA_CDP_PRODUCER_*` and the per-producer config maps.
A scorecard records the profile's name and hash, never its numbers.

### Runner

```ts
// nodejs/tests/scenarios/runner/runner.ts
export interface Runner {
  up(signal: AbortSignal): Promise<void>
  run(loaded: LoadedCard, signal: AbortSignal): Promise<RunResult>
  runPair(loaded: LoadedCard, signal: AbortSignal): Promise<RunResult[]> // the control, then the faulted run
  down(): Promise<void>
}
```

- **Pairs.** `runPair` judges the control, then the faulted run, saves both scorecards, then publishes them, so each carries the other's run id. When the control is interrupted, or a restart is required after it, the faulted run does not run: the control's scorecard is published as `unjudged`, and the invocation exits 2.

- **Run id.** A fresh UUID per run, or the `runId` of the run manifest at `SCENARIO_RUN_MANIFEST` on a run host, which then runs one card, or one pair: the faulted run takes the manifest's `runId`, and the control its `controlRunId`, or a fresh UUID without one. A run host refuses more than one card id.
- **One process per invocation.** The Environment is an in-memory object that supervises the role processes, so `up`, every `run` and `down` happen in the one `main.ts run` process. Runs on one stack are sequential.
- **Order.** `run` calls `reset`, `seed`, `Judge.open`, then `drive` and `Valves.start` together, `Valves.releaseAll`, `converge`, `check` and `measure`, writes the evidence, and publishes the scorecard.
- **A failed reset stops the environment.** Later cards of the same invocation are skipped; run the command again.
- **Seeding is bounded.** `seed` runs on its own Postgres pool with a 5-second statement timeout and must finish within 60 seconds. When the bound passes or the run is interrupted, the runner destroys the pool's connections and requires a restart, as a write already sent may still land in the next card.
- **Status rules.**
  - `invalid` when a dependency the card did not break went away (Postgres, Kafka, Redis, the SES rate limiter's Valkey, PersonHog, the edge), the runner's event loop was too busy to hear one, a harness limit named at its step, the Cyclotron writer was interrupted without a valve, a valve was never observed, a valve was applied and never released or did not fail back, fewer than `minOffered` of the target units counted as offered, a traffic kind could not offer a unit it requires, the run was interrupted, or the evidence could not be written. The run could not judge, so each of these outranks a failed invariant, except a valve that was never observed. A refused failover request outranks each of them except an interrupted run, because it ends the drive early.
  - `failed` when the stack did not converge, any invariant failed, or a Node role exited without a valve causing it, even if every delivery later arrives.
    A role that exits with a code, not a signal, while a valve with `roleExitGraceMs` holds, or up to that grace after its release, counts as caused by it. A valve that names the roles it can restart counts only their exits. `pg.drop_connections` sets 5 seconds: a consumer that loses its connection mid-write exits on purpose, restarts and replays. `pg.failover` sets 5 seconds after the fail-back finished, for every role that writes to Cyclotron. `pg.commit_reply_lost` sets 5 seconds, since the role loses its connection mid-write too. `pg.writer_down` sets 5 seconds for every role that writes to Cyclotron. `pg.enqueue_refused` sets none: Postgres answers a refused enqueue on a working connection, so a role that exits on one fails the run. The scorecard's `role_restarts` lists each exit a valve caused this way, with when the supervisor relaunched the role. A signal, or an exit code of 128 or more that reports one, such as a SIGKILL or an out-of-memory kill, still fails the run, and so does any exit after a valve that failed to apply.
    An unexplained exit, a failed invariant or a stack that did not converge outranks a valve that was never observed: the run fails, and the reason also lists every unobserved valve.
    An exit no valve's grace covers, while another database valve, such as `pg.failover` on `cyclotron`, was applied, still fails the run, and its reason names that valve.
  - **Cyclotron interrupted without a valve.** The writer probe failing 5 times in a row, or once with a SQLSTATE of class `08` or `57P01`, in a write that ended before the first valve's intent or began after the drive and every release ended. When no valve applied, every write counts. A failure inside a valve's phases belongs to the valve and is measured, not judged. An isolated timeout is not an interruption.
  - **A failed read after the drive.** A truth read, or a poll of the unfinished jobs, that fails in `converge` or `check` does not stop the run, and the reason names it. When the last read of `converge` failed, `unfinished_jobs` is `null` and the missing deliveries are unknown, so neither fails the run, `at_least_once` and `bounced_suppressed` stay out of `invariants_failed`, and a run that fails on nothing else is `invalid`. A read that fails later leaves both as `converge` read them. The final read in `check` reads up to the head it takes first, tries each page up to three times with a 30-second bound, and stops when the run is stopped. It then reads again to a later head until a read adds none of this run's records, its pages show none past its head, and its last page is not a full page that ends at its head, at most three reads in all, so a resend the edge accepts during the read still counts. When the third read still adds some, `no_loss` is unjudged and names it. When it cannot finish, the reason names a harness limit at the record it reached. Within the 30 seconds between receipt queries on dev, every truth read of the judge fails again with the last query's error until a fresh query succeeds. The live log keeps showing the last records it read.
  - `passed` otherwise.
- **Exit code.** The status's code, or 3 when the scorecard variables are set and the scorecard was not read back. A run interrupted after the capture keeps the status's code. Evidence files that could not be written make the run `invalid`, exit 2.

### Environment

```ts
// nodejs/tests/scenarios/environment/environment.ts
export interface Environment {
  up(signal: AbortSignal): Promise<void>
  reset(settings: Profile['settings']): Promise<void>
  edgeUrl(): string
  role(name: Role): RoleHandle
  actuate(action: Action): Promise<Actuation>
  dependencyHealth(): Promise<{ healthy: boolean; down: { name: string; reason: string; unanswered: boolean }[] }>
  exits(): RoleExit[]
  groupLag(group: string): Promise<number>
  down(): Promise<void>
}

export type Action =
  | { kind: 'kill'; role: Role }
  | { kind: 'freeze'; role: Role }
  | { kind: 'pg.terminate'; share: number }
  | { kind: 'edge.fault'; rule: FaultRule }

export type RoleHandle = { name: Role; url: string; metricsUrl: string }
```

- **Role handles.** `role(name)` returns the role's base `url` and its `/_metrics` URL, which the runner's sampler scrapes.
- **`up` owns the stack.**
  - It takes a lock on its state directory, so one runner uses it at a time.
  - It stops the leftovers of a crashed invocation: processes whose marker names its state directory.
  - It refuses to start, exit 2, and names the command that stops each one, when a stranger runs: a CDP process without its marker, or another runner's roles. It also refuses while a port it needs is held, and while the events consumer group keeps a member it did not start.
  - When the dev stack is not up, it saves the stack's units in its state directory, the `workflows` intent and the units it leaves out, and generates a dev config from them with a bare `hogli dev:generate`, so no unit name reaches a command line. It changes the config's compose call to `up --pull always --no-recreate -d`, and refuses to start with a `StackNotReadyError` when hogli's compose proc differs in any other way from the one it generates today: one `up` and then its logs, and no key but the ones hogli writes, so no `cmd` or merge key. So it never recreates a service another worktree runs. It starts the stack with `hogli up -d --custom <config>`, which leaves the box's saved settings alone, and gives the first start an hour to become ready, because a fresh host builds the Rust services first. It always waits with `hogli wait`, and a cancelled run stops that wait.
    - The `nodejs` unit is left out because, with no capability group set, it runs every CDP consumer, which would share the events consumer group and the job rows.
    - The frontend, the `ingestion` unit and the tunnel unit are left out because no card uses them. The cards produce their events straight to the CDP events topic, and `ingestion` would race the migrations of a fresh database.
  - It waits until Postgres has the migrated tables the roles read, as **Several worktrees share one dev stack** says.
  - It starts the edge and cdp-api, waits until the email and webhook templates exist in Postgres, syncing them with `hogli dev:sync-hog-templates` when they are missing, and then starts the other roles. Roles cache a missing template, so they must not start first.
- **`reset` is complete.** It runs before every card, so a failed or crashed run never poisons the next. In order:
  1. Stop every role: `SIGCONT` then `SIGTERM` to each process group, `SIGKILL` to what is left after 10 seconds. A role still running 2 seconds after `SIGKILL` fails the stop, naming its pid.
  2. Wait, for up to 45 seconds, until the roles' consumer groups have no members. A killed consumer stays a member until its session times out.
  3. Clear the edge's faults.
  4. Delete unfinished jobs from `cyclotron_jobs`.
  5. Clear the SES rate limiter's bucket.
  6. Move the roles' consumer groups, the events consumer's and the SES webhook consumer's, to the end of their topics with `rpk group seek <group> --to end --topics <topics> --allow-new-topics`. Without the topic list, a group that never committed is not moved.
  7. Start the roles with the profile's settings and wait for each role's `/_health`.

  Stopping first means no in-flight batch from an earlier run can recreate jobs after the clear.

- **Killed roles come back.** After any exit the Environment restarts the role after 2 seconds, as Kubernetes would, and records the exit, marked as caused by a valve or not.
- **Actuation.** Each action is observed within 10 seconds or not at all.
  - `kill` sends `SIGKILL` to the role's process group and is observed when the old process is gone.
  - `freeze` sends `SIGSTOP` and is observed when `/proc/<pid>/stat` shows state `T`.
  - `pg.terminate` runs `pg_terminate_backend` on the `share` of role backends, rounded up, on every Postgres server the role settings name with a `postgres://` or `postgresql://` URL, such as a read replica. Loopback names and the default port count as one server. It sweeps again every 100 milliseconds until release, so `for` is the length of the outage and few writes finish between sweeps. It is observed when a sweep terminated at least one backend. A sweep that fails after the first ends the outage, and the release reports the failure.
  - `edge.fault` holds a fault rule on the edge process with `EdgeProcess.hold` and lifts it on release. It is observed when the edge first answered a request with it inside the 10-second window and before the hold ended, and stops waiting when the hold ends. A hold that ended before the observation began is not observed.
- **Consumer lag.** `groupLag(group)` reads a consumer group's total lag with `rpk group describe`.
- **Connection drops spare the runner.** Every role starts with `PGAPPNAME=scenario-<role>`, which node-postgres uses for pools that set no `application_name`, Cyclotron's pools included. `pg.terminate` only terminates backends whose `application_name` is a role's mode or starts with `scenario-`; the runner's own connections use another name.
- **Dependency health.** `dependencyHealth` checks Postgres, Kafka, Redis, the SES rate limiter's Valkey and PersonHog, asks the edge's `GET /_health` for a 200, and returns each failed check with its error and whether it ran out its timeout without a typed answer.
- **The roles' environment.** Every role starts from `src/index.ts` under Node with the `tsx` loader (`node --import tsx`) in development mode, as its own process group, with:
  - `PLUGIN_SERVER_MODE`, its own `HTTP_SERVER_PORT`, `PGAPPNAME`, and the marker;
  - `SES_ENDPOINT` at the edge, `SES_REGION`, and placeholder `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` with `AWS_PROFILE` unset, because the SES client takes its credentials from the SDK's default chain;
  - `HTTPS_PROXY` at the edge, `NODE_EXTRA_CA_CERTS` at the edge's certificate authority, and `EXTERNAL_REQUEST_PROXY_TEAMS` unset;
  - `PERSONHOG_ENABLED=true` and `PERSONHOG_ADDR`, without which no CDP role boots;
  - `ENCRYPTION_SALT_KEYS`, which the email worker needs to sign tracking codes, and `WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET`, both shared with the runner;
  - the profile's settings.

### Provider edge

```ts
// nodejs/tests/scenarios/provider-edge/index.ts
export function startProviderEdge(options: {
  port: number
  configurationSets?: ConfigurationSets // validated as SES does, for the fake-ses adapter
  trackingKeys?: string // ENCRYPTION_SALT_KEYS, to read the action id from the tracking code
  caDir?: string // creates the CA and leaf certificates; without it the edge serves plain HTTP only
  region?: string // the SNS certificate's host is sns.<region>.amazonaws.com; us-east-1 when unset
  feedbackUrl?: string // cdp-api's SES webhook, where a bounce fault and the feedback shares post their notifications
}): Promise<ProviderEdge>
```

```ts
// nodejs/tests/scenarios/provider-edge/process.ts
export function startEdgeProcess(
  options: EdgeProcessOptions, // port, trackingKeys, caDir and feedbackUrl
  deadlines?: EdgeDeadlines // startsWithinMs 60 seconds, answersWithinMs 30 seconds for each IPC call
): Promise<EdgeProcess>
export type EdgeProcess = {
  url: string
  caCertPath?: string
  pgProxyOf(upstream: string): Promise<string> // the URL of the edge's Postgres proxy for that database
  hold(rule: FaultRule): Promise<FaultHold> // the rule goes to the edge process as plain data
  clearFaults(): Promise<void>
  close(): Promise<void> // resolves once the process has exited and its port is free
  readonly pid: number | undefined
}
export type FaultHold = {
  observed(holdEnds?: AbortSignal): Promise<boolean> // waits in the runner on the edge's firstAppliedAt for the fault, within 10 seconds and before the hold ends
  accepted?(until: AbortSignal): Promise<boolean> // waits on the same firstAppliedAt with no window, until the fault answered or the signal aborts
  release(): Promise<void> // removes the fault in the edge process, as DELETE /_faults/:id does
}
```

```text
POST   /_faults      { name, params, match?: { host? | recipient? }, dose?: { count } | { share }, for? }  -> 201 { id }, or 400 { problems }
DELETE /_faults/:id
DELETE /_faults      clears every fault
PUT    /_feedback    { delivery?, hardBounce?, softBounce?, complaint?, open?, click? }  -> 204, or 400 { problems }
DELETE /_feedback    stops the feedback for sends the edge accepts
GET    /_truth?after=<seq>&limit=<n>   -> { records: TruthRecord[], next: number }, at most 1000 records a page
GET    /_truth/head  -> { head }, the last record's seq, 0 when empty
GET    /_health
```

```ts
export type TruthRecord = {
  seq: number // strictly increasing, never reused, survives fault clears
  at: string
  kind: 'ses.send' | 'ses.feedback' | 'webhook'
  unitId?: string // from the recipient or the webhook path
  actionId?: string // from the signed tracking code, or the webhook path
  flowId?: string // the sending flow, from the signed tracking code
  invocationId?: string // the sending invocation, from the signed tracking code; a new job can reuse it
  status: number // what the edge answered, or the 2xx it took before an ambiguous fault dropped the answer; for ses.feedback, what cdp-api answered the edge
  fault?: string // the fault that shaped the answer
  detail: Record<string, unknown>
}
```

- **Card faults.** `ses.reject` (type `bounce` or `rejected`), `ses.throttle` (`rate` per second, no dose; sends over the rate get SES's throttling error), `dest.status` (`code`), `ses.ambiguous` and `dest.ambiguous` (`accepted`), `pg.enqueue_refused`, which refuses the enqueues its dose takes, `pg.commit_reply_lost`, which lets Postgres commit the enqueues its dose takes and closes the client's connection before the answer, and `pg.writer_down` (no dose), which closes every connection to Cyclotron on the next message its client sends, before Postgres reads it, and so refuses each new connection at its startup, for as long as it holds. An ambiguous fault closes the connection without an answer. With `accepted: true` the edge first takes the request and records its 2xx in the truth, as a provider that accepted the request before the answer was lost; with `accepted: false` it records nothing. Only an accepted ambiguous send counts against a throttle. A dose is a count or a share of matching requests; `for` bounds it in time. A throttle answers before every other fault, whatever order they were added in, and every send it lets through counts against its rate, bounced sends included. The edge stamps the time each fault first answers a request on the fault that answered, whether that is the throttle or a fault behind it. The fake-ses adapter's own faults, such as a dropped connection, stay outside this vocabulary.
- **Correlation.** The generator puts the unit id where the delivery path carries it unchanged, so the edge parses ids and the Judge never parses payloads:
  - email: the recipient `<unit id>@www.example.com`. The domain has an address record, so the pre-send MX check lets it through. The edge reads the action id from the `X-PostHog-Tracking-Code` header with the tracking code signer and the roles' `ENCRYPTION_SALT_KEYS`;
  - webhooks: the path `/u/<unit id>/<action id>` on `hooks.example.com`, with the action id written into each seeded webhook step.
- **Feedback.** On a `bounce` the edge answers the send, then posts a signed SNS notification (signature version 1) to `feedbackUrl`: a `Permanent` bounce with the recipient in `bouncedRecipients`, carrying the original send's message id, destination, configuration set, tags and headers.
  - It posts for every send that names a configuration set, as SES publishes events only for those. For a send that names none it posts nothing and records an `ses.feedback` with status 0.
  - It refuses a bounce fault unless it has both a feedback URL and a `caDir` to sign with: `POST /_faults` answers 400 on `params.type`.
  - **Feedback shares.** `PUT /_feedback` sets the share of sends that get each SES event, as SES posts them for every email it accepts. The runner sends the profile's `feedback` before each run's offers, or clears it when the profile names none. The shares count the sends the plan sees: accepted sends that name a configuration set and that no bounce fault answered. `delivery`, `hardBounce` and `softBounce` are each send's one outcome and add up to at most 1, `complaint` and `open` are at most `delivery`, and `click` is at most `open`. The edge spreads the outcomes over those sends by their shares, so each count follows its share, though with uneven shares it can trail it by more than one. `complaint` falls on delivered sends, at `complaint / delivery` of them. `open` falls on delivered sends on a configuration set with open and click tracking, at `open / delivery` of those, and `click` on opened sends at `click / open`. A send on the configuration set without tracking gets no `Open` or `Click`. The Environment gives the edge the workers' configuration sets from each card's settings when the card starts, and the edge 404s a send on any other configuration set. The edge posts every notification to the first cdp-api replica, so a profile with feedback shares that starts more than one cdp-api replica is refused at load. It posts a signed notification for each event, one send's events in turn, after it answers the send. `GET /_truth/head?waitMs=<ms>` waits up to `waitMs` for the posts still in flight, posts that start while it waits included, and its `feedbackInFlight` counts the sends whose feedback it did not wait out. The judge's final reads wait up to their read bound less one second, and they settle on the run's sends only, so feedback that lands between them does not count as new sends. When feedback is still in flight at the final read, `no_loss` is unjudged and every `counter_drift` drift is unknown, each with the reason `feedback in flight at the final read`, and a run that nothing failed is `invalid` with it, on any card. Each post is an `ses.feedback` record with no fault, and `detail.feedback` names its `eventType`, the `postedAt` time it was sent and the `durationMs` cdp-api took to answer it.
- **Holds without HTTP.** `EdgeProcess.hold(rule)` adds a fault over IPC, for the Environment's `edge.fault` action, and returns `observed`, `accepted` and `release`. `ProviderEdge.hold(rule)` does the same in process, for Jest.
  - The fault list records `firstAppliedAt`, when the fault first answered a request.
  - `observed` polls until that time falls inside a 10-second window from its call (`answeredInWindow`), the window passes, or the hold's signal aborts, and then answers whether it did.
  - `accepted` polls with no window until the fault first answered or its signal aborts. `edge_accepted` waits on it.
  - `release` removes the fault and answers the requests it holds whose connection is still open. Removing a fault over HTTP, one or all, does the same.
- **Recipients.** A record's recipients are what the edge received: the addresses in an SES send's `to`, `cc` and `bcc`, kept in `detail.message`, or a webhook's host. `no_loss` counts accepted effects per unit, action and recipient from them.
- **Postgres proxy.** `ProviderEdge.pgProxyOf(upstream)` opens a proxy for a database on first use, on a port of its own, and forwards the wire protocol both ways. A card that names `pg.enqueue_refused`, `pg.commit_reply_lost` or `pg.writer_down` starts its roles with `CYCLOTRON_NODE_DATABASE_URL` on the proxy for the database each role would reach, a profile's setting or a pooler included; every other card connects them straight to the database, so its numbers carry no proxy hop. The runner's own reads, topology and `pg.drop_connections` use the database behind the proxy. The fault refuses an `INSERT INTO cyclotron_jobs` by renaming the table after the fault before it reaches Postgres, so Postgres answers with its own `42P01`, and fails the transaction and skips the rest of the pipeline as it would for any failed statement. A refusal counts against its dose at the rename, and marks the fault observed once the edge passes Postgres's answer on to the client. The proxy matches a statement that opens a `Parse` or a simple query, so an insert after another statement in one query, or one prepared under a name before the fault was armed, passes; Cyclotron's enqueues are unnamed single statements. Postgres ends each simple query and each `Sync` with one ready report, in the order the client sent them, so the proxy pairs each report with the cycle it closes. A lost commit reply holds the answers of a cycle that carries an enqueue, and of every later cycle in its transaction, until the report that closes it. Answers that arrive before the client syncs pass at once, so a client that waits on them never stalls. When the report says the connection is idle, the enqueue inserted at least one row, and no answer in the cycle is an error or a `ROLLBACK`, the transaction committed. The fault takes its dose there, closes the client and the server connection without passing the answers on, and counts as observed at once. An enqueue that inserts nothing, fails or rolls back passes its answers on and keeps the dose. A transaction that recovers from an error through a savepoint, or a simple query that runs more statements after its commit, passes too. The client sees its connection lost after the commit, as a database that went away before it answered, so whatever retries the enqueue writes the jobs a second time. A pair's control reaches Cyclotron through the proxy too, so the two runs differ in the fault alone. A database URL whose query names `host`, `hostaddr` or `port` is refused, since `pg` would connect there instead of to the proxy. The edge answers an encryption request "no", so a client that requires TLS stops at the connect.
- **Read proxy.** `ProviderEdge.pgReaderOf(upstream)` opens a second proxy for the main read database. A card that names `pg.read_throttle` or `pg.read_pool_exhausted`, or reads `pg_read_bytes` or its bar, starts `cdp-processed-events` with `DATABASE_READONLY_URL` on it, as production reads through a read pooler; every other role and card reads straight from the database. The proxy runs no Cyclotron fault. While a throttle holds, the proxy passes the server's answers after a connection's login to the client at `bytesPerSecond`, shared by every connection on its pooler, and adds `latency` to each chunk. A pooler answers a login itself, so the login passes at once. The proxy pauses reading from the server while chunks wait, so Postgres meets backpressure as it would from a slow link. Once the throttle ends, the answers it still holds pass within a second, and a client that leaves drops the answers held for it and closes its server connection. The runner's own sweeps and probes read the database behind the proxy. The fault counts as observed once it first holds bytes back, anywhere in its hold rather than in the 10-second window of other edge faults, since the consumer reads on its own schedule. With `poolers`, the proxy acts as that many poolers behind a load balancer: it hands each new connection to the next pooler in turn, and the connection keeps the pooler it first had for the rest of the run, unless a later throttle has fewer poolers than its number: then it moves to the pooler its number wraps to. Only the first `throttled` poolers, 1 by default, are slow, each on a link of its own. `pg.read_pool_exhausted` lets a connection log in, then holds the next query it starts while idle, as a pool with no free server connection does. A client inside a transaction already holds a server, so its queries pass. Once the fault that held the query ends, the proxy passes the query on within a second, even when another one starts at once. A query still held after `wait` gets PgBouncer's answer to a query that waited past `query_wait_timeout`: an error with code `08P01` and message `query_wait_timeout`, then a closed connection. It counts as observed once it first holds a query, anywhere in its hold.
- **Proxy and certificates.** With `caDir`, the edge creates its certificate authority and leaf certificates with the `openssl` CLI. Its CONNECT proxy terminates TLS for `hooks.example.com` and `sns.<region>.amazonaws.com`, where it serves its SNS signing certificate, and tunnels every other host unchanged. cdp-api only accepts a certificate URL on that host, so the edge serves it under the real name rather than the runner changing production code.

### Valves

```ts
// nodejs/tests/scenarios/valves/valves.ts
export type ValveContext = {
  environment: Pick<Environment, 'actuate'>
  probe: Pick<CyclotronProbe, 'runningJobs'>
  teams: number[]
  commits: () => readonly WriterSample[] // the writer probe's samples so far
}

export type ValveDefinition = Definition & {
  // Definition holds the name and the params schema
  target: z.ZodType<string>
  strandsRunningJobs: boolean // re-check `when` after apply
  roleExitGraceMs?: number // a role exit with a code while applied, or this long after release, is the valve's
  restarts?: readonly CdpRole[] // when set, only these roles' exits are the valve's
  journalsIntent?: true // the actuation records its own intent, right before its request
  apply(context: ValveContext, target: string, dose: unknown, holdMs: number): Promise<Actuation>
}

export interface Valves {
  start(entries: ValveEntry[], context: ValveContext): Promise<void> // schedules each entry; returns at once
  releaseAll(): Promise<void> // cancels pending entries, awaits in-flight ones, then releases; idempotent
  timeline(): ValveTimelineEntry[] // requested, applied, observed and released times, and any error
}
```

| Valve                    | Target              | Dose                                                                    | Acts through              |
| ------------------------ | ------------------- | ----------------------------------------------------------------------- | ------------------------- |
| `role.kill`              | a role              | none                                                                    | `actuate`, `kill`         |
| `role.terminate`         | a role              | `grace`, a duration                                                     | `actuate`, `terminate`    |
| `role.freeze`            | a role              | none                                                                    | `actuate`, `freeze`       |
| `pg.drop_connections`    | `postgres`          | `share`                                                                 | `actuate`, `pg.terminate` |
| `pg.failover`            | `cyclotron`         | optional `warmReader: true`                                             | `actuate`, `rds.failover` |
| `dest.status`            | `hooks.example.com` | `code` from 400 to 599, with a `count` or a `share`                     | `actuate`, `edge.fault`   |
| `ses.throttle`           | `ses`               | `rate` per second                                                       | `actuate`, `edge.fault`   |
| `ses.reject`             | `ses`               | `type` `rejected` or `bounce`; `share`, 1 by default                    | `actuate`, `edge.fault`   |
| `ses.ambiguous`          | `ses`               | `accepted` true or false, with a `count` or a `share`                   | `actuate`, `edge.fault`   |
| `dest.ambiguous`         | `hooks.example.com` | `accepted` true or false, with a `count` or a `share`                   | `actuate`, `edge.fault`   |
| `pg.enqueue_refused`     | `cyclotron`         | a `count` or a `share` of enqueues                                      | `actuate`, `edge.fault`   |
| `pg.commit_reply_lost`   | `cyclotron`         | a `count` or a `share` of committed enqueues                            | `actuate`, `edge.fault`   |
| `pg.writer_down`         | `cyclotron`         | none                                                                    | `actuate`, `edge.fault`   |
| `pg.read_throttle`       | `reader`            | `bytesPerSecond`, with an optional `latency`, `poolers` and `throttled` | `actuate`, `edge.fault`   |
| `pg.read_pool_exhausted` | `reader`            | `wait`                                                                  | `actuate`, `edge.fault`   |

- **Scheduling.** `at` fires at an offset from the drive's start. An entry with both waits out its `at` before its `when` asks the probe or holds the edge, and one released during that wait is never applied, released before its offset. `when` asks the probe once a second until `running_on_queue` holds; an entry whose predicate never holds before the drive ends is not observed. A `running_on_queue` entry whose valve strands running jobs, `role.kill` or `role.freeze`, asks again once observed, and an entry applied after its predicate stopped holding is not observed. `edge_accepted` holds one SES answer and applies the valve once the edge records the send as accepted. With `share`, the valve records the qualifying send's unit in `faults.json`. The edge answers the held send when the entry releases, unless its connection is gone.
- **Termination.** `role.terminate` sends SIGTERM to replica 0's process group, as a rollout does, and SIGKILL once its `grace` passes with the role still running. It is observed once the signal is sent. Its release waits for the exit, up to 10 seconds past the grace, and the timeline entry records `exit`: when the signal went out, when SIGKILL was attempted if the grace ran out, when the role exited, and its exit code or signal. A role still running 10 seconds past its grace fails the release, so the run is invalid. Those 10 seconds count from when the signal went out, not from the release, so a role that exits later fails the release however long the valve's `for` holds. The valve strands no running job on purpose, since a role given SIGTERM can finish its jobs before it exits. The exit counts as caused by the valve however the role exited. The loader refuses a `grace` over 5 minutes, so a stopped run releases the role within the window the host gives a release. Roles run without the `tsx` CLI as a parent, which would SIGKILL a role whose event loop is too busy to answer the SIGTERM at once.
- **Holds.** Every valve's `for` starts once `apply` returns, on one timer. The hold's signal aborts when that timer passes or the drive ends; observation waits on the same signal, and the valve releases once it aborts. So a `10s` hold lasts about 10 seconds however long observation took.
- **Observation.** Each entry must be observed within its valve's window, or the timeline records an error and the run is `invalid`, unless an unexplained exit, a failed invariant or a stack that did not converge already fails it. A broken harness never reads as a passing engine. An edge fault counts as observed only when the edge answered a request with it inside its 10-second window, so a hold shorter than the window ends observation sooner.
- **Release.** An applied entry that is never released makes the run `invalid`. An entry that was never applied has nothing to release.
- **Seeded targets.** The runner hands each entry a pick made of the card `seed` and the entry's place in `valves`. An edge fault with a `share` dose answers a request when a SHA-256 of the pick, the unit and the unit's attempt under that fault falls under the share. The unit is the ordinal at the end of the unit id, and each unit id draws its own attempts, so one card at one seed hits the same units in every run, whatever order their requests arrive in, while it is the only valve on its channel. A throttle, a held answer or a `count` dose that overlaps it on the same channel can take a unit first. A request that names no unit is keyed by its addresses or its host and path. A `count` dose still answers the first matching requests, and `pg.drop_connections` still picks backends at random. `pg.enqueue_refused` and `pg.commit_reply_lost` read no unit from an enqueue: a `share` answers enqueues in the order they arrive, and `faults.json` lists an empty `unitIds` for them. The edge records the unit id of each request a fault answered, and `faults.json` lists them under `unitIds`. Timing still varies between runs: a unit whose request lands outside the window is not hit, so `faults.json` records what fired rather than what the seed planned.
- **`pg.failover`** runs only on a run host: the runner reads `SCENARIO_RUN_MANIFEST` once and hands it to the valve, which throws without it, so the run is `invalid`. It acts only on the manifest's run cluster, `scn-<run id>`, through the `aws` port.
  - **Preconditions.** The caller is in the manifest's account, the lease outlasts the hold plus twice the 5-minute observation deadline, one to settle and one to fail back, the cluster is `available`, carries `scenario-run=<run id>` and has exactly two members, the run's writer, still writing, and its reader, and the reader's capacity read passes. That read asks CloudWatch for the reader's one-minute `ServerlessDatabaseCapacity` averages and maxima over the last 10 complete minutes. The answer passes the check under **Reader capacity**, and every minute it returns is at or above the manifest's `readerMinAcu`. Its last five minutes, counted across both statistics, are consecutive, and the newest ended at most 3 minutes ago. Each of those five minutes has both an average and a maximum, an average at or under its maximum, and both at or under the manifest's `readerMaxAcu`, the profile's `readerAcu.max`, even when the metric lags and some of them fall before the 5 minutes ahead of the check. Only the averages inside the 5 minutes before the minute of the check, the window the controller judges before T0, must be at or under the manifest's `readerIdleMaxAcu`. The host and the controller judge a minute by the same rules in `environment/reader-capacity.ts`; only the host also refuses a minute that lacks one of its two readings. A dose of `warmReader: true` skips the idle check alone, so a card can fail over onto a reader that is already scaled up. A manifest without `readerMaxAcu` comes from a lease before the field, and refuses, so lease the run again. A manifest without `readerIdleMaxAcu` refuses and names `readerAcu.idleMax`, the cloud profile field it comes from. A manifest without `readerMinAcu` comes from a lease before the field, and refuses. The lease is checked last, right before the request, because the reads before it can take up to 5 minutes. A failed precondition throws before any request, so the timeline records no intent. So does a precondition read AWS has not answered when the valves release or 5 minutes pass.
  - **Apply.** It records `intentAt` right before one `failover-db-cluster` request to the reader, sent once with no retry, and sends none once the valves released. Observation runs from the intent, so a promotion counts while the answer to the request is still pending. A client error code is a refusal, and a refusal ends the drive at once: the run is `invalid`, with the refusal as its reason, whatever the judge finds. A server fault, a response lost in transit, or no answer by the valves' release or 5 minutes may have started the promotion, so it is observed, never resent.
  - **Observation.** Three instants, each in the entry's `observations`: the control plane shows the reader as writer (`cluster_writer`), the pooler's SQL session reaches the reader out of recovery (`sql_writer`), and the writer probe commits its first row on the reader (`first_probe_commit`). A commit that still lands on the old writer does not count. Each stage polls on its own, so a stalled cluster read never delays the other two. Each instant is stamped when the answer arrives, and one that arrives more than 5 minutes after the intent does not count. The card measures each as `seconds_to_<name>` from the intent.
  - **Release.** It first waits up to 5 minutes for the cluster to be `available`, so a promotion still in flight lands before it decides. When the promotion was not refused and the control plane never showed the reader as writer, it also waits for the writer to move, since the control plane can show the old writer for a while after it accepted the request; a writer that never moves is recorded as `releaseError`, because the request may still land. It never waits for the answer to the failover request. Then a fail-back to the original writer under the same load, unless it already writes, with its own `releaseIntentAt` and `releaseObservations`. The fail-back phase starts at `releaseIntentAt`, and its observation runs from there while the answer to its request is still pending. A cluster that never settles, or a fail-back that is refused or not observed, is recorded as `releaseError` and makes the run `invalid`. The run host gives a stopped card the full 10 minutes of settle and fail-back, plus 5 minutes for its scorecard and evidence, before systemd kills it.
- **Adding a valve** is one `ValveDefinition`. Cards name valves, never backends.

### Generator

```ts
// nodejs/tests/scenarios/generator/generator.ts
export function seed(loaded: LoadedCard, postgres: PostgresRouter, signal: AbortSignal): Promise<SeedState>
export function drive(
  loaded: LoadedCard,
  seeded: SeedState,
  journal: Pick<Judge, 'record'>,
  signal: AbortSignal,
  context: DriveContext
): Promise<{ targetUnits: number; offeredUnits: number }>
```

- **Seed.** Each card seeds its own teams, so checks scope by team, and one verified email integration per team, which every send needs. Each traffic kind builds its flow with `FixtureHogFlowBuilder`; `insertHogFlow` writes it, skipping Django's validation, so the seed compiles each step's inputs with `compileHog` as Django would. Email steps read the recipient from event properties, because the hogflow worker resolves the person again from storage, and a missing person does not stop the flow.
- **Intakes.** Events go to the topic the events consumer reads. Transactional sends go to cdp-api's template route, in turn to each cdp-api replica the profile starts. A retry goes to the next replica, as a load balancer would send it. The loader refuses a `role.kill`, `role.terminate` or `role.freeze` valve on cdp-api while the profile runs more than one, because the valve stops replica 0 only and the runner would keep sending to it.
- **Pacing.** Each traffic kind offers `ratePerSecond` units for the drive's duration, from its profile entry. Sampling uses the card's `seed`, so two runs of one card offer the same sequence of units.
- **No retries, except keyed sends to cdp-api.** Every unit, its answer and its expected deliveries are recorded, refusals included. A call that gets no answer is recorded as a transport error. A transactional send or an incoming webhook that cdp-api answers with a 5xx is sent again with the same idempotency key, so cdp-api enqueues the unit at most once: a retry after a send it took returns that send. The unit is recorded once, with its final answer, its retries as `retries`, and the milliseconds cdp-api took to answer each attempt as `attemptsMs`. An attempt that got no answer has no time. A retry still running when the last step ends does not move the drive's end: the measured phases close with that step, and the runner waits for the retry before the run converges. A run that stops ends a retry at its next wait.
- **Load.** `offeredUnits` counts every unit offered to a CDP role's intake, such as cdp-api, once however often it was retried, whatever it answered and whenever the answer arrived, and every event Kafka acknowledged by the drive's scheduled end. A refusal or transport error from a role is the engine's answer, which `refused_at_intake` judges. A failed or late Kafka produce does not count, because Kafka is a dependency. So a generator that falls behind, or a Kafka that refuses enough events, makes the run `invalid`.
- **Follow-ups.** `bounce_followup` sends a follow-up only after its unit was accepted. It waits up to 60 seconds for cdp-api's 200 to the bounce feedback in the edge's truth, then for `Environment.groupLag` of the `cdp-ses-webhooks` group to reach zero. It stops waiting at once when the edge took the unit's send without a fault, as it does for a send that reaches SES after the runner released its faults at the drive's end. When the feedback was refused, the send went through or the bound passes, the journal records why the follow-up was not sent.
- **Stopping.** When the drive stops, pending follow-ups send nothing, and the drive returns only after every follow-up it started has settled.

### Judge

```ts
// nodejs/tests/scenarios/judge/judge.ts
export interface Judge {
  open(seed: Pick<SeedState, 'teamIds'>): Promise<void>
  record(unit: JournalEntry): void // synchronous; never blocks the generator
  converge(withinMs: number, signal: AbortSignal): Promise<Convergence>
  check(
    invariants: Named[],
    gates: Record<string, number>,
    run: { janitorResets: number; unobserved: string[] } // unobserved: why each valve was not observed
  ): Promise<InvariantResult[]>
  evidence(): { journal: JournalEntry[]; truth: TruthRecord[]; fetchRetries: number } // journal.json and truth.json
}

export type InvariantResult = {
  name: string
  passed: boolean
  observed: number
  gate?: number
  violation?: string // the first violation
  unitIds: string[] // up to 5
  unjudged?: string // why the invariant could not judge this run
  missing?: string[] // up to 5 unit ids with too few effects, for no_loss
  extra?: string[] // up to 5 unit ids with too many effects, for no_loss
}

export type JournalEntry = {
  // ...
  expect: {
    deliveries: string[] // action ids; an action left out expects no effect, such as a send to a suppressed recipient
    dueAt?: number // epoch ms the unit's deliveries fall due, for work scheduled later
  }
}
```

- **Open** starts reading the truth at the edge's `/_truth/head`, so records from earlier cards never enter this card's evidence.
- **Converge** polls the truth and the probe until every expected delivery of every accepted unit has a record and no job for the card's teams is unfinished, or the bound passes. A check that finds both only after the bound still counts as not converged. Past the bound the Judge still runs the invariants.
  The truth `seq` and the time at which `converge` returns are the run's recovery horizon. Each poll reads the truth, then the job count, then the truth again, and converges only when no record of this run's units arrived during the count, so another run's sends do not hold it. So a send or a retried status that lands during a zero count is inside the horizon, and its retry gets its chance. An interrupted `converge` sets none, and so does one whose last read of the truth or the job count failed: `no_loss` is then unjudged and names the failed read. A job count of 0 read beside a failed truth read is reported as unknown, so the run is `invalid`, while a backlog still fails it. The job count covers every retry that has not happened yet: webhook steps reschedule their own hogflow row, and a throttled email reschedules its send, as does an email whose request never left the worker.
- **Invariants.**
  - `at_least_once`: every expected delivery has a 2xx in the truth, with two exceptions.
    - A fault answered its last attempt with a code the caller never retries: for webhooks, a 4xx or 5xx outside `RETRIABLE_STATUS_CODES` in `cdp-fetch.ts`, which the check imports so the two never drift; for SES, a 4xx whose error type is neither `TooManyRequestsException` nor `ThrottlingException`, which the edge records in the truth, or no answer at all, status 0, because the email service never resends a request that may have reached SES.
    - A webhook's faulted attempts reached the hogflow worker's `CDP_FETCH_RETRIES`, read from its settings as the worker reads it. The runner passes it to the Judge as `fetchRetries`.

    A retried SES code that answers every attempt still counts as missed.

  - `duplicate_sends`: 2xx answers per unit and action beyond one, at or under the jobs the janitor reset during the run plus `gates.duplicate_sends`. Rejected attempts are evidence, not duplicates.
    A lease queue replays a job whose holder stalled after its send landed, so each reset allows one resend. One unit can take more than one: a job can be reset again, and an email unit passes through a hogflow job and an email job.
    The runner reads the resets from the janitor's `cdp_cyclotron_v2_janitor_stalled` counter in the sampled metrics, summed over its replicas and restarts, and passes them to the Judge as `janitorResets`. The counter also counts jobs that stalled before they sent, so the bound is loose on a card that stalls many jobs; the scorecard's `janitor_resets` shows how loose.
  - `resent_after_possible_send`: SES requests per unit and action sent after the first request that may have sent the email, at or under the jobs the janitor reset during the run plus `gates.resent_after_possible_send`. A request may have sent the email when the edge answered it 2xx or 5xx, or read it and gave no answer. A throttle or another 4xx before it is not counted, because SES refused that request.
  - `bounced_suppressed`: every unit whose send the `ses.reject` fault bounced has a follow-up that cdp-api refused with 422 `recipient_suppressed`. A follow-up that was not sent, was accepted, could not reach cdp-api or got another answer fails it, and so does a bounced unit with no follow-up.
    It also fails a unit whose follow-up was not sent though its send did not bounce. Two cases are let off: the fault refused the send outright, or the edge took the send without a fault after the run's last bounce, which needs a bounce earlier in the run.
  - `refused_at_intake`: refusals and transport errors the unit did not expect, at or under `gates.refused_at_intake`.
  - `no_loss`: exactly one accepted effect for each due, eligible unit, action and recipient at the recovery horizon. An accepted effect is a 2xx record in the truth. A missing effect counts only records at or before the horizon's `seq`, so a send that lands later never makes up for one. An extra effect counts every record `check` read, so a late duplicate still fails. It lists missing and extra effects apart, with up to 5 unit ids each, and `observed` counts both. When one flow sent an effect in more than one request, the extra effect names the path that resent it, from the requests' invocation ids. Several invocation ids sent it: a replay before the queue. One invocation id sent it more than once: a lease reclaim, a retry inside the job, or a new job enqueued under the same id. The janitor's sampled reset count names no job and can miss a reset, and an id can outlive its job, so the check does not tell these apart. The violation shows the first extra effect with a path, ahead of earlier ones without. An effect that two flows sent once each, that one request sent to a recipient twice, or whose sends carry no invocation id, such as a webhook's, names none.
    - Each journal entry declares what it expects, and the check infers nothing from status codes. A unit the intake accepted expects one effect for each expected delivery, two when its follow-up was accepted too. Each flow may send once, so the two must come from two flows: a first flow that sends twice is extra, and the missing follow-up is missing. Every recipient must get the expected effects, not only one of them. A unit the intake refused with a status expects none. A unit whose intake could not be reached may have one or none, because the intake may have taken it before the reply was lost.
    - An action the entry leaves out of `expect.deliveries`, a delivery whose `expect.dueAt` falls after the horizon, or an email whose last SES request the edge read and left unanswered, expects none, though it may still have one. A fault that ends a flow, such as a status the caller never retries, still leaves that flow's effect missing, so a card that injects one does not list `no_loss` yet.
    - An effect beyond what a unit expects is extra. Unlike `duplicate_sends`, nothing is allowed for jobs the janitor reset, and the check takes no gate.
    - The check is unjudged, and the run `invalid` when nothing else failed, when the last truth read failed, the truth skips a `seq`, `converge` was interrupted, a valve was not observed, or the edge accepted a unit of this run that the journal never recorded. When the only cause is an unobserved valve, the status reason names the valve once.
    - When the Judge could not read the job count at the deadline, the runner drops `no_loss` with `at_least_once` and `bounced_suppressed`, since deliveries may still have been in flight.
    - No ramp card that sets `stopOnBreak` lists it yet. Such a ramp judges its losses step by step, and a `no_loss` failure would replace the ramp's break reason. A ramp without `stopOnBreak` runs every step, so a card such as `workflow-webhook-intake-killed` can list `no_loss` and have it judged over the whole run.

- **Measurements.** Each has a unit in its definition. Every measurement below is better when lower but the `offered` and `accepted` counts of `webhook_trigger_outcomes`, `step_claims_per_second`, `step_host_busy_percent`, `step_role_cpu_cores`, `step_role_busiest_cpu_cores`, `step_writer_backends` and `step_writer_active_waits`, which a reader reads against the step's load; the definitions do not record that. The runner's sampler scrapes every role's `/_metrics` every 5 seconds from the drive's start to convergence, and `measure(measurements, evidence)` in `judge/measurements.ts` turns the samples and the Judge's evidence into values.
  - `role_cpu_seconds`, per role, seconds, lower is better: the sum of `process_cpu_seconds_total` increases, per process lifetime, so a killed role's restart does not reset it.
  - `role_rss_max_bytes`, per role, bytes, lower is better: the maximum of `process_resident_memory_bytes`.
  - `pg_read_bytes`, bytes, lower is better: what the main read database sent the events consumer through the edge's read proxy from the last sample at or before the drive starts to the first at or after it ends. It has no value without a sample on each side, as when the reads did not cross the proxy.
  - `role_restarts`, per role, restarts, lower is better: how many times the role exited during the run, whether a valve, its liveness probe or a crash caused the exit.
  - `delivery_latency_ms`, `p50`, `p95` and `max`, milliseconds, lower is better: from the unit's offer to the edge's first 2xx record for each delivery.
  - `webhook_trigger_answer_ms`, per ramp step, milliseconds: the `p50` and `p99` of the time cdp-api took to answer each attempt of a `workflow_webhook` unit, retries included, keyed `<percentile>_<scale>x`, such as `p99_10x`. A unit falls in the step that offered it, even when the generator offered it after that step's nominal end, and only driven steps are keyed. A step with no answered attempt is censored. A step where an attempt got no answer, such as a call that timed out, is marked `incomplete`, because that attempt has no time. Every step is marked `incomplete` when an interrupt or a valve refusal cut the drive short, because the generator drops the answers still in flight.
  - `webhook_trigger_outcomes`, per ramp step, triggers: the `workflow_webhook` units offered in each step, keyed `<outcome>_<scale>x`. `offered` counts them all. `accepted` counts a final 2xx. `rejected` counts a final 4xx, 429 included. `errors` counts a final 5xx or a call that got no answer, after the retries. `lost` counts an accepted unit with an expected delivery that has no 2xx record at or before the recovery horizon's `seq`, as `no_loss` counts it, so a delivery that lands later does not make up for it. It is censored whenever `no_loss` could not judge the run: the truth could not be read or never settled, it skips a `seq`, a valve went unobserved, the edge accepted a delivery the journal never recorded, or the run reached no recovery horizon. Every count is marked `incomplete` when an interrupt or a valve refusal cut the drive short. An interrupt after the drive leaves `offered`, `accepted`, `rejected` and `errors` exact. One during convergence also censors `lost`, because the run then reaches no recovery horizon. Without a horizon, its `_unmeasured` property names that first, then the truth read's error when that read failed too.
  - `role_exit_ms`, `sigterm`, milliseconds, lower is better: for the card's `role.terminate` entry, from the SIGTERM to the role's exit when the role exited without dying of a SIGKILL. A role that died of a SIGKILL is not measured in this release, whichever valve sent it, and a role whose exit never arrived is unmeasured; both keep the `sigterm` key with their reason. A card with more than one `role.terminate` entry is unmeasured with no key, since its exits have no stable key.
  - `lease_reclaim_ms`: not measured in this release. It publishes one unmeasured row, and its timing of a stranded send's resend comes in a follow-up.
  - `resent_invocations`: not measured in this release. It publishes one unmeasured `total` row, and a count of the invocations this run's units resent comes in a follow-up.
  - `counter_drift`, messages, closer to 0 is better: how far the production email counters drift from the sink's truth. It is a measurement, not a pass or fail bar.
    - After `check` reads the truth, the runner reads `app_metrics2` in ClickHouse for the run's teams, from the hour the run started, `app_source = 'hog_flow'`. It reads `email_sent`, `email_delivered` and `email_failed`.
    - The sink's count for each counter comes from the truth of this run's units:
      - `email_sent`: 2xx `ses.send` records.
      - `email_delivered`: `ses.feedback` records of `eventType` `Delivery` that cdp-api answered 2xx, which the profile's feedback shares post.
      - `email_failed`: not counted for now, see below.
    - Metrics arrive late: the worker flushes them after each batch, and ClickHouse consumes them from Kafka. So the runner reads again every second. It stops when no counter changed for 15 seconds, even when the counts already match the sink, so a late duplicate still shows. After a failed read, the 15 seconds start again at the next read that succeeds. After 60 seconds it keeps the last read and marks it incomplete. The reading is saved as `counters.json`.
    - Keys: `owed`, the email messages the journal owes by the recovery horizon, counted as `no_loss` counts them. For each counter, `<counter>` is the signed difference, counted minus sink, and `<counter>_counted` and `<counter>_sink` are the two sides. A metrics flush that fails, which the monitoring service logs and swallows, shows as negative drift.
    - On the local stack, which cloud run hosts also start, ClickHouse reads the `clickhouse_app_metrics2` topic through two Kafka tables, `kafka_app_metrics2` and `kafka_app_metrics2_ws`, and both point at the same broker. Most counts land twice. So the runner also counts the materialized views that read a Kafka table and write into `app_metrics2`, `writable_app_metrics2` or `sharded_app_metrics2`, saved in `counters.json` as `consumers`. When that read fails, `counters.json` keeps its error as `consumersUnread`, and the drift's `_unmeasured` reason quotes it. Unless exactly one view feeds it, the drift is unknown, and both sides stay. To read the drift with one consumer, detach `posthog.app_metrics2_ws_mv` for the run and attach it again after.
    - A side that cannot be read is `null` and censored, and its `_unmeasured` property says why. When ClickHouse cannot be read, the drift and `<counter>_counted` hold the read's last error, and `owed` and the sink counts stay. When the truth cannot be read, the drift and `<counter>_sink` are unknown, and `<counter>_counted` stays. When the run did not converge, or the edge kept accepting sends through the final truth reads, sends could still land while the counters were read, so the drift is unknown and both sides stay. When SES feedback was still in flight at the final truth read, every drift is unknown for the same reason. A send that the edge accepts only while the counters are read, such as a replay of an event still in Kafka, reaches the counters but not the sink, so it shows as positive drift. Without a recovery horizon, `owed` is unknown.
    - Some keys are always `null` and censored for now, and their `_unmeasured` property says why:
      - `email_sent_events`, the count of `$workflows_email_sent` events: the stack runs no ingestion, so the events that capture accepts never reach ClickHouse.
      - `email_bounced`: the edge records a bounce only after the SES webhook answers, so the sink can trail the counter while the read settles.
      - `email_failed` and `email_failed_sink`: the sink cannot tell a refused send that the worker retried and sent from a refused send that another invocation of the same unit sent, so it can miss a failure the counter holds. `email_failed_counted` stays.
  - `ses_feedback_ms`, `p50_<scale>x` and `p99_<scale>x` per ramp step, milliseconds, lower is better: how long the SES webhook took to answer each feedback post the edge sent for this run's units. A post counts in the step its `postedAt` falls in, and a post after the drive ends counts in the last step the drive reached; a step with no window gets no rows. Only answered posts count: a post that got no answer counts in `ses_feedback_posts` as an error, not here. A step where no post got an answer is `null` and censored. An answer that is not a 2xx and whose body could not be read keeps its status in `ses_feedback_posts`, but its time ran to the failed body read, so it leaves the latency too. A step where some posts got no status or no whole answer keeps the latency of the rest, censored, and its `_unmeasured` counts the posts it leaves out.
  - `ses_feedback_posts`, `posted_<scale>x`, `errors_<scale>x` and `rejected_<scale>x` per ramp step, posts, lower is better for errors and rejected: the feedback posts, those that got no answer or a 5xx, and those that got a 4xx. When the run did not converge or the truth never settled, every row of both is incomplete, since posts may still have been in flight. When the truth cannot be read, both measurements are one `null` row whose `_unmeasured` says why, and it is incomplete as well when the run did not converge or the truth never settled. When no post went out in the run, such as on a profile without feedback shares or a card whose traffic sends no email, every row of `ses_feedback_posts` is `null` and censored. Its `_unmeasured` says so, or says that SES feedback posts were still in flight at the final read when the edge still held some, which may be another run's.
  - `ses_notifications_lost`, `lost_floor`, `queued`, `recorded`, `skipped` and `failed`, notifications, lower is better for lost_floor: how many SES notifications the webhook queued and the consumer then recorded, skipped or failed over the run, from `email_tracking_ses_queued_notifications_total` across every `cdp-api` and `cdp-ses-webhooks` replica. `lost_floor` is `queued` minus `recorded` and `skipped`. It is `null` and censored when the run did not converge, since the consumer may still have been recording, when the final truth read failed, since a late or unanswered post may be missing from it, when the truth never settled, when an SES feedback post got no status or was answered after the run converged, since cdp-api may have queued it after the counters were read, when a `cdp-ses-webhooks` replica restarted, missed its last scrape, or was never scraped, since the consumer may have recorded notifications its counters do not show, when any notification failed, since its batch replays and `recorded` may count some twice, and when it comes out negative, since the counters do not show why. A batch whose flush alone fails replays with no counter, so `lost_floor` is a floor, not an exact count. Every row is incomplete when a `cdp-api` or `cdp-ses-webhooks` replica restarted, missed its last scrape, or was never scraped. A run where no replica counted a notification has no rows, unless a replica restarted, missed its last scrape, or was never scraped: then `lost_floor` is `null`, censored and incomplete.
  - `ses_throttled_requests`, `total`, `deliveries` and `max_per_delivery`, requests, lower is better: the SES requests the edge throttled for this run's accepted deliveries, how many deliveries SES throttled at least once, and the most throttles one delivery took. A send on the one-attempt path reschedules its job after each throttle, so there `total` is the reschedule volume; a pooled send's SDK retries count too. Every row is incomplete when the run did not converge or the truth never settled. When the truth cannot be read, it is one `null` row whose `_unmeasured` says why.
  - `step_claims_per_second`, per queue and ramp step, jobs per second: the claim rate from `cdp_cyclotron_jobs_processed` in each step, keyed `<queue>_<scale>x`, such as `hogflow_10x`, from the samples inside the step, and incomplete when a replica has a scrape gap in it or restarts in it. Read it against the step's offered rate to see whether the workers kept up.
  - `step_host_busy_percent`, per ramp step, percent: the run host's busy share in each step, from the `/proc/stat` samples the host ceiling also reads, keyed `<scale>x`.
  - `step_role_cpu_cores` and `step_role_busiest_cpu_cores`, per role and ramp step, cores: the `process_cpu_seconds_total` rate in each step, summed over the role's replicas and for its busiest replica, keyed `<role>_<scale>x`, and incomplete as `step_claims_per_second` is. Process CPU counts every thread of the process, so a busiest replica near 1 core suggests, but does not show, a saturated main thread.
  - `step_writer_backends` and `step_writer_active_waits`, per ramp step, backends: the Cyclotron database's client backends in `pg_stat_activity`, which the runner reads every 5 seconds straight from the writer, not through the poolers, averaged over the step. A read counts for the step in which the writer answered it. A run host hands the runner the writer as `SCENARIO_WRITER_URL`, which `host-prepare.sh` writes where only the host's root can read it once the cluster is migrated and seeded, and `host-run-card.sh` starts no card without it. A cloud run never falls back to another database: without the writer, every read fails as `no direct writer URL in a cloud run`, and the step reads unmeasured. `probes.json` keeps every read. The first is keyed by state, such as `active_<scale>x` or `idle_in_transaction_<scale>x`. The second counts only the active ones, keyed by what they wait on, such as `lock_<scale>x`, `io_<scale>x` or `cpu_<scale>x` when they wait on nothing. Both are incomplete when a read in the step failed, `0` and incomplete, keyed `<scale>x`, when failed reads leave no backend to count, and unmeasured, keyed `<scale>x`, when every read in the step failed or none landed in it. A local run without poolers also counts the runner's own probe sessions. A database user that cannot see other users' backends reads them in state `unknown`.
  - `step_dead_tuples_peak` (tuples), per ramp step: the highest `n_dead_tup` of `cyclotron_jobs` among the vacuum probe's reads in the step, which it takes every 10 seconds through the run's Cyclotron URL. A read counts for the step in which its query settled, from the step's start up to but not including its end, stamped on the runner's clock before the connection closes. The peak is incomplete when a read in the step failed, and unmeasured when every read in the step failed or none landed in it. Each read in `probes.json` also holds the raw counters the scorecard does not publish: the table's autovacuum count, each index's block and tuple reads, and the age of the oldest snapshot or transaction id and of the oldest idle transaction among the client backends the probe can see. A per-step increase of a counter depends on which read stands for each step edge and on statistics resets, so it is left to analysis of `probes.json`. Postgres hides other users' sessions from a role without `pg_read_all_stats`; `vacuumSettings.statsHidden` in the same file comes from one server-wide check before the drive.
  - `write_latency_p99_ms`, milliseconds, and `write_latency_recovery_seconds`, seconds, lower is better: the writer probe's commit latency through a `pg.failover` valve.
    - The baseline is the p99 of the probes that start and commit in the last 10 minutes before the valve. The bar is twice the baseline. Both publish as `baseline` and `bar`.
    - With under 30 seconds of baseline before the valve, neither measurement publishes anything.
    - The valve phase splits into whole minutes from its start, keyed `t<offset seconds>`. A minute's point is the p99 of the probes that commit in it. A minute with a failed probe, or a gap of more than 10 seconds between commits, is not recovered, and a gap marks it incomplete.
    - Write p99 points cover whole minutes only. The part-minute after the last whole minute publishes no point. A valve with no whole minute, after 30 seconds of baseline or more, publishes one censored `t0` point.
    - Recovery is the offset of the first minute after the last unrecovered one. It is censored when the bar is unknown or the last minute is unrecovered. It is also censored, with an `_unmeasured` reason, when a probe is in flight at the valve end, when a probe in the trailing part-minute fails or passes the bar, or when the writer idles for more than 1.5 seconds in it.
    - A minute's p99 from about 60 probes is its slowest probe, so one outlier can delay recovery.
  - `pickup_p99_seconds` and `pickup_recovery_seconds`, seconds, per queue, keyed `<queue>_`: job pickup lateness from `cdp_cyclotron_job_lateness_seconds` through a `pg.failover` valve.
    - Every key is `null` and censored: `<queue>_baseline`, `<queue>_bar`, each valve point and the recovery. The worker scrapes come every 5 seconds, so no scrape window ends at T0 or at a minute boundary, and `_unmeasured` says so.

### Cyclotron probe

```ts
// nodejs/tests/scenarios/probe/cyclotron-probe.ts
export interface CyclotronProbe {
  unfinishedJobs(query: { teams: number[]; queues: ('hogflow' | 'email')[] }): Promise<number>
  runningJobs(query: { teams: number[]; queues: ('hogflow' | 'email')[] }): Promise<number>
}
```

These are the runner's only queries against `cyclotron_jobs`. `unfinishedJobs` counts jobs that are `available`, scheduled for later included, or `running`; `runningJobs` counts the `running` ones, for a valve's `when`.
When Cyclotron gains its own read of the same counts, that read replaces this module.

### Vacuum probe

`probe/vacuum-probe.ts` reads the vacuum state of `cyclotron_jobs` into `vacuum` in `probes.json`: once as the probes start, around the drive's start, then every 10 seconds through the drive and convergence, and once more when the probes stop. Each read, failed or not, carries the runner's time when its query settled, before the connection closed. A read whose connection fails carries the time the connection failed, since no query ran.
Each successful read is one catalog query with no table scan: live and dead tuples, the autovacuum and vacuum counts, the last autovacuum, the start of an autovacuum running on the table, the sizes of the heap, its TOAST and each index, each index's block and tuple reads, and the ages of the oldest snapshot or transaction id and of the oldest idle transaction among the client backends the probe can see.
A failed read is kept with its error.
At the start, the probe reads the autovacuum and vacuum settings and the storage options of the table and its indexes into `vacuumSettings`.
A role without `pg_read_all_stats`, or a server with `track_activities` off, never sees an autovacuum worker's start.
So `vacuumSettings.statsHidden` records whether any other session's activity is hidden from the probe role, and each read counts in `untrackedWorkers` the autovacuum workers in this database that run with `track_activities` off.
When `statsHidden` is set, or `untrackedWorkers` is above zero, a sample's `vacuumingSince` can be `null` while autovacuum runs on the table.

### Scorecard

Each run, `invalid` runs included, writes one event:

| Field         | Value                                                     |
| ------------- | --------------------------------------------------------- |
| `event`       | `scorecard`                                               |
| `distinct_id` | `scenario-runner`                                         |
| `uuid`        | The run id, a UUID, so a retried capture never duplicates |
| `timestamp`   | `ended_at`                                                |

The runner posts the event to `$SCENARIO_RUNS_HOST/i/v0/e/` with the project token.
It then queries the project with the read key for an event with that `run_id`, every 5 seconds for up to 120 seconds, and reports `recorded` only when the query returns it.
A 4xx answer other than 429 stops at once and names the variable to check.

**Variables are all or nothing.**

| Variable                      | Holds                                               |
| ----------------------------- | --------------------------------------------------- |
| `SCENARIO_RUNS_HOST`          | The PostHog host, such as `https://us.posthog.com`  |
| `SCENARIO_RUNS_PROJECT_ID`    | The scorecard project's id                          |
| `SCENARIO_RUNS_PROJECT_TOKEN` | The project token, for capture                      |
| `SCENARIO_RUNS_READ_KEY`      | A personal API key that can only query that project |

The local runner skips publishing when all four variables are absent and exits with the run's status. If only some are set, it exits 2 before starting the run. If all four are set, it publishes and reads the event back. A capture or readback failure exits 3, unless an interruption after capture means the runner keeps the run's status.

Direct cloud runs require all four variables. If any are missing, the controller warns and exits 3 before admission. After an admitted run, it attempts to save the scorecard to the evidence bucket and publish it to Scenario runs. If publishing and readback succeed, it returns the run's status. Otherwise it warns and exits 3.

When a workflow takes responsibility for publishing, it sets `SCENARIO_PUBLISH_IN_WORKFLOW=1` on the cloud controller. The controller saves the scorecard to the evidence bucket and uses the run's verdict as its exit code. If saving fails, the controller exits with a scorecard write failure.

#### Scorecard schema, version 1

Property names and meanings are fixed for `schema_version` 1.
A property is added without a version change; a rename, a removal or a change of meaning bumps it.
`null` means the run did not reach the point that sets the value, or the runner could not read it.

**Provenance**

| Property            | Type            | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema_version`    | number          | `1`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `run_id`            | string          | The run's UUID, also the event's `uuid`                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `card_id`           | string          | The card's `id`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `card_version`      | number          | The card's `version`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `card_hash`         | string          | SHA-256 of the card with its effective seed and the profile hash. The hash excludes `gates`, `pair`, `unpaired` and `seedable`. The ramp steps are part of the card                                                                                                                                                                                                                                                                                                                                             |
| `profile_name`      | string          | The profile's `name`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `profile_hash`      | string          | SHA-256 of the unscaled profile, including the rules and label map digests when alerts are enabled                                                                                                                                                                                                                                                                                                                                                                                                              |
| `topology_hash`     | string or null  | 12-hex SHA-256 prefix of the processes and consumer groups by adapter and role, and databases by adapter and name. `null` when the run stopped before it read the topology, or on a target with no processes to read                                                                                                                                                                                                                                                                                            |
| `config_hash`       | string or null  | SHA-256 of each role's environment, kept to the plugin server's own settings. librdkafka settings outside them, such as `KAFKA_CONSUMER_*`, do not count. Only a plain value, such as a number, a boolean or a name, under a setting not named as a secret, user, host, address, path or URL counts as written. Every other value counts only as set or empty, so none of it reaches the hash and runs on another machine or cluster with the same settings match. `null` on a target whose roles run elsewhere |
| `service_versions`  | array or null   | One string per container of the `posthog` compose project: its service, image reference and image id. `null` when Docker could not be read, or on a target whose services run elsewhere                                                                                                                                                                                                                                                                                                                         |
| `head_sha`          | string or null  | The checkout's `HEAD` commit                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `head_dirty`        | boolean or null | Whether the `nodejs` package has uncommitted changes                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `origin`            | string          | Who started the run: `local-agent`                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `target`            | string          | Where it ran: `local` or `dev`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `adapters`          | string list     | The adapters the run drove: `workflows`                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `owners`            | string list     | The teams whose adapters ran; empty until adapters declare owners                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `fingerprint`       | string or null  | SHA-256 of `target`, `host_cpu`, `host_memory_gb`, the three versions and `seed`. Runs compare only within one fingerprint and card hash. `null` when a version is unknown                                                                                                                                                                                                                                                                                                                                      |
| `host_cpu`          | string          | CPU model and count, as `<model> x <count>`                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `host_memory_gb`    | number          | Total memory, rounded to whole gigabytes                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `runner_version`    | string or null  | Git tree hash of `nodejs/tests/scenarios/` without `generator/`, `valves/`, `store/`, and the YAML files in `cards/` and `profiles/`; test files count                                                                                                                                                                                                                                                                                                                                                          |
| `generator_version` | string or null  | Git tree hash of `generator/`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `valves_version`    | string or null  | Git tree hash of `valves/`, or of the empty tree when it does not exist                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `seed`              | number          | The effective seed for this run                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `seed_source`       | string          | `card` for the default seed or `override` for a seed supplied with `--seed`                                                                                                                                                                                                                                                                                                                                                                                                                                     |

The versions are tree hashes at `HEAD`, so nobody bumps them by hand; `head_dirty` flags local edits they do not cover.
A cloud run also publishes its environment, such as `writer_class`, `reader_acu_min`, `reader_acu_max`, `reader_monitoring_interval_seconds`, `host_class`, `engine_version` and `pooler_replicas`.
`runner_profile_hash` uses the digest of the uploaded runner profile bytes. With `alerts`, it hashes a JSON array containing that digest and the alert file path and digest pairs sorted by path.
Its `fingerprint` hashes that environment with the pooler settings and the local fingerprint.
A failover run also publishes `reader_acu_idle_max`, and its fingerprint hashes it. A scale run leaves it out, so a profile that gains an idle limit keeps its scale fingerprints.
Cloud scorecards from before `reader_monitoring_interval_seconds` omit it, and they fingerprint apart from later runs at any interval, because the fingerprint now hashes the field.

**Verdict**

| Property            | Type            | Meaning                                                                                                                                                                                                                                                                                                   |
| ------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status`            | string          | `passed`, `failed` or `invalid`                                                                                                                                                                                                                                                                           |
| `status_reason`     | string          | Why, in one line                                                                                                                                                                                                                                                                                          |
| `stopped_phase`     | string          | Only on a run that stopped: the phase it reached, `connect`, `reset`, `seed`, `drive`, `converge` or `judge`                                                                                                                                                                                              |
| `stopped_stack`     | string          | Only on a run that stopped: the stack of the error that stopped it                                                                                                                                                                                                                                        |
| `started_at`        | string          | ISO 8601 time the run started                                                                                                                                                                                                                                                                             |
| `ended_at`          | string          | ISO 8601 time the run ended, also the event's timestamp                                                                                                                                                                                                                                                   |
| `duration_s`        | number          | Seconds from start to end                                                                                                                                                                                                                                                                                 |
| `units_target`      | number or null  | Units the profile asked for                                                                                                                                                                                                                                                                               |
| `units_offered`     | number or null  | Units offered through role intake whatever and whenever they answered, one per unit however often it was retried, and events Kafka acknowledged by the drive's scheduled end                                                                                                                              |
| `send_retries`      | number or null  | Retries of sends to cdp-api that it answered with a 5xx, summed over the journal, where each unit records its own as `retries`                                                                                                                                                                            |
| `converged`         | boolean or null | Whether the stack converged within `convergeWithin`                                                                                                                                                                                                                                                       |
| `unfinished_jobs`   | number or null  | Jobs still unfinished when convergence ended, or `null` when its last read failed                                                                                                                                                                                                                         |
| `janitor_resets`    | number or null  | Jobs the janitor reset while the run was sampled; `duplicate_sends` allows one resend for each, `null` when the run stopped first                                                                                                                                                                         |
| `load_targets`      | array or null   | One entry per profile load target: its `rate`, the traffic kinds it derives `from`, and the card's `share` of it, never the target itself. `null` without a `load` block                                                                                                                                  |
| `valve_timeline`    | array           | One entry per valve: valve, target, and requested, applied, observed and released times, or an error                                                                                                                                                                                                      |
| `bars`              | array           | One entry per bar: its name, unit, `limit` (a number in that unit, absent from older scorecards) and whether it passed, with the breaking point (the step's scale and start, units offered per second with events counted once Kafka acknowledged them, the queue and the value) or why it was not judged |
| `evidence_dir`      | string          | The evidence directory on the box that ran the card                                                                                                                                                                                                                                                       |
| `invariants_failed` | string[]        | Names of the judged invariants that failed                                                                                                                                                                                                                                                                |

**Pair**, only on the scorecards of a `--pair` run:

| Property              | Type           | Meaning                                                                                                                                                                                                                                                                                                                                   |
| --------------------- | -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pair_role`           | string         | `control` or `faulted`                                                                                                                                                                                                                                                                                                                    |
| `pair_attribution`    | string         | `fault`, `open`, `unjudged` or `none`, the same on both scorecards                                                                                                                                                                                                                                                                        |
| `pair_reason`         | string         | Why, in one line                                                                                                                                                                                                                                                                                                                          |
| `pair_control_run_id` | string         | The control's run id                                                                                                                                                                                                                                                                                                                      |
| `pair_faulted_run_id` | string or null | The faulted run's id, `null` when it did not run                                                                                                                                                                                                                                                                                          |
| `pair_runs`           | array          | One entry per run that ran: role, run id, status and reason, `admissions`, the target and offered units, the queue over the drive (due jobs at the first sample, the peak, the growth between them, the oldest due job's peak age), seconds to converge, each valve's dose with its observed and released times, and the `no_loss` result |

**Ramp**, only on the scorecard of a card with `drive.stopOnBreak`. A card without it stores none of these properties. Each property is `null` when it has no value:

| Property                   | Type            | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ramp_steps`               | array or null   | One entry per step the drive ran: its `scale`, its real `started_at` and `ended_at`, `stretched`, why it ran past its planned end, or `null`, and `expected`, `lost`, `loss_rate`, `sent`, `duplicates`, `duplicate_rate`, `refused` and `refused_rate`, the share of the step's intake offers the intake refused; `lost` and `duplicates` are `null` on a card that does not judge them, `lost` is `null` while a job stays unfinished or the count went unread, and a rate is `null` when its count is `null` or it has nothing to divide by. Each entry also carries `bars`, one reading per bar the card judges: its `name`, `unit`, `limit`, `value`, the `key` it read (the queue for pickup), the `part` it read and `passed`; a bar the step could not judge has `value`, `key`, `part` and `passed` set to `null` and says why in `unjudged`. `on_time` is `true` when every bar held in the step, `false` when one broke and `null` when one went unjudged; older scorecards have neither |
| `ramp_end`                 | string or null  | `broke`, `ceiling` when every step held, or `harness_limit` when the harness could not drive or read a step                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `ramp_sustained_scale`     | number or null  | The scale of the last step that held, `null` when the first step broke or a failure falls in no step                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `ramp_broke_scale`         | number or null  | The scale of the step that broke                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `ramp_broke_offered_per_s` | number or null  | Units offered per second in the step that broke                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ramp_broke_by`            | string or null  | The bar, gate or invariant that broke, `convergence` for a run that did not converge, or `generator`, `runner`, `run_host` or `target` for a harness limit                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `ramp_broke_kind`          | string or null  | `bar`, `gate`, `invariant` or `harness`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ramp_broke_part`          | string or null  | The part of the system the bar read, such as `db:cyclotron` or `role:<role>`; `null` for a whole-system invariant or gate                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `ramp_broke_at`            | string or null  | ISO 8601 start of the step that broke, or the bar's breaking point                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `ramp_end_reason`          | string or null  | Why the ramp ended, in one line                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ramp_ran_to_end`          | boolean or null | Whether the drive ran every planned step to its planned length                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ramp_stop`                | string or null  | The hard failure that ended the ramp: `intake_refused`, `step_loss`, `backlog_undrained` or `harness_limit`; `null` when there was none                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ramp_stop_scale`          | number or null  | The scale of the step the hard failure ended the ramp at, `null` for `backlog_undrained`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ramp_stop_reason`         | string or null  | The hard failure in one line                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

**Invariants**, one group per judged invariant, with `<name>` the invariant's name.
A run that stops before judging has no groups, so a missing group means not judged, never passed:

| Property                 | Type           | Meaning                                                                                                                                                   |
| ------------------------ | -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `inv_<name>_passed`      | boolean        | Whether the invariant held                                                                                                                                |
| `inv_<name>_observed`    | number         | The count it checked, such as missed deliveries                                                                                                           |
| `inv_<name>_gate`        | number or null | The card's gate for it, `null` when the card sets none                                                                                                    |
| `inv_<name>_violation`   | string or null | The first violation seen, even when the count stays within the gate; `null` when none was seen. Read `_passed` for the verdict, unless `_unjudged` is set |
| `inv_<name>_ids`         | string[]       | Up to 5 unit ids that violated it                                                                                                                         |
| `inv_<name>_unjudged`    | string         | Why the invariant could not judge the run; absent when it judged. An unjudged invariant stays out of `invariants_failed`                                  |
| `inv_<name>_missing_ids` | string[]       | For `no_loss`, up to 5 unit ids with fewer accepted effects than expected                                                                                 |
| `inv_<name>_extra_ids`   | string[]       | For `no_loss`, up to 5 unit ids with more accepted effects than expected                                                                                  |

**Measurements** use the prefix `m_`: `m_<name>` for a single value, `m_<name>_<role>` per role, `m_<name>_<stat>` per statistic, such as `m_delivery_latency_ms_p95`, and `m_<name>_<queue>_<scale>x` per queue and ramp step, such as `m_step_claims_per_second_hogflow_10x`.
Hyphens in names and roles become underscores, so the CPU time of `cdp-api` is `m_role_cpu_seconds_cdp_api`.
The unit is in the measurement's definition and in the evidence.
A per-role value that may be short also carries `m_<name>_<role>_incomplete: true`. For `role_rss_max_bytes`, a scrape of that role was missed. For `role_cpu_seconds`, the role restarted, or a scrape after its last sample was missed.
A complete value has no `_incomplete` property, so compare a flagged value with care.
A value the run could not measure is `null` and carries `_censored: true`. When the measurement knows why, `_unmeasured` holds the reason as a string.

## Provisioning the scorecard project

Done once, by hand, by an organization admin.
The runner works without it and reports `recorded: false`.

1. Create a project for scorecards only, so its events never mix with product data.
2. Set the project's event retention to at least 24 months, then read the setting back to confirm it saved. Scorecards compare runs across months, so the store must outlive them.
3. Create a personal API key scoped to that project only, with only the `query:read` scope. The runner uses it only to read its scorecard back.
4. Put the four `SCENARIO_RUNS_*` variables in the environment of the box that runs cards. Keep the token and the key out of the repository and out of shell history.
5. Run `smoke` and check that it prints `scorecard: recorded`.

## Run store

The run store keeps every run, local or cloud, in one place.
The runners report to it, and the hosted viewer reads from it in a later change.
It is one Node HTTP service over Postgres, in `store/`, and it runs nowhere in production.
The scorecard event stays the durable record: everything in the store can be rebuilt from scorecard events and the evidence bucket.
The store names no product: a run lists the adapters it drove, and each series names its adapter, so a new adapter needs no store change.

**What a run stores**, keyed by `run_id`:

| Column                                                                           | Holds                                                                                                                                                                                                                               |
| -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scorecard`                                                                      | The scorecard properties as posted, schema version 1 or 2 as given, with the run id lowercased                                                                                                                                      |
| `adapters`                                                                       | The scorecard's `adapters`: the ids of the adapters the run drove, empty when it names none                                                                                                                                         |
| `owners`                                                                         | The scorecard's `owners`: the teams whose adapters ran, empty when it names none                                                                                                                                                    |
| `card_id`, `status`, `target`, `head_sha`, `card_hash`, `started_at`, `ended_at` | Copied from the scorecard, so lists filter and sort without reading the JSON                                                                                                                                                        |
| `evidence_dir`                                                                   | The scorecard's `evidence_dir`: a path on the box for a local run, an S3 prefix for a cloud run                                                                                                                                     |
| `host`                                                                           | The box that reported the run, when the report names it; `run-host` when the runner on a cloud run host reports the run itself; the controller's row names none                                                                     |
| `series`                                                                         | Named series for the viewer, each `{ adapter, name, unit, labels, points: [{ at, value }] }`; `labels` maps strings to strings, default `{}`, and keeps apart series that share a name, such as one per process; never raw evidence |
| `topology`                                                                       | The systems the run saw, when the report has them                                                                                                                                                                                   |
| `manifest`                                                                       | The run's merged adapter manifest, when the report has it, so an old run still draws after it changes                                                                                                                               |

**Routes**

| Route                   | Who can call it                                               | Does                                                                                                                                                                                                                               |
| ----------------------- | ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/ingest/runs` | Anyone with the run token, as `Authorization: Bearer <token>` | Stores `{ scorecard, series?, topology?, manifest?, host? }`: `201` for a new run, `200` for a run it already had from the same `evidence_dir`, `409` for one from another. A wrong or missing token gets `401` and stores nothing |
| `GET /api/runs`         | Whoever reaches the host                                      | Lists runs newest first, without `scorecard`, `series`, `topology` and `manifest`. `?card_id=` and `?adapter=` filter, `?limit=` takes 1 to 500, default 100                                                                       |
| `GET /api/runs/<id>`    | Whoever reaches the host                                      | One run with its `scorecard`, `series`, `topology` and `manifest`, by its id in any letter case                                                                                                                                    |

A report for a run the store already has replaces its scorecard and the columns copied from it, `adapters` and `owners` included, and keeps the `series`, `topology`, `manifest` and `host` the new report leaves out or sends as `null`, so re-sending a scorecard never drops a series a backfill added. A report whose `evidence_dir` differs from the stored run's is refused with 409 and changes nothing, so a run reported from another evidence location never replaces a stored run.
The ingest route takes scorecards of schema version 1 or 2, and keeps the scorecard opaque past the columns above.
It accepts a gzipped body with `Content-Encoding: gzip`, and answers `413` to a body over 32 MiB, zipped or unzipped.

Ingest has its own path because the hosted app opens paths past its sign-in by path, for every method.
Only `/api/ingest/runs` is opened; the read routes stay behind the sign-in.
The store routes on the path as sent, so a path that starts with the ingest path and climbs out of it with `..` gets `404`.

**Run it locally**

```bash
DATABASE_URL=postgres://... SCENARIO_STORE_TOKEN=<a long random token> PORT=8080 HOST=127.0.0.1 \
  pnpm --dir nodejs exec tsx tests/scenarios/store/main.ts
```

It listens on `127.0.0.1` unless `HOST` names another address, such as `0.0.0.0` in a container.
It applies its schema before it opens the port, and refuses to start without `SCENARIO_STORE_TOKEN`.
The schema is a list of idempotent statements in `store/schema.ts` that runs on every start under an advisory lock.
Once a store runs somewhere, a change is a new statement at the end of the list, such as `ALTER TABLE runs ADD COLUMN IF NOT EXISTS`, never an edit to the `CREATE TABLE`, which an existing table skips.
Changes only add, because the old revision keeps serving while a new one starts.
On `SIGTERM` it stops taking connections and finishes the requests in flight before it exits.
It holds at most 5 database connections and stops any statement after 25 seconds.

**Report runs to it**

The local runner and the cloud controller post each run to the store after they publish its scorecard event, when `SCENARIO_STORE_URL` is set and `~/.config/posthog/scenario-runs/store-token` holds the run token. A workflow that publishes separately takes responsibility for both destinations.
They post the event's properties as the scorecard, and a local run adds the host name of its box.
The event and the store post are two independent writes from one payload, so the event stays the durable record when the store is down.
A failed report prints `store: <problem>`, or a warning from the cloud controller, and never changes the status or the exit code.
Without `SCENARIO_STORE_URL` the runner posts nothing and prints `store: not reported, SCENARIO_STORE_URL is not set`.

`publish` posts saved runs from the state directory, such as runs the store missed:

```bash
pnpm --dir nodejs exec tsx tests/scenarios/main.ts publish <run id or run directory>...
pnpm --dir nodejs exec tsx tests/scenarios/main.ts publish --all
```

It posts the scorecard event each run saved in its `scorecard.json`, and names `workflows` as the adapter of a run saved before runs named their adapters.
`--all` skips run directories without a scorecard.
It exits 3 when a run is not stored, and 2 when `SCENARIO_STORE_URL` is not set.

## Decisions

These seams are hard to reverse, surprising without context, or a real trade-off.

### One process per invocation

- **Decision.** `main.ts run <card>...` loads every card, then brings the stack up, runs each card, and brings it down in a `finally`, all in one process. There is no separate `up` or `down` command and no ready file.
- **Why.** The Environment supervises the role processes in memory: it restarts killed roles and records exits. A separate `run` process could not reach it without a control channel.
- **Cost.** Every invocation pays the stack's start-up; run several cards in one invocation to share it.

### Leftovers by marker, not by process id

- **Decision.** Every role starts with the marker in its environment, naming the runner's state directory, and runs as a detached process group. `up` scans `/proc/*/environ` and stops the groups that carry its own marker.
- **Why.** The marker sits on the live process, so a reused process id never causes a wrong kill, and the same scan finds strangers.
- **Cost.** `up` reads every process's environment, which works only where `/proc` does.

### The provider edge grows from `fake-ses.ts`

- **Decision.** The SES v2 handler moved into the provider edge, and `startFakeSes` became a thin adapter over `startProviderEdge` with its old interface. Its single fault became one entry in the edge's fault list, dosed at share 1.
- **Why.** One implementation and one fault model serve both the email service's Jest suites and the runner, and those suites prove the move broke nothing. A container fake would drop configuration-set, tag and header validation and emit no feedback.
- **Cost.** Two callers share one server's behavior; moving the Jest callers onto the edge directly is a later change.

### The edge runs in a child process of the runner

- **Decision.** `Environment.up` calls `startEdgeProcess` on port 4566. It forks a child that runs `startProviderEdge`, and the runner holds and clears faults over IPC, passing each `FaultRule` as plain data. The truth stays on the edge's HTTP pages. Jest suites still start the edge in process on a free port.
- **Why.** In the runner, the edge answered on the runner's event loop. A drive that kept that loop busy delayed the edge's health check and its webhooks, so the run read the edge as unheard and ended as a harness limit.
- **Cost.** The runner supervises a second process. An edge process that dies reads as a lost dependency, because its health check is refused.
  An edge process that stays alive but stops answering IPC is bounded by deadlines: one for its start and one for each call.
  When a deadline passes, the runner reads the channel once more, so a runner that was blocked past the deadline still takes a reply already waiting there.
  Without a reply, the runner kills the edge's process group and rejects that call, every call still waiting, and every later call with the deadline's error.
  Replies read after that settle nothing.

### SNS certificates from the edge, at the real host name

- **Decision.** The edge serves the SNS signing certificate at `sns.<region>.amazonaws.com` through its CONNECT proxy, and roles trust the edge's certificate authority through `NODE_EXTRA_CA_CERTS`.
- **Why.** cdp-api only accepts a certificate URL on that host, and the fetch already goes through `HTTPS_PROXY`. Overriding the host would be a production change, and unsigned feedback would skip the path production runs.
- **Cost.** Every external request from the roles goes through the proxy, which production does only for some teams.

### Public synthetic profile, private measured profile

- **Decision.** The repository ships an invented `synthetic` profile with the repository's default settings. A measured profile, with production's settings, is kept outside the repository and passed by path.
- **Why.** This repository is public, and a measured profile describes production.
- **Cost.** Capacity numbers mean something only with a measured profile. A measured profile can carry any name, so `profile_hash`, not the name, tells it from the shipped one.

### Queries past Cyclotron's seam, on purpose

- **Decision.** The Cyclotron probe reads `cyclotron_jobs` directly.
- **Why.** Adding the read to Cyclotron would be a production change.
- **Cost.** A schema change to `cyclotron_jobs` can break the probe; it is one module with one query.

### Restart the roles on every reset

- **Decision.** `reset` stops the roles before it clears jobs and moves offsets, then starts them again, for every card.
- **Why.** The events consumer queues jobs in a background task, and Kafka refuses to move offsets for a group with live members, so a reset with the roles running is not a clean boundary.
- **Cost.** Every card pays the roles' boot time before its drive. Measurements start after the roles report healthy, so boot time never enters them.

### Versions from git

- **Decision.** The runner, generator and valves versions are git tree hashes of their directories. The runner version leaves out only the card and profile YAML files, which the card hash and the profile hash cover.
- **Why.** Nobody has to bump a version by hand, and any change to the code that shapes a run changes the fingerprint.
- **Cost.** Uncommitted edits do not change a version; `head_dirty` flags those runs. A test-only edit changes a version too, so runs on either side of it do not compare.

### Evidence stays on the box

- **Decision.** Local runs keep their evidence in the cache directory and store only the scorecard event.
- **Why.** An agent debugging a local run reads the files on its own box; the event holds what compares across runs.
- **Cost.** Evidence of a box that is gone is gone. Evidence storage arrives with PR and cloud runs.

## Follow-ups

| Follow-up                                                                                                                                                                                                                                                                                        | Strength        | Why it waits                                                          |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------- | --------------------------------------------------------------------- |
| **The scheduling clock**: one clock passed through the hogflow action handlers and Cyclotron's config, with delay and time-window steps as functions of `now`, Django schedules and the rate-limit script taking `now` as an argument, and an advance barrier. Unlocks `clock: scheduled` cards. | Strong          | It is the first production change; the first slice runs on real time. |
| **Cyclotron owns "due"**: every due and wake predicate behind Cyclotron's seam, with one `now` parameter. Its read replaces the Cyclotron probe.                                                                                                                                                 | Strong          | The first change of the clock work.                                   |
| **A role registry**: one module owning mode, capabilities and boot, replacing the parallel lists in `config.ts`, `types.ts`, `capabilities.ts` and `server.ts`.                                                                                                                                  | Strong          | The runner only needs the modes that exist.                           |
| **The rest of the valve vocabulary**: `role.cpu`, `pg.latency` (Toxiproxy in front of Postgres), `ses.drop_connection`, `dest.latency`, and `deploy.roll` with a base code tree.                                                                                                                 | Needed          | No first-slice invariant needs them.                                  |
| **Hog function destinations** on the Kafka job queue, with the `cdp-cyclotron-worker` role, judged from the truth alone, because the probe cannot see that queue.                                                                                                                                | Needed          | First-slice traffic is Workflows only.                                |
| **Load cards**: a parked-job backlog seeded under separate backlog teams, and measurement bands from baseline runs.                                                                                                                                                                              | Needed          | No first-slice invariant reads them.                                  |
| **The cloud Environment** and the slice it runs against, with the `cloud-manual` origin and a standalone edge process.                                                                                                                                                                           | Needed          | Built after local cards prove the contract.                           |
| **Batch workflows and schedules**, with a person seed for audience resolution, and the scheduler and subscription-matcher roles.                                                                                                                                                                 | Needed          | Pulls ClickHouse persons into the seed.                               |
| **PR runs**: paired base and head runs on one box, the `pr` and `master` origins, and evidence storage.                                                                                                                                                                                          | Needed          | Where they execute is not decided.                                    |
| **Twilio, FCM and APNs fakes** in the provider edge.                                                                                                                                                                                                                                             | Worth exploring | The first cards exercise SES and webhooks.                            |
| **A `hogli` command** wrapping the scenario CLI.                                                                                                                                                                                                                                                 | Worth exploring | The `tsx` command is enough for agents now.                           |
