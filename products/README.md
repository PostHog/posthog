# Products

Each product in PostHog is a **vertical slice**: it contains its backend (Django app), frontend (React/TypeScript), and optionally shared code.
This structure ensures product features are self-contained and can evolve independently.

The **entire product folder** (`products/<product_name>/`) is treated as a **Turborepo package**.
Backend and frontend are sub-parts of that package.

This is the (future) home for all PostHog products ([RFC](https://github.com/PostHog/product-internal/pull/703)).

For the detailed architecture rationale (frozen dataclasses, facades, isolated testing), see [architecture.md](./architecture.md).

## Folder structure

```txt
products/
  __init__.py
  <product_name>/           # Turborepo package boundary
    __init__.py             # allows imports like products.<product>.backend.*
    manifest.tsx            # describes the product's features
    package.json            # defines the product package in Turborepo
    backend/                # Django app
      __init__.py
      apps.py
      checks.py             # optional: Django system checks, imported from apps.py ready()
      models.py
      logic.py              # business logic
      routes.py             # API routes: register_routes(routers) + api_urlpatterns/webhook_urlpatterns, auto-discovered
      migrations/
      facade/               # cross-product Python interface
        __init__.py
        api.py              # facade methods
        contracts.py        # frozen dataclasses (+ enums)
        enums.py            # optional: exported enums/shared types
      presentation/         # DRF views/serializers
        __init__.py
        views.py
        serializers.py
        urls.py
      tasks/                # Celery tasks
        __init__.py
        tasks.py
      tests/
        conftest.py
        test_*.py
    frontend/
      components/
      scenes/
      hooks/
      logics/
      generated/            # OpenAPI-generated TypeScript types
    mcp/                    # MCP tool definitions (tools.yaml) and UI apps — most products
    skills/                 # published agent skills for the product — many products
    services/               # optional: a service this product deploys
    packages/               # optional: a library/CLI this product owns
```

Use `bin/hogli product:bootstrap <name>` to scaffold a new product with this structure.

## Backend conventions

- Each `backend/` folder is a **real Django app**.

- Register it in `INSTALLED_APPS` via `AppConfig`:

  ```python
  # products/feature_flags/backend/apps.py
  from django.apps import AppConfig

  class FeatureFlagsConfig(AppConfig):
      name = "products.feature_flags.backend"
      label = "feature_flags"
      verbose_name = "Feature Flags"
  ```

- ✅ Always use the **real Python path** for imports:

  ```python
  from products.feature_flags.backend.models import FeatureFlag
  ```

- ✅ For relations, use **string app labels**:

  ```python
  class Experiment(models.Model):
      feature_flag = models.ForeignKey(
          "feature_flags.FeatureFlag",
          on_delete=models.CASCADE,
      )
  ```

- ❌ Do **not** import models from `posthog.models` or create re-exports like `products.feature_flags.models`.

This avoids circular imports and keeps migrations/app labels stable.

- Put the product's Django system checks in `backend/checks.py`.
  A system check catches a wrong setting at startup instead of in user traffic.
  `hogli product:lint` enforces three rules:
  - `apps.py` `ready()` imports `backend/checks.py`. Django never runs a check whose module nobody imported.
  - No other product module registers a check.
  - Every check ID starts with `posthog.<product>.`, for example `posthog.canvas.E001`.

  Register each check with `register_check` from `posthog/checks.py`, which documents the ID scheme. `product:bootstrap` does not create the file.

## Frontend conventions

- Each `frontend/` directory contains the frontend app for the product.
- It lives under the same package as the backend.
- Backend and frontend tooling can be independent (`requirements.txt` vs. `package.json`) but remain in the same Turborepo package.
- Jest unit tests for frontend code live inside `frontend/tests/` (or alongside the file as `*.test.ts` / `*.spec.ts`).
- Playwright end-to-end tests for a product live inside `frontend/e2e/` as `*.spec.ts` — these are discovered by `playwright.config.ts` and run by the E2E CI workflow. Import shared fixtures via the `@playwright-utils/*` and `@playwright-pages/*` aliases. See `playwright/README.md` for details.

## Shared code

If backend and frontend need shared schemas, validators, or constants, put them in a `shared/` directory under the product.
Keep shared code minimal to avoid tight coupling.

## What a product can own

`backend/` and `frontend/` are the core, but a product owns more than that.

Beyond `backend/` + `frontend/` + `manifest.tsx` + `package.json`, most products also carry:

- `mcp/` — MCP tool definitions (`tools.yaml`), UI apps, and the product's [sections of the MCP server instructions](../services/mcp/CONTRIBUTING.md#product-instruction-sections) (`instructions/`) (the majority of products expose these)
- `skills/` — published agent skills for the product (many products). A skill that needs a repository checkout goes in `.agents/skills/` (see `/writing-skills`)

And anything else attributable to a single product — nest it here rather than in a top-level dir:

- `services/<svc>/` — a service or worker the product deploys
- `packages/<lib>/` — a library or CLI the product owns
- dev/CI/backfill scripts, benchmarks, audits, fixtures and dummy-data generators

Co-locating keeps tooling boundaries (CODEOWNERS, CI filters, lint) on the `products/<product>/**` path instead of hand-synced `<product>-*` prefixes.
Reserve top-level `tools/`, `services/`, `packages/`, and `cli/` for things no single product owns.
See [monorepo-layout.md](/docs/internal/monorepo-layout.md) → "What a product can own" for the full rationale and the nest-then-promote rule for shared packages.

## Product requirements

- Each high level product should have its own folder.
  - Please keep the top level folders `under_score` cased, as dashes make it hard to import files in some languages (e.g. Python).
- Each product has a few required files / folders:
  - `manifest.tsx` - describes the product's features. All manifest files are combined into `frontend/src/products.tsx` and `frontend/src/products.json` on build.
  - `package.json` - describes the frontend dependencies. Ideally they should all be `peerDependencies` of whatever is in `frontend/package.json`
  - `__init__.py` - allows imports like `products.<product>.backend.*` (only if backend exists)
    - `backend/__init__.py` - marks the backend directory as a Python package/Django app (only if backend exists).
    - `frontend/` - React frontend code. We run oxfmt/oxlint only on files in the `frontend` folder on commit.
    - `backend/` - Python backend code. It's treated as a separate django app.

## Adding a new product

To move shared code out of an existing product into a new one, read [Shared code as its own product](architecture.md#shared-code-as-its-own-product) first.

The easiest way is to use hogli:

```bash
bin/hogli product:bootstrap your_product_name
```

This creates the full structure with apps.py, package.json, etc.

To check your product structure follows conventions:

```bash
bin/hogli product:lint your_product_name
```

The lint command validates:

- **Test file coverage**: a test file in a subtree that `_SUBTREES_RUN_ELSEWHERE` in `products/conftest.py` lists, or in a top-level `dags/`, does not run in the Product tests job, so a workflow that `_EXTERNAL_RUNNERS` in the check lists must run it
- **No `backend:contract-check`** in `package.json` or `turbo.json`: nothing reads it, and Hoglint derives the watched files

The lint does not check the boundaries between products.
Hoglint checks them: run `hoglint check`.
Hoglint judges its Isolated level for every product, and nothing in a product marks it: a product that passes is isolated.
PostMono, the planner that picks the backend tests of each pull request ([tools/postmono-posthog](../tools/postmono-posthog/README.md)), then skips the full Django test suite for a change in that product that leaves its watched files untouched.
A changed non-Python file of the product outside `frontend/` and test directories, other than Markdown, runs the suite too, because Hoglint watches Python modules only.
Hoglint derives the watched files from the tree; `hoglint watched --level isolated` prints them per product, with the reasons a product does not pass.

> [!NOTE]
> To migrate a product to full isolation (facade + contracts + selective testing), use the `isolating-product-facade-contracts` skill. See [products/architecture.md](architecture.md) for the target architecture.

### New products must be isolated

`hoglint.ledger` records each product that passes the Isolated level as a `level:isolated <product>` line.
A product fails the level when it has a tracked Python file under `backend/` and the ledger has no such line for it.
`hogli product:lint --all` compares those failing products with the base commit and fails when a product fails that did not fail there.
That covers a new product, a product that stops passing, and a product that a split or a rename creates.
A product that passes the level needs no edit, and nothing exempts a product from the check.
A product whose backend disappears must be removed entirely: deleting the backend while `products/<name>/` keeps other files fails the check.
CI passes the pull request's base with `--base`; a local run compares with the merge base of origin/master.

`hogli product:bootstrap` scaffolds a product that is already isolated: real facade and contracts.
The scaffold passes Hoglint's Isolated level from its first commit, so bootstrap ends with `hoglint check --write-ledger`, which adds the product's `level:isolated` line.
Commit `hoglint.ledger` in a commit of its own, after the product, so that a reviewer sees the ledger change apart from the code. `hoglint compare` fails a pull request that lacks the line.
A change that makes a product stop passing the level fails `hogli product:lint --all`.

### Manual setup

- Create a new folder `products/your_product_name`, keep it underscore-cased.
- Create a `manifest.tsx` file
  - Describe the product's frontend `scenes`, `routes`, `urls`, file system types, and project tree (navbar) items.
  - All manifest files are combined into a single `frontend/src/products.tsx` file on build.
  - NOTE: we don't copy imports into `products.tsx`. If you add new icons, update the imports manually in `frontend/src/products.tsx`. It only needs to be done once.
  - NOTE: if you want to add a link to the old pre-project-tree navbar, do so manually in `frontend/src/layout/navigation-3000/navigationLogic.tsx`
- Create a `package.json` file:
  - Keep the package name as `@posthog/products-your-product-name`. Include `@posthog/products-` in the name.
  - Update the global `frontend/package.json`: add your new npm package under `dependencies`.
  - If your scenes are linked up with the right paths, things should just work.
  - Each scene can either export a React component as its default export, or define a `export const scene: SceneExport = { logic, component }` object to export both a logic and a component. This way the logic stays mounted when you move away from the page. This is useful if you don't want to reload everything each time the scene is loaded.
- Create `__init__.py` and `backend/__init__.py` files if your product has python backend code.
  - `__init__.py` allows imports like `products.<name>.backend.*`
  - `backend/__init__.py` marks the backend directory as a Python package / Django app.
  - Register the backend as a Django app with an `AppConfig` that sets `label = "<name>"` (not `products.<name>`).
  - Modify `posthog/settings/web.py` and add your new product under `PRODUCTS_APPS`.
  - Add your API routes in `backend/routes.py` with a `register_routes(routers)` function (e.g. `routers.projects.register(r"my_thing", MyThingViewSet, "project_my_thing", ["team_id"])`). It is auto-discovered — once the product is in `PRODUCTS_APPS`, `posthog/api/__init__.py` finds and calls `register_routes(routers)` with no edit to core. See `posthog/api/routing.py:RouterRegistry` for the available router handles (`projects`/`environments`/`organizations`/`root`).
  - For a plain Django path no router can carry, such as an inbound webhook endpoint, add an `api_urlpatterns` or `webhook_urlpatterns` list to the same `routes.py`. Core mounts them at `api/<product>/` and `webhooks/<product>/` in one slot in `posthog/urls.py`, so the routes in each list are relative to that mount. See [docs/internal/url-routing.md](../docs/internal/url-routing.md).
  - NOTE: we will automate some of these steps in the future, but for now, please do them manually.

## Adding or moving backend models and migrations

- Create or move your backend models under the product's `backend/` folder.
- Use direct imports from the product location (e.g., `from products.experiments.backend.models import Experiment`)
- Use string-based foreign key references to avoid circular imports (e.g., `models.ForeignKey("posthog.Team", on_delete=models.CASCADE)`)
  - A `ForeignKey` **targeting a hot table** (`posthog.Team`, `posthog.User`, `posthog.Organization`, `posthog.Project`, including `settings.AUTH_USER_MODEL`) is unsafe even within the same database, and even for a brand-new `CreateModel`: building the FK constraint takes a `SHARE ROW EXCLUSIVE` lock on the _referenced parent_ table, which can stall a deploy under write traffic. `HotTableAlterPolicy` blocks this in CI. Either declare the FK with `db_constraint=False` (no parent lock at all, app-level enforcement only) or add it as a real constraint with the two-phase `AddForeignKeyNotValid` / `ValidateForeignKey` helpers. See [Foreign Keys to Hot Tables](https://github.com/PostHog/posthog/blob/master/docs/published/handbook/engineering/safe-django-migrations.md#foreign-keys-to-hot-tables). (This is a different problem from the cross-database FK limitation below — that one is about FKs _across separate product databases_.)
- Create a `products/your_product_name/backend/migrations` folder.
- Run `python manage.py makemigrations your_product_name -n initial_migration`
- If this is a brand-new model, you're done.
- If you're moving a model from the old `posthog/models/` folder, there are more things to do:
  - Make sure the model's `Meta` class has `db_table = 'old_table_name'` set along with `managed = True`.
  - Run `python manage.py makemigrations posthog -n remove_old_product_name`
  - The generated migrations will want to `DROP TABLE` your old model, and `CREATE TABLE` the new one. This is not what we want.
  - Instead, we want to run `migrations.SeparateDatabaseAndState` in both migrations.
  - Follow the example in `posthog/migrations/0548_migrate_early_access_features.py` and `products/early_access_features/migrations/0001_initial_migration.py`.
  - Move all operations into `state_operations = []` and keep the `database_operations = []` empty in both migrations.
  - Run and test this a few times before merging. Data loss is irreversible.

## Separate product databases

Database isolation is part of the broader product isolation architecture (see [architecture.md](./architecture.md)). Products communicate through facades and frozen dataclass contracts — never through shared ORM queries or cross-product joins. Separate databases enforce this at the infrastructure level: if your product can't reach another product's tables, you can't accidentally couple to them.

New products get their own Postgres database by default (`hogli product:bootstrap` adds a route automatically).

**Opting out:** Remove the product's entry from `products/db_routing.yaml` and everything falls back to `default`. This weakens isolation — a bad migration or traffic spike in your product can impact the entire app, and nothing prevents accidental cross-product ORM queries. Acceptable reasons to opt out: the product has no models, or it's in early prototyping and not yet following the facade pattern.

### How it works

A route in `products/db_routing.yaml` declares which app label gets its own database:

```yaml
routes:
  - app_label: visual_review
    database: visual_review
```

This automatically:

- Registers `visual_review_db_writer` and `visual_review_db_reader` as Django database aliases
- Routes all reads/writes for the `visual_review` app through `ProductDBRouter`
- Runs migrations via `bin/migrate` (calls `migrate_product_databases` management command)
- Creates the database in local Docker via the Postgres init script

Locally (`DEBUG=1`), it auto-connects to `posthog_visual_review` on localhost. In prod, the infrastructure handles env vars and connections automatically. If the env var is absent, the route is silently skipped.

### Adding a new product database

1. Add a route in `products/db_routing.yaml` (this repo)
2. Ask `#team-infrastructure` to provision the database — they'll handle the cluster, credentials, and connection plumbing

### Team scoping (required)

Every model that stores tenant data **must** have a `team_id` field. This is PostHog's primary tenant isolation boundary — without it, there's no way to enforce that one team can't see another's data.

For product databases, use `ProductTeamModel` as your base class. It provides `team_id` plus a fail-closed manager that raises `TeamScopeError` when queries run without team context. See `posthog/models/scoping/README.md` for the full API.

```python
from posthog.models.scoping.product_mixin import ProductTeamModel

class MyModel(ProductTeamModel):
    name = models.CharField(max_length=255)
    # team_id inherited — BigIntegerField, indexed, no FK
```

### Cross-database constraints

Postgres doesn't support foreign keys across databases. Models on a product database **must not** use `ForeignKey` to models in the main database (Team, User, etc.). Use plain integer fields instead:

```python
# Do this — plain integer, no FK constraint
team_id = models.BigIntegerField(db_index=True)

# Not this — can't reference a table in another database
team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE)
```

ForeignKeys between models **within the same product database** are fine.

This aligns with the facade pattern: if your product needs data from Team or User, fetch it through the facade using IDs — don't join to the table directly. Consequences:

- No `select_related`/`prefetch_related` across databases — use the facade or manual batch fetching
- No `ON DELETE CASCADE` from the main DB — handle cleanup in application code or via background tasks
- No `transaction.atomic()` spanning both databases — design for eventual consistency across boundaries

### Resilience: the circuit breaker

Separate databases only isolate failures if your product's outage can't drag the rest of the app down with it. Two layers provide that:

1. **`connect_timeout=3`** on every product alias — a connection to an unreachable host fails in 3s instead of blocking on the OS TCP default (60-120s).
2. **A fail-fast circuit breaker** (`posthog/db_circuit_breaker.py`) on a custom database backend (`posthog.db_backends.failopen`). When a product DB is unreachable, the breaker opens after a few connection failures and then raises immediately on connect — in microseconds, instead of waiting on the timeout. This frees the worker to serve other requests, so one product database going down can't exhaust the shared worker pool and take the whole app offline.

Breaker state lives in Redis, so one worker tripping the breaker is seen by all pods at once. The breaker is **per product alias**: while it's open, only that product's endpoints fail (fast, with an `OperationalError`); everything else is unaffected. After a cooldown, a single probe request tests recovery and closes the breaker on success. If Redis itself is unavailable the breaker fails safe (stays closed) so it can never be what takes a healthy database offline.

There is **no fail-open redirect to `default`** — product tables don't exist there, so a redirect would only produce a different error. The isolation win is _fast, contained failure_, not silent degradation. Tune via `PRODUCT_DB_CIRCUIT_BREAKER_*` env vars; disabled in tests by default.

## Running product tests

CI runs each product in its own **Product tests** job of Backend CI on Depot, as one pytest over its whole folder, from `products/<product_name>/`, with the arguments in `PRODUCT_PYTEST_ARGV` (`.github/scripts/turbo-discover.js`).
To add backend tests to a product, add test modules with pytest's default names (`test_*.py`) anywhere in its folder, usually `backend/tests/`. The job collects them, and nothing else needs to list them.

`products/conftest.py` skips the subtrees that other jobs run: each product's top-level `dags/`, and the paths in its `_SUBTREES_RUN_ELSEWHERE` list (`signals/backend/emission`, `signals/eval`, `stamphog/packages` and `warehouse_sources/sources`).
To run a subtree's tests in another workflow instead of the Product tests job, add the subtree to that list, run its tests in that workflow, and name the subtree in `_EXTERNAL_RUNNERS` in `tools/hogli-commands/hogli_commands/product/checks.py`: `hogli product:lint` refuses a test file there that no listed workflow runs.

`hogli test` runs the same command for a product folder, then the product's other tests, such as Jest and Go, with their own runners.
Extra arguments go to pytest only, and a folder without Python tests skips pytest:

```bash
hogli test products/visual_review
```

PostMono decides which products' jobs a pull request runs, and which of them wait for the merge queue.
It counts every product folder in the tree, so a new product needs no `package.json` script and no Turbo entry for its backend tests.
The old `backend:test` scripts are gone.
To force a full run of every backend test, add the `run-ci-backend` label to the pull request.
To see why CI ran or skipped your product's tests, read [My PR ran unexpected tests](../tools/postmono-posthog/README.md#my-pr-ran-unexpected-tests).

See the [PostMono README](https://github.com/PostHog/postmono#readme) for how selective testing works, and [architecture.md](./architecture.md#9-contract-based-testing) for what lets a change skip other products' tests.
