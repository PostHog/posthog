---
name: verifying-workflows
description: >
  Launch the local Workflows stack and drive it the way a user does, to prove a change to Workflows works:
  workflows, broadcasts, transactional email, templates, channels, recipients and the email send path.
  Starts with the PostHog test sender, whose proof is an email that arrives in maildev and a broken delivery that the check catches.
  Use when you verify, prove or QA a Workflows change on a running stack, or when a proof needs evidence that an email arrived.
---

# Verifying Workflows

This skill drives the real Workflows product on a local stack and keeps the evidence.
`scripts/control` is its control CLI; `scripts/control --help` and `scripts/control <command> --help` are the reference for every flag.
[`features/README.md`](features/README.md) is the feature map: match the change to one or more feature files, then drive every entry point the matching file lists.
Run every command from the repository root.

## Launch

Prerequisites: a Linux devbox or worktree box with Docker and Flox, and the checkout's dependencies installed, as for `hogli start`.
Run it only on a machine you alone use and that takes no inbound connections from others, such as a devbox or worktree box. Another user on the machine could read the run's mail on maildev, or answer on its ports and receive its API key.
Nothing else may hold ports 8000, 6738, 6760, 4566, 1080 or 1025: stop another stack with `hogli down` first, and stop a maildev left over from `debug_tools`.

```bash
.agents/skills/verifying-workflows/scripts/control launch
```

`launch` does four things. It refuses to start when the ports are taken, when `.env.development` or `.env.services` differs from the commit, or while the previous run still has an unrevoked API key, a seed that did not finish included: run `control cleanup` for it first. Since the run's workers take every job in the queues they reach, the stack starts from an allowlist. From your environment it takes only process and toolchain settings, such as `PATH`, `HOME`, the locale and the Flox, Nix, Rust, Go and uv settings (`PROCESS_SETTINGS` and `PROCESS_PREFIXES` in `scripts/control_workflows.py`). Every other setting comes from the committed `.env.services`, `.env.development`, `.env.example` and Flox manifest, so the database, ClickHouse, Kafka, Redis, Valkey, Celery broker and object storage are the local dev services. `bin/start` skips `.env.local` for the run, and the stack and `cleanup` use Docker's local default context, whatever context or `DOCKER_HOST` your shell sets. The run state keeps those values for every Django shell that `seed` and `cleanup` run. `posthog/test/repo_invariants/test_verify_workflows_launch_env.py` fails when a service location the code reads would pass the allowlist.

1. Writes this run's phrocs config with `hogli dev:apply workflows` into `~/.local/state/verify-workflows/runs/<run id>/phrocs.yaml`. The `workflows` intent brings Django, the CDP API, the `cdp_workflows` Node worker and Cyclotron. It drops the `ngrok` unit, so no tunnel reaches the run's stack.
2. Adds three units: `maildev`, a container of the compose maildev image bound to 127.0.0.1 only, since the compose one listens on every interface; `ses-standin` (`scripts/ses_standin.py` on port 4566) and `email-sandbox-worker` (Node in `cdp-cyclotron-worker-email-sandbox` mode on port 6760, since push-api holds 6750). No hogli intent starts the email-sandbox worker, and dev has no SES, so without the last two the test sender skips or fails.
3. Starts the stack with `bin/start -d --custom <config>` and the settings in `SANDBOX_ENV` (`scripts/control_workflows.py`), so Django, Celery, the CDP API and both Node workers agree:
   - the test sender's switches, with `workflows-sandbox-sender` added to `PERSISTED_FEATURE_FLAGS` so the flag is on without seeding it
   - `SES_ENDPOINT` for Node and `AWS_ENDPOINT_URL_SESV2` for Django, both at the stand-in
   - `CDP_API_URL` at the local CDP API and the dev `INTERNAL_API_SECRET`, so Django never forwards a send, or a credential from your shell, to another CDP API
   - `UV_THREADPOOL_SIZE=64`, because the dev Node process's Kafka consumers otherwise starve its Postgres logins
   - a new random key per launch for the JWT the CDP API signs and the email-sandbox worker checks, a new token for the stand-in's mode switch, kept in the run state, and a new SES access key, the only one whose signature the stand-in accepts
4. Waits until Django, the CDP API, the email-sandbox worker, the SES stand-in and maildev answer, and until Celery's tenant sync has called the stand-in once. Then it prints `stack ready` and exits 0. When the wait runs out, it prints the last lines of each unit's log in `.posthog/.generated/logs/`.

A cold box spends most of the wait on migrations: Django answers 503 until `migrate-postgres` finishes.
A wait that does not end after the migrations usually means a unit died at start: read its log in `.posthog/.generated/logs/` instead of waiting out `--timeout`.
Node failing with `ERR_DLOPEN_FAILED` on `liblz4.so.1` or `libsasl2.so.3` means `node-rdkafka` cannot find the Flox copies of those libraries. Link only those two into a directory on `LD_LIBRARY_PATH`: the whole Flox `lib` directory brings an OpenSSL that Node rejects.

Every call that carries the run's API key goes to Django directly, at the address where a process of this run's phrocs tree listens on port 8000 (Django binds the Docker bridge gateway on Linux). The CLI refuses to send the key when no such process listens.
The health probes go through the dev proxy at `localhost:8010`. The proxy matches the `localhost` host name, so `127.0.0.1:8010` can get an empty 200 from the proxy itself; launch and doctor count Django as up only when `/_health` answers `ok`.
Port 6738 is the dev Node process, whose `/_health` answers 503 when any of its services fails; launch and doctor read the `cdp-api` entry of that answer instead.
The run id is the UTC launch time. `~/.local/state/verify-workflows/current` points at the run in progress.

## Doctor

```bash
.agents/skills/verifying-workflows/scripts/control doctor
```

One read-only check: is this stack worth driving? Run it before the first drive and again after any failed step.
It checks the five health URLs, that Celery read the SES tenant in the last five minutes (`tenant-sync`), that phrocs runs this run's config (`stack-owner`), that this is the checkout that launched it (`checkout`), that the checkout is unchanged since launch (`freshness`), and, once seeded, that the test sender is on with its local from address and an integration (`test-sender`). It sends the key for that check only to this run's own Django, and only after that Django's `/_health` answers `ok`.
It exits 1 when any check fails, and saves its table as `doctor-<time>.json`.
Every command exits 3 on an error it names, such as no run in progress.
A failed `freshness` means the code changed under the stack: Django and Node reload source edits, but restart (`cleanup`, then `launch`) after a dependency, migration or env change, and before a run you report.

## Drive

Read [`features/README.md`](features/README.md) for the conventions, then the feature file that matches the change.
Only [`features/test-sender.md`](features/test-sender.md) has a proven drive today. It is the recipe every later journey copies:

```bash
C=.agents/skills/verifying-workflows/scripts/control
$C seed                # new workspace without demo data, throwaway verified recipient, test sender, workflow with a test sender step
$C send; $C check      # DELIVERED, exit 0
$C delivery break      # SES still accepts, nothing reaches maildev
$C send; $C check      # SUBMITTED_NOT_DELIVERED, exit 1
$C delivery restore
```

`seed`, `send`, `api` and `cleanup` send the run's API key only to this run's own Django, and `seed` runs once per run.
`seed` adds a second verified member with a random `example.com` address and no password, and every send goes to it. Nothing in maildev or the evidence names the seeded owner.
`seed` replaces the `setup_test` fixture's published password with a random one and logs in with it. Through that login it creates a random API key that expires after a day, revokes the fixture's key, which its owner's address gives away, and checks that the fixture key gets a 401. The run state keeps the new password and key.
Before its first call, `seed` records a random organization name in the run state, so `cleanup` finds and revokes the key of a seed whose answer never arrived.
`send` posts to `hog_flows/<id>/invocations` with `mock_async_functions: false`, the call behind the editor's Test tab.
It sends the workflow as the editor's Test tab does, with any staged draft applied and the variable defaults as variables, and changes only the subject, so each send has a unique subject. `send --subject` takes one line of plain text without braces, and refuses a subject this run already used.
`send` exits 0 whenever the API answers 200, even when the step did not send: it prints the step's status, its reason and the SES message id.
`check` checks the last send, or `--send <n>`, by its SES message id. When the API reply carried no id, it looks for the send's subject among the acceptances SES logged within the send's own timeout window, and exits 3 `UNCORRELATED` on a match: an acceptance with that subject exists, such as from a send whose API call timed out, but nothing ties it to this send, since a browser send with the same subject matches too. A send the API rejected with a 4xx is `NOT_SUBMITTED`, with no match by subject. Only mail for an acceptance the stand-in relayed counts as delivered. It waits up to 30 seconds (`--wait`) for the mail and exits 0 `DELIVERED`, 1 `SUBMITTED_NOT_DELIVERED`, 2 `NOT_SUBMITTED` or 3 `UNCORRELATED`.
Exit 1 is the expected result with delivery broken: in a `set -e` script, write `$C check || test $? -eq 1`.
On `NOT_SUBMITTED`, match the printed reason in the test sender's Gotchas.
For a send made outside `control`, such as from the browser, `check --subject <subject>` finds its one SES acceptance by subject instead; it takes no `--send`.
Every command except `doctor` takes a lock, so a second `launch`, `send` or `check` waits for the first to finish.

## Evidence

Every artifact goes to `~/.local/state/verify-workflows/runs/<run id>/evidence/`, and cleanup keeps it.
The state directory and each run directory are private to your user (mode 0700), since they hold the API key and the captured mail.

| File                                        | Shows                                                                                                                                                                                                                                             |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `doctor-<time>.json`                        | The stack's health at that moment                                                                                                                                                                                                                 |
| `seed-provision.json`, `seed-workflow.json` | The test sender and the workflow the run drove                                                                                                                                                                                                    |
| `send-<n>.json`                             | Send number n: the API request's status and the test result, logs included                                                                                                                                                                        |
| `ses-standin.jsonl`                         | Every SES `SendEmail` the stand-in accepted: message id, mode, whether it relayed, recipients, subject                                                                                                                                            |
| `check-<n>.json`, `check-ses-<id>.json`     | The verdict for send n, or for a `--subject` check by SES message id, joining submission and mail                                                                                                                                                 |
| `mail-<n>.eml`, `mail-ses-<id>.eml`         | The delivered message's full source, with its `X-SES-Message-ID` header                                                                                                                                                                           |
| `delivery-<action>-<time>.json`             | When delivery was broken or restored                                                                                                                                                                                                              |
| `api-<time>.json`, `<name>.json`            | A `control api` call: method, path, status, the field names of the request and the answer, and the answer's `id`. The command prints the full answer, and the evidence keeps no field value, so a credential sent through the API stays out of it |

Proof standards:

- Drive the user path: the API calls the UI makes, never an internal setter. Seeding is the exception, and the feature file names each seeded precondition.
- A send proof shows both sides: the submission that succeeded and the message that arrived, matched by the SES message id. A 200 from the API alone proves nothing about delivery.
- A delivery check must be able to fail: run it once with delivery broken and keep the `SUBMITTED_NOT_DELIVERED` result beside the `DELIVERED` one.
- The SES stand-in sits at the production boundary, where SES is. Everything in front of it, from the API to the email-sandbox worker, is the real code.
- Record the feature file and entry point with each artifact you cite.
- Keep credentials out of everything you copy from the evidence directory into a report: API keys, bearer links such as a preferences link, headers, cookies and raw mail. Cite the status and the outcome instead, and send only to throwaway recipients.

## Cleanup

```bash
.agents/skills/verifying-workflows/scripts/control cleanup
```

It archives the run's workflow (a workflow already deleted counts as archived), deletes the seeded user's API keys from the database the stack used, deactivates the user and drops its password, checks that the key now gets a 401, stops the phrocs process that runs this run's config, never another stack's, and the run's maildev, and lists the evidence it kept.
It revokes the key even when the archive fails. A later `cleanup` then archives the workflow in the database, since the key no longer works.
It exits 1 when a step failed, when `docker rm` cannot remove the run's maildev, or when the stack is not this run's, and a second `cleanup` can finish; on success it drops the key from the run state.
When a step fails it leaves the stack running, since the retry may need Django.

The run directory is shared across worktrees, so every command after `launch`, except `doctor`, refuses a checkout other than the one that launched the run.
It revokes only the seeded user's personal API keys: delete any other credential the run created first, such as a project secret API key, also after a failed run.
Docker services stay up, as after `hogli down`; they are shared across worktrees, and they listen on all interfaces. Stop them with `hogli docker:services:down` when no other stack on the machine uses them.
Run it after every failed attempt too, so the next `launch` finds the ports free.

## Helpers

- `scripts/control`: runs `control_workflows.py` inside Flox, so `hogli` and the repository's Python are on the path.
- `scripts/control_workflows.py`: the CLI behind `control`; `SANDBOX_ENV`, the ports and the payloads live here.
- `scripts/ses_standin.py`: answers SES `SendEmail` and relays to maildev over SMTP, or in `drop` mode accepts and relays nothing. It also answers `GetTenant` with an enabled tenant, and counts only a read of the run's tenant as the sync. `GET /_standin/health` and `POST /_standin/mode` drive it; the second needs the run's token, and `control delivery` wraps it. It answers only calls whose SigV4 signature checks out with the run's SES key and is at most 15 minutes old. It holds at most 16 connections, closing any past that before it reads a byte, and keeps at most 1000 sends, counting sends in flight.
