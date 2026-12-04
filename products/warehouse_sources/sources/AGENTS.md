# Warehouse source vendors

This tree holds warehouse source vendors, one directory per vendor. It belongs to the warehouse_sources product.
New vendors go here, not under `products/warehouse_sources/backend/temporal/data_imports/sources/`.
Vendors that other code imports (core-coupled vendors) stay in the product.

## One directory is one vendor

```text
products/warehouse_sources/sources/<vendor>/
  __init__.py      # required: mypy and pytest name a module by the __init__.py files above it
  source.py        # the source class, registered with SourceRegistry
  _config.py       # generated config (pnpm generate:source-configs)
  tests/
    __init__.py
    test_<vendor>.py
```

The loader finds `products/warehouse_sources/sources/<vendor>/source.py` on its own. There is no import list to edit.
A new vendor still needs its `ExternalDataSourceType` enum member.
`products/warehouse_sources/sources/source.template` has the steps. Read the `implementing-warehouse-sources` skill before you build or extend a source.

## Imports

Import shared code only from `products.warehouse_sources.sources.sdk`. Tests can also import from `products.warehouse_sources.sources.sdk.testing`.
Import your own directory as `products.warehouse_sources.sources.<vendor>`. Do not import another vendor.
Hoglint's `sources-vendors-use-sdk` and `sources-vendors-independent` rules check vendor code and vendor tests, including that a vendor does not import a sibling vendor.
If you need a shared name that the SDK does not have, add it to `products/warehouse_sources/sources/sdk/__init__.py` (or `testing.py`) from its origin module.
`products/warehouse_sources/sources/sdk/internals.py` holds names from product modules that the product does not expose. Do not add to it if a module that the product exposes has the name.
A `mock.patch` target names the origin module, not `products.warehouse_sources.sources.sdk`: a patch on a re-export changes nothing.

## Tests

The source test rules in `products/warehouse_sources/backend/temporal/data_imports/sources/AGENTS.md` apply here too.

Vendor tests run with the Django test config of the repo, the same way as the product tests:

```sh
hogli test products/warehouse_sources/sources/<vendor>/
```

`products/warehouse_sources/sources/conftest.py` isolates the job context of each test and caps `time.sleep`, so retry backoff does not run at real duration.
CI runs these tests in the `Warehouse sources checks and tests` job of `.github/workflows/ci-python.yml`, not in Backend CI's Product tests job: `_SUBTREES_RUN_ELSEWHERE` in `products/conftest.py` lists `sources/`, so its tests run in that workflow instead.
`hogli product:lint` refuses a test file under `sources/` that no workflow in its `_EXTERNAL_RUNNERS` list runs ([products/README.md](../../README.md#running-product-tests)).
That job has no Postgres, ClickHouse, Redis or Kafka, so a vendor test must not need one.
A pull request that changes only vendor directories runs the tests of those vendors, the catalog tests of those vendors, and the repo invariants scoped to those directories.
A change to `products/warehouse_sources/sources/sdk/`, a file at the top of `products/warehouse_sources/sources/` (for example `conftest.py`), `products/warehouse_sources/backend/` or any other file runs every vendor.
`tools/warehouse_sources_vendor_selection.py` makes that choice.
In the merge queue, a pull request whose files are all inside vendor directories (markdown aside) gets a lane of its own, so it does not queue behind core changes, and its queue run narrows the same way.
The generated registries in `VENDOR_REGISTRY_FILES` of `tools/warehouse_sources_vendor_selection.py` count as vendor files too, so a new source stays in that lane.
A pull request that also touches any other file outside the vendor directories keeps the shared lanes and usually gets the full queue run.
Keep a vendor change inside its directory to get the short queue run.
