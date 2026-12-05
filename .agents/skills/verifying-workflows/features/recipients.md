---
covers:
  api_routes:
    - projects:messaging_categories
    - projects:messaging_preferences
    - projects:messaging/preferences
    - root:messaging/preferences
    - projects:messaging_suppressions
    - projects:messaging_provider_imports
  scenes:
    - Workflows
---

# Recipients: opt-outs, categories, suppression

The user manages who may receive messages.

## Sub-features

- `category-crud`: "New message category" and "Edit message category", marketing or transactional.
- `category-import`: from Customer.io or CSV.
- `opt-out-list`: "Search recipients", add, remove, export as CSV.
- `preferences-page`: "Preview opt-out page" and the per-recipient link.
- `suppression-list`: "Search addresses"; sources Manual, Spam complaint, Bounces.
- `provider-import`: "Import from another tool".

## How to get to it

- UI: `/workflows/opt-outs` and `/workflows/suppression`, also under `/broadcasts/` and `/transactional/` (`frontend/OptOuts/OptOutScene.tsx`, `frontend/Suppression/SuppressionList.tsx`).
- API: `messaging_categories` (with `import_from_customerio`, `import_preferences_csv`), `messaging_preferences` (`opt_outs`, `add_opt_out`, `bulk_add_opt_outs`, `remove_opt_out`, `export_opt_outs_csv`, `generate_link`), `messaging_suppressions`, `messaging_provider_imports`, and the public `messaging/preferences` page.
- MCP: `message-categories-*`, `opt-outs-*`, `suppressions-*`, `provider-imports-*` (`products/messaging/mcp/tools.yaml`).
- Code: `products/messaging/backend/presentation/views/`.

## Driving it with control

Unproven.
The seeded test sender step uses `message_category_type: transactional`; a marketing category is where opt-outs apply.

## Gotchas

- The preferences link needs the Node CDP API to mint its token.
