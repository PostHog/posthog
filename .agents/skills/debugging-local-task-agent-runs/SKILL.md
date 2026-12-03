---
name: debugging-local-task-agent-runs
description: 'Set up and debug local PostHog task runs: the Temporal `process-task` workflow that runs the agent (and, for the wizard cloud-run path, the setup wizard first) inside a Modal sandbox (`SANDBOX_PROVIDER=MODAL_DOCKER`). Use when setting up local task sandboxes, when a local run looks stuck, failed, or silent, or when you need the wizard or agent logs, live from the sandbox or from object storage after teardown. Trigger terms: task-sandbox, run_wizard, agent-server, process-task, SANDBOX_PROVIDER, MODAL_DOCKER, AI_GATEWAY, cloud_run, posthog-wizard.log, tasks:setup, tasks:funnel, tasks:doctor, tasks:run, tasks:logs.'
---

# Debugging local task/agent runs

A "cloud run" of the Tasks product executes as the Temporal **`process-task`** workflow on the `development-task-queue`. Locally each run gets a **Modal sandbox** (`SANDBOX_PROVIDER=MODAL_DOCKER`), in which:

1. **`run_wizard`** activity — wizard cloud runs only: runs the published `@posthog/wizard` to integrate PostHog (writes `/tmp/posthog-wizard.log`).
2. **`agent-server`** — the coding agent that does the task, commits, opens the PR, and keeps it green (writes `/tmp/agent-server.log`).

The hard part of debugging is that **the Temporal UI doesn't show this output** — workflow result/failure payloads are `binary/encrypted`, and the activity captures the wizard/agent output to the run's logs, not to the timeline. This skill is how you actually read it.

The full setup guide is [docs/internal/sandboxes-setup-guide.md](../../../docs/internal/sandboxes-setup-guide.md). This flow is for PostHog staff only.

## Step 0 — check the setup, then run a smoke test

Run these in order:

```bash
hogli tasks:doctor --json         # read-only; every failed check names its fix
hogli tasks:setup --dry-run       # the plan; writes nothing
hogli tasks:setup --yes           # apply it (add --force only where the plan says `needs --force`)
hogli tasks:funnel up             # expose the API and MCP to Modal; publishes even while the stack is down
hogli tasks:run --smoke           # passes only on `PONG <project name>` (sandbox, AI gateway, MCP)
hogli tasks:logs <run-id>         # on failure: the whole conversation, tool calls and errors
```

When the stack runs on a devbox, run them from the laptop with `--devbox <name>` on `tasks:doctor`, `tasks:run` and `tasks:logs`, and use `hogli tasks:funnel up --devbox <name>` in place of `tasks:setup`: it runs `tasks:setup` on the box with the laptop's gateway token.
After `tasks:setup` writes anything, the user re-activates flox and restarts `hogli start`: env is read at process start, not hot-reloaded. On a devbox, the tokens are lent, not written: start the stack with `hogli stop && devbox-secrets run -- hogli up -d`.

Stop and ask the user only for the steps that need a human:

- **The Modal token.** `tasks:setup` writes `op://` references to the shared "Modal Development Token" (General vault) into `.env.local`, which `hogli start` resolves with `op run`. It never runs `op` itself, and writes nothing for Modal when `~/.modal.toml` holds a token. Without either, the user copies the two values by hand. Never create a personal Modal token (`modal token new`).
- **The gateway token.** Approving the dev token happens in the user's browser.
- **The Funnel.** `hogli tasks:funnel up` runs on the user's laptop, which needs Tailscale connected.

For wizard cloud runs, **the wizard OAuth app must exist** — `bin/ensure-local-setup` provisions it and sets `WIZARD_CLOUD_RUN_OAUTH_CLIENT_ID`; without it the `cloud_run` endpoint returns 404 "not available". Clone and PR need the [GitHub App](../../../docs/internal/sandboxes-setup-guide.md#github-app).

## Step 1 — find the task and run UUIDs

`hogli tasks:run` prints both. For a run started elsewhere, the workflow id encodes both: `task-processing-<task_id>-<run_id>`.

From the Temporal CLI (lists running/recent `process-task` workflows):

```bash
docker exec posthog-temporal-admin-tools-1 \
  temporal workflow list --address temporal:7233 --namespace default --limit 10 \
  | grep process-task
# task-processing-<TASK_ID>-<RUN_ID>  process-task  Running
```

From the **Temporal UI** — http://localhost:8081, open the `process-task` workflow; the id in the URL is `task-processing-<TASK_ID>-<RUN_ID>`.

## Step 2 — tail live logs inside the sandbox (while it's running)

`hogli tasks:logs <run-id> --follow` covers most live progress. For the raw files, the wizard and agent write line-by-line to files in the sandbox **as they run** (the `run_wizard` activity buffers stdout and only flushes to the durable log when it finishes).

Local sandboxes live in the `posthog-sandbox-modal-docker-*` Modal apps and carry `task_id` and `task_run_id` tags:

```bash
RUN_ID=<run-uuid-from-step-1>
flox activate -- bash -c "hogli run python - <<'PY'
import modal
for name in ('posthog-sandbox-modal-docker-default', 'posthog-sandbox-modal-docker-self-driving'):
    try:
        app = modal.App.lookup(name)
    except modal.exception.NotFoundError:
        continue
    for sb in modal.Sandbox.list(app_id=app.app_id, tags={'task_run_id': '$RUN_ID'}):
        print(name, sb.object_id)
        print(sb.exec('tail', '-n', '200', '/tmp/agent-server.log').stdout.read())
PY"
```

`hogli run` loads `.env.local` and resolves its `op://` Modal token references. On a devbox, run it as `devbox-secrets run -- hogli run python -` instead.

Self-driving origins (scouts, ReviewHog, Signals) land in the `-self-driving` app. Swap in `/tmp/posthog-wizard.log` for the wizard stage. Both files are JSON-heavy; pipe through `grep -iE '"text"|tool_use|error|commit|PR|CI'` for the readable activity.

These files vanish when the sandbox is torn down (on run completion/failure), so grab them while the sandbox is up.

## Step 3 — read the durable per-run log (after teardown)

Everything the wizard and agent emit is persisted to the run's log in object storage at `tasks/logs/team_<id>/task_<id>/run_<run_id>.jsonl`, which survives teardown. `hogli tasks:logs <run-id>` prints the whole of it as a conversation, with tool calls condensed and errors highlighted; `--follow` keeps printing until a live run ends.

Notes on what you'll (not) see here:

- **Wizard stdout/verbose** lands as `_posthog/console` debug events, but only **after `run_wizard` finishes** (buffered `sandbox.execute`). Mid-run, use Step 2.
- **Agent prose is filtered out.** `append_log` drops `agent_message_chunk` events to keep the log lean, so the durable log shows _what the agent did_ (tool calls, commits, progress) but not its narration. For the agent's reasoning, read `/tmp/agent-server.log` in the sandbox (Step 2) before teardown.

## Common failure signatures

Run `hogli tasks:doctor` first: the guide's [troubleshooting table](../../../docs/internal/sandboxes-setup-guide.md#troubleshooting-local-modal-runs) maps each setup failure to its check and fix. Failures it doesn't cover:

- **`Could not determine cloud region from access token`** — the wizard hit cloud auth instead of your local instance. Local needs the wizard pointed at the local base URL; see `run_wizard._build_wizard_command` (`--base-url`, DEBUG-gated).
- **`gateway_token_unavailable`**: no token reached the sandbox, usually because `SANDBOX_AI_GATEWAY_PRODUCTS` doesn't list the run's `ai_product`. `tasks:setup` writes `*` (every product, DEBUG-only) but keeps an explicit list you set, so add the product to that list or run `hogli tasks:setup --products '*'`, then re-activate flox and restart `hogli start`.
- **`... sandbox is for local development only`** at import: `DEBUG` is off, usually because the process runs outside `flox activate`.
- **Workflow "running" but nothing happening** — it's in the wait loop (CI follow-up / inactivity). The workflow's Temporal **Current Details** field names what it's waiting on.

## Docker provider (backup)

With `SANDBOX_PROVIDER=docker` (see the [guide](../../../docs/internal/sandboxes-setup-guide.md#docker-provider-backup)), the sandbox is a local container named `task-sandbox-<TASK_ID>-<suffix>`. Tail logs with `docker exec "$(docker ps -q --filter "name=task-sandbox-$TASK_ID")" tail -f /tmp/agent-server.log`.
