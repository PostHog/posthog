# Panels that show one product's data

A panel that shows data from a product with its own access level, such as session replay, must refuse that data to a member whose level for the product is "none".
The v1 widget registry does this through `required_product_access`.
Treat every such panel as an authorization change: check it against the threat model below before calling it done, and ask for a security review on the PR.

## Two permissions, checked separately

- **Board access** decides who can open or edit a board (`dashboard` resource). It says nothing about the products a tile shows.
- **Product access** decides who can see a product's data (`session_recording`, `logs`, …). Editing a board never grants it.

A member can be an editor of a board and have no access to a product one of its tiles shows. Both checks apply, and neither implies the other.

## Where the gate lives

| Layer      | What it refuses                                               | Where                                                                                                                                                                                      |
| ---------- | ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Board save | A create, update or restore that adds or changes a gated tile | `_check_panel_access` in `products/dashboards/backend/v2/boards.py`, keyed by panel `type` (`PANEL_PRODUCT_ACCESS`) and by any query `kind` inside the panel (`QUERY_KIND_PRODUCT_ACCESS`) |
| Tile query | A query of a gated kind in the board query batch              | `query_batch.py`, through `QUERY_KIND_PRODUCT_ACCESS`                                                                                                                                      |
| Frontend   | Showing or adding the tile                                    | The panel's `canView` option: a no-access message in the tile, and no entry in the add menu                                                                                                |

The frontend is for the person, not a control. The API takes any document and any query from anyone who can call it.

## Ways around a gate

Check each route for a new gated panel. Every one of these was a real finding on the first gated panel.

- **The API directly.** Anything the UI hides can be sent by hand. Test the gate through the endpoint, not the UI.
- **Another `type`.** The server doesn't validate a panel's shape, so a client can put a gated query under any panel `type`. Gate on the query kind as well as the type.
- **Shared panels.** A saved tile can carry `panel: {"ref": ...}` and keep its content in the document's `panels`, with its own `type` beside the `ref` or a chain of refs. Check every entry in `panels` on its own, not only through the tiles that point at it.
- **Old documents.** A board saved in an older schema, or with legacy `widget`/`widgets` names, must be compared after `upgrade`, or untouched tiles read as changed and the board can't be saved.
- **Restore and import.** Restoring an old version or importing a dashboard writes a document too. Every write path calls the same check.
- **A different query language.** The batch accepts HogQL targets, and HogQL can read a product's tables directly. A query-kind check doesn't see that. Only a gate in HogQL itself covers it (see below).
- **Other endpoints.** `/query`, exports, subscriptions, shared links and AI tools run queries too. A gate in the board code covers only the board.
- **Cached results.** Check access before reading a cached result, not only before running a query.
- **Malformed input.** Stored JSON can hold any value: a list where a string belongs, thousands of tiles. Guard types before lookups and keep comparisons linear, because the check runs while the board row is locked.

## Where the data is gated outside the board

Logs, tracing and metrics are gated in HogQL through `PRODUCT_RESOURCE_TABLES` in `posthog/hogql/database/database.py`.
Their tables leave the database for a member without access, which covers `/query`, HogQL targets and every other caller.
A product gated there needs no board-specific query check.

Session replay is not gated there. A member without replay access can read recordings through `/query` or a HogQL target that selects from `session_replay_events`.
The board checks refuse the board's own routes only. Adding replay tables to `PRODUCT_RESOURCE_TABLES` would also drop them from events and error tracking queries that join to recordings, so it needs its own change.

## Rules for the checks

- Use `products.authorization.backend.facade.api.check` with an explicit `Subject`. Semgrep's `authorization-through-sdk` rule fails CI on a new direct `UserAccessControl` call.
- Refuse only what a save adds or changes. A tile the member leaves alone keeps saving, so a board that someone with access built stays editable.
- Take the denied message from the widget catalog (`get_widget_product_access_denied_message`), as v1 does.

## Tests

Extend the existing cases rather than adding files:

- `test_without_replay_access_a_member_cannot_add_a_recordings_tile_but_can_edit_around_one` in `products/dashboards/backend/tests/api/test_dashboard_v2_boards.py`: add, change, untouched, shared `ref`, a masked or chained `ref`, another `type`, malformed `type` and `ref`.
- `test_a_recordings_tile_runs_only_with_replay_access` in `products/dashboards/backend/tests/api/test_dashboard_v2_query_batch.py`: denied and allowed.

Run each new case against the code without the gate and watch it fail.
