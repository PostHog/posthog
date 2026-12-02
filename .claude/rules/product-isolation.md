---
paths:
  - "products/*/backend/**"
---

**Creating a new product? Run `hogli product:bootstrap <name>` — do not hand-roll the directory.**
The scaffold emits a product that is isolated from its first commit and passes Hoglint's
Isolated level. See "New products must be isolated" in `products/README.md`.

**Otherwise, check this product's isolation status before making changes.**
Look for a `level:isolated <product>` line in `hoglint.ledger`: Hoglint judges the Isolated
level for every product, and a product that passes it is isolated.

- **Isolated:** external code (core, other products) may only import from the
  `backend/facade/` package — `api.py` for data capabilities, and capability submodules
  (`queries.py`, `tasks.py`, `temporal.py`, …) for wiring that core registers or
  dispatches on. Do not expose internal modules directly, and do not add raw
  cross-product imports — go through the target product's facade instead.
  Wiring submodules may only re-export classes that implement a core-owned base
  (`QueryRunner`, `MaxTool`, Temporal defns, `@shared_task`) and are defined under the
  product's wiring locations (`backend/hogql_queries/`, `backend/max_tools.py`,
  `backend/temporal/`, `backend/tasks/`); data and error types belong in
  `facade/contracts.py`; Django models never cross the boundary, except for the few
  classes on the watched-models allowance, whose hand-outs `hoglint.ledger` holds as
  debt (see `products/architecture.md` § Wiring couplings).
  Hoglint derives the files CI watches for the product; `hoglint watched --level isolated`
  prints them. A change that makes the product stop passing the level needs a person.
- **Not isolated** (no ledger line): Hoglint still blocks new boundary findings for it,
  and its old ones are debt in `hoglint.ledger`. Prefer existing facades when they exist
  rather than importing internals.

An import past another product's facade (`public-surface`) only reports: CI lists it for
that product's team and the ledger keeps no line for it. Every other rule blocks, including
a disallowed use of another product's model (`model-crossings`) and an `apps.get_model`
reference to it (`get-model`); their existing uses are debt in `hoglint.ledger`.

If you need to extend what's reachable across a boundary, add a function to the relevant
facade module (or a re-export to its wiring submodule). Do not edit `hoglint.ledger` or
add an exception to `hoglint.exceptions.toml` to make a check pass: a person decides those.
Run `hoglint check` to verify the boundaries. Hoglint judges tests like production code,
so a test may import any product's facade but should not import its internals.
