# Dashboards v2 journeys

Each journey is what a person does. A journey that fails because data or a flag is missing stays failed: note why, don't weaken it.

## Open a board

- Go to `/project/<project id>/dashboard-v2` for the list, then a board, or straight to `/project/<project id>/dashboard-v2/<uid>`.
- Wait for queries (several seconds locally), then screenshot the full page.
- Switch tabs by clicking the tab title; the URL gains `?tab=<id>`.
- A query error shows inside its own tile only, so scan every tile.

## Import a Grafana or New Relic export

- On a board, open the menu and choose "Import from Grafana or New Relic" (`data-attr` `dashboard-v2-import-open-dialog`). The dialog is "Import a dashboard" (`data-attr` `dashboard-v2-import`).
- Paste an export into the "Dashboard JSON" field. Samples are in `products/dashboards_v2/frontend/import/service/importDashboard.fixtures.ts`.
- Check the report lists each tile with a status, confirm, and open the new board.
- Text before the JSON is skipped, so a stray copied line is not a failure.

## Edit and save

- Make one change, such as retitling a tile, and wait until the toolbar no longer shows "Unsaved changes" or "Saving…".
- Reload and check the change is still there.
- Conflicts: open the same board in two pages, edit both, and check the second save reports a conflict instead of overwriting.
- Local saves return in milliseconds. To test a race, delay the save request in the page by wrapping `window.fetch` with a wait for that method and URL.
