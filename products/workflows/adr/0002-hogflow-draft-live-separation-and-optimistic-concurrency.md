# Stage active workflow edits as full draft snapshots with optimistic concurrency and confirm tokens

Status: Accepted | Date: 2026-12-01

## Context

Workflows are edited simultaneously by the web visual builder (with live autosave), MCP agents, REST API clients, and self-driving workflow proposals. Saving incomplete edits directly onto an active workflow would break in-flight runs or deploy unfinished messages, while partial patches from agents previously risked wiping omitted steps. Concurrent edits across tabs and channels also risk silent last-writer-wins clobbering.

## Decision

1. **Full-snapshot `draft` column and caller routing (`hog_flow.py`, `hog_flow_writes.py`)**: Pending content edits are stored in `HogFlow.draft` alongside `draft_encrypted_inputs` as a complete content snapshot (live base, staged draft on top, incoming validated fields last) so publishing is a plain copy with no three-way merge. Routing into `draft` depends on the caller:
   - MCP callers automatically stage content edits to `draft` on active workflows and workflows disabled from active (`disabled_from_active`).
   - The web builder opts into draft staging per request on active workflows by passing `stage_draft` in the raw request body.
   - Raw REST API callers that omit `stage_draft` keep deploy-on-save (content edits write directly to the live row so existing API automation stays unaffected).
   - Draft writes never trigger worker config reloads; metadata-only writes (name, description, tags) and lifecycle status transitions apply directly to the live row.
2. **Entry-point-driven validation strictness**: Non-draft saves and programmatic callers (MCP, raw API) always validate strictly (`_should_validate_strictly` in `hog_flow.py`). Web-builder drafts and internal re-saves (such as refresh commands) remain lenient so incomplete graphs can autosave mid-edit. Publishing, restoring a revision, or approving a proposal always revalidates strictly through `HogFlowSerializer` and recompiles bytecode before promoting to live.
3. **Surgical graph and email endpoints**: MCP clients cannot replace whole graphs via plain `PATCH`; they use atomic, ID-addressed `/graph` (`graph_operations.py`) and `/actions/:id/email` endpoints. Structural graph validation (`graph_validation.py`: dangling edges, branch-index bounds, `wait_until_condition` index-0 resolution edge, `abort_action`) is a hard error on surgical endpoints and advisory-only on full saves so legacy corrupted graphs remain editable. Unlayer HTML rendering for `/actions/:id/email` runs outside the `SELECT ... FOR UPDATE` row lock and rejects with 409 if the stored design moved before the lock was acquired.
4. **Optimistic concurrency and realtime sync**: Clients pass `base_updated_at` (fencing against `draft_updated_at` once a draft exists, and `base_live_updated_at` when writing live metadata alongside a staged draft). Strictly-newer stored timestamps reject with 409. Discarding a draft deliberately bumps `updated_at` so concurrent editors do not ignore the broadcast and resurrect the discarded draft. The frontend (`resourceSaveQueue.ts`, `workflowLogic.ts`) serializes saves one at a time, holds incoming `resource_edited` SSE events during in-flight saves so echoes never trigger false conflicts, and re-applies keystrokes typed mid-flight.
5. **Structurally unskippable confirm tokens**: Publishing a staged draft (`/publish`) and launching or scheduling a batch send (`/batch_jobs`, `/schedules` for MCP/agent callers) require a short-lived signed confirm token minted only by the corresponding impact-preview or blast-radius endpoint, signing the exact draft or audience filters (plus `group_type_index` and `dedupe_key`) being confirmed.
6. **Row-locked writes and live-edit skip-forward**: `hog_flow_writes.py` re-reads `HogFlow` with `SELECT ... FOR UPDATE`, re-derives `trigger`, `billable_action_types`, and `exit_condition` from the locked actions, snapshots the outgoing live version into `HogFlowRevision` inside the same transaction, and refreshes `action_redirects` (`action_redirects.py`) by following `continue` edges only so in-flight runs parked on a deleted step skip forward to its surviving successor instead of failing.

## Consequences

- Row-scoped triggers (warehouse tables, materialized views, Slack, GitHub) force `exit_only_at_end` and forbid person-dependent steps in the serializer so UI, API, and MCP cannot drift.
- Rollback and proposal approval stage into `draft` and pass through the normal publish preview and confirm flow rather than mutating live state directly.
- Every client that edits staged drafts must use the draft stamp as its concurrency fence and send `includes_staged_draft` when clearing a draft on a non-active workflow.
