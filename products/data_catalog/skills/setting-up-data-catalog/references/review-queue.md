# Review the proposal queue

1. **Pull the review queue** in one pass.
   For metrics, call `posthog:metric-list` with `status=proposed` and follow pagination.
   The metric `name` is what the metric promotion tools need.
   For joins and certifications, the `id` on each row is what the promotion tools need:

   ```sql
   SELECT id, source_table, source_column, target_table, target_column, field_name, configuration, evidence, reasoning
   FROM system.information_schema.relationship_proposals;
   SELECT id, target_name, target_id, target_kind, status, proposed_status, notes
   FROM system.information_schema.certifications WHERE status = 'proposed';
   ```

   Surface the full payload before asking for confirmation: for a join, the `field_name` and
   `configuration` are copied verbatim into the real join on accept, and `evidence` holds the sampling
   match rates and sample values to summarize; for a certification, `target_id` disambiguates which
   physical table the mark applies to when two live tables share a name, and `proposed_status` tells you
   whether the row asks to certify the source or to deprecate it.

   If the `warehouse-suggestions-*` tools are available, also call `warehouse-suggestions-list` with
   `status=proposed`. A `certify` suggestion names a view or table that read usage says to certify. A
   `deprecate` suggestion names a materialized view that nobody reads. Neither is in `certifications` until
   someone accepts it. Follow the `reviewing-warehouse-suggestions` skill to explain, accept or dismiss
   them.

   Each entity type keeps its pending queue separate from its usable/verified surface, so an agent
   without this skill never mistakes an unreviewed item for an approved one:
   `information_schema.relationships` lists only real joins (a proposal shows up there **only after**
   it's accepted); `relationship_proposals` is the pending queue and holds only unreviewed proposals.
   Likewise the `certification` column on `information_schema.tables` shows only settled trust marks,
   while the `certifications` table carries the full review queue.

2. **Summarize each proposal with its evidence** (match rates, sample values, drift state) so a human
   can decide quickly.

3. **On the human's instruction**, promote with the confirmed-action tools. Each promotion is a two-step
   tool: call the `-prepare` variant, surface the confirmation message it returns, wait for the user to
   type the literal `confirm`, then call the matching `-execute` variant with the returned hash. The pairs
   are `posthog:data-catalog-metric-approve-prepare` / `-execute`,
   `posthog:data-catalog-certification-certify-prepare` / `-execute`,
   `posthog:data-catalog-certification-deprecate-prepare` / `-execute`,
   `posthog:data-catalog-relationship-accept-prepare` / `-execute`, and
   `posthog:data-catalog-relationship-reject-prepare` / `-execute` (pass the `id` from the queue). A row
   proposed with `proposed_status: 'deprecated'` is settled with the deprecate pair; the approver can
   reject that intent by certifying instead, since deprecate and certify act on any non-deprecated row
   regardless of the proposal's intent. A rejected relationship is suppressed forever, so only reject when
   the human is sure.

4. **Handle drift.** A metric with `is_drifted = true` has diverged from its source insight (or the
   insight is gone). It cannot be approved until the drift is cleared. Surface it for the human rather
   than approving around it, and offer to clear it by either:
   - re-snapshotting the insight's current query with `posthog:data-catalog-metrics-refresh-from-insight-create`
     (the metric lands back at `proposed`, ready for a fresh human approval), or
   - editing the metric to unlink the insight or redefine it directly.

   The `refresh` parameter on `posthog:data-catalog-metric-run` is a query-cache mode, not a drift fix —
   it does not re-snapshot the linked insight.

5. **Retire a metric that should not exist.** Delete with the signed confirmation flow:
   `posthog:data-catalog-metric-delete-prepare`, then `posthog:data-catalog-metric-delete-execute`. Use it when the
   metric duplicates another one, has been superseded, or measures something the team never wanted — not when it is
   merely stale, wrongly defined, or badly named. For those, `posthog:data-catalog-metric-update` keeps the metric's
   history and its `id`; `new_name` renames it in place. Surface the prepared message, wait for the human to reply with
   the literal word `confirm`, then call execute with only the signed confirmation fields. Say what the delete costs:
   an approved metric loses its human vouching, saved SQL and run URLs that name it stop resolving, and the freed name
   may later be claimed by an unrelated metric, so a stored name is not a stable reference across a delete.
