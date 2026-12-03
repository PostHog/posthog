# Board specs agent guide

This foundation product holds the schema of a stored dashboards v2 board document: its version upgrades, its size cap and the values Postgres refuses in jsonb.
Dashboards and every other product that stores a board document validate it here.

- Keep this product free of I/O and of imports from feature products. hoglint's `foundation-direction` rule blocks a feature-product import.
- Expose only what a product needs to check, upgrade or read the title, tags and folder of a document it saves. Storage, the API and access control stay in `products/dashboards/`.
- To change the schema, add an entry to `UPGRADES` in `backend/logic/schema.py` and raise `CURRENT_SCHEMA_VERSION` in `backend/facade/contracts.py` with it. The dashboards v2 client applies the same rules, so change it in the same PR.
