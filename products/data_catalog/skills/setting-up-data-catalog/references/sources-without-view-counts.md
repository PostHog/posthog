# Find the sources without view counts

Use these reads when `posthog:file-system-most-viewed-list` is not available. They rank insights by viewers, and
notebooks and canvases by recent edits, because only insights have a view count here. Run the independent ones
together, after the catalog read in step 1 of the Quick start.

1. `posthog:insights-trending-retrieve` with `days: 30` and `limit: 20`. `view_count` is the number of people who
   opened the insight in that window, on its own or on a dashboard. If the call times out, retry it once.
   A dashboard view counts as a view of each tile, so the tiles of a busy dashboard all get the same count and fill
   the list. When all rows come from one or two dashboards, read one more page with `offset: 20`.
   On a tie, the tool lists the insight that someone edited most recently first. Keep that order.
2. The query kind of every insight on the pages you read, an active alert, the start of each query, and the
   dashboards that hold it. Pass `truncate: false`:

   ```sql
   SELECT i.short_id AS short_id, i.name AS name,
       coalesce(nullIf(JSONExtractString(i.query, 'source', 'kind'), ''), JSONExtractString(i.query, 'kind')) AS query_kind,
       i.id IN (SELECT insight_id FROM system.alerts WHERE enabled) AS has_alert,
       substringUTF8(coalesce(nullIf(JSONExtractString(i.query, 'source', 'query'), ''),
           nullIf(JSONExtractRaw(i.query, 'source', 'series'), ''), i.query), 1, 600) AS query_head,
       arrayFilter(name -> name != '', groupUniqArray(d.name)) AS dashboards
   FROM system.insights AS i
   LEFT JOIN system.dashboard_tiles AS t ON t.insight_id = i.id AND NOT t.deleted
   LEFT JOIN system.dashboards AS d ON d.id = t.dashboard_id
   WHERE i.short_id IN ('<short_id>', '<short_id>')
   GROUP BY short_id, name, query_kind, has_alert, query_head
   ```

3. The SQL cells of the notebooks that changed in the last 30 days. The ones with the most days between creation and
   the last edit come first, because a notebook that people keep editing is one they come back to. Pass
   `truncate: false`:

   ```sql
   SELECT short_id, title, dateDiff('day', created_at, last_modified_at) AS days_from_create_to_edit,
       arraySlice(arrayMap(cell -> substringUTF8(cell[2], 1, 1500),
           arrayFilter(cell -> NOT (cell[1] LIKE '%connectionId=%' OR cell[3] LIKE '%connectionId=%'),
               extractAllGroupsVertical(markdown, '<SQLV2([^>]*?) code="((?:[^"\\\\]|\\\\.)*)"([^>]*)'))), 1, 5) AS sql_cells
   FROM system.notebooks
   WHERE deleted = 0 AND visibility = 'default' AND markdown LIKE '%<SQLV2 %'
       AND last_modified_at > now() - INTERVAL 30 DAY
   ORDER BY days_from_create_to_edit DESC, last_modified_at DESC
   LIMIT 5
   ```

4. The pinned canvases that changed in the last 30 days, only when `posthog:canvas-source-retrieve` is available.
   Read at most 2 with it:

   ```sql
   SELECT id, name, updated_at FROM system.canvases
   WHERE pinned_at IS NOT NULL AND updated_at > now() - INTERVAL 30 DAY
   ORDER BY updated_at DESC
   LIMIT 2
   ```

Then continue with step 2 of the Quick start. In step 3, rank by the viewers of each insight in place of the repeat
viewers of its source. An insight that is absent from the 30-day list is not evidence, however good its name is,
unless the user named its source.
