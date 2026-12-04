# Panels that show one product's data

A panel that shows data from a product with its own access level, such as session replay, must refuse that data to a member whose level for the product is "none".
The v1 widget registry does this through `required_product_access`. Dashboards v2 does it in three places, and a new gated panel needs all three.

## Where the gate lives

| Layer      | What it refuses                                               | Where                                                                                                      |
| ---------- | ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Board save | A create, update or restore that adds or changes a gated tile | `PANEL_PRODUCT_ACCESS` in `products/dashboards/backend/v2/boards.py`, panel `type` → access resource       |
| Tile query | A query of the product's kind in the board query batch        | `_PRODUCT_QUERY_ACCESS` in `products/dashboards/backend/v2/query_batch.py`, query `kind` → access resource |
| Frontend   | Showing or adding the tile                                    | The panel's `canView` option: the tile shows a no-access message, and the add menu leaves the panel out    |

The frontend check is for the person. The two backend checks are the gate, because the API takes any document and any query.

## Rules

- Check access through `products.authorization.backend.facade.api.check` with an explicit `Subject`. Semgrep's `authorization-through-sdk` rule fails CI on a new direct `UserAccessControl` call.
- Refuse only what the save adds or changes. A tile the member leaves alone keeps saving, so a board that someone with access built stays editable. The comparison is by tile id and panel.
- Resolve shared panels. A saved tile can carry `panel: {"ref": ...}` and keep its content in the document's `panels`; the save check reads through the reference.
- Compare against the stored document after `upgrade`, so tiles on a board saved in an older schema don't read as changed.
- Read stored JSON defensively: `type` can be any JSON value, and a document can hold thousands of tiles, so the comparison stays a set lookup.
- Take the denied message from the widget catalog (`get_widget_product_access_denied_message`), as v1 does.

## Outside the board

`/query` runs a `RecordingsQuery` for a member without replay access. Logs, tracing and metrics are gated lower, in HogQL, through `PRODUCT_RESOURCE_TABLES` in `posthog/hogql/database/database.py`; those tables leave the database for a member without access, which covers every caller. A product gated there needs no board-specific query check.

## Tests

Extend the existing cases rather than adding new files:

- `test_without_replay_access_a_member_cannot_add_a_recordings_tile_but_can_edit_around_one` in `products/dashboards/backend/tests/api/test_dashboard_v2_boards.py`: add, change, untouched, shared `ref`.
- `test_a_recordings_tile_runs_only_with_replay_access` in `products/dashboards/backend/tests/api/test_dashboard_v2_query_batch.py`: denied and allowed.
