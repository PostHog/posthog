#!/usr/bin/env node

// Discovers which products need testing and builds a GitHub Actions matrix.
//
// Isolation detection: `hoglint watched` judges the Isolated level for every
// product and names the ones that pass it, with each one's watched files.
// Nothing in a product marks it; the ledger's `level:isolated` lines record
// which products pass. An isolated product can be tested alone when the diff changes none
// of its watched files. Products changed by Turbo's Git affectedness query are
// selected for product tests. Any change in a product that is not isolated
// triggers the full test suite (all products + Django), and so does an
// answer Hoglint could not give.
//
// Lib packages are the other kind of workspace package with a backend:test task:
// the Python distributions under packages/ (@posthog/owners-yaml and the like). They
// never become matrix entries, because their own tests run in ci-python.yml.
// They matter here as cascade sources. Each one is a uv distribution, so Hoglint
// resolves an import of it as third-party and records no edge to it, which means
// nothing declares who its consumers are. A changed lib's direct consumers come
// from scanning products/ for its import statements, and the Hoglint map then
// supplies the product-to-product closure over those consumers. The same scan
// covers posthog/, ee/ and common/, where an importer has no product id to
// select, so the only sound answer there is the full suite.
//
// Products under SMALL_THRESHOLD duration get grouped into one matrix entry
// to avoid spinning up a full Docker stack for a handful of tests.
// Durations come from .test_durations (maintained by pytest-split).
// DEDICATED_BUCKET_PRODUCTS opt out of grouping and always run alone.
//
// Backend test selection: the selector's output (SELECTION_JSON) decides which
// Django tests run and, on a legacy diff or a trusted product cascade, which products
// stay in the matrix. One verdict feeds both, so the two matrices can never disagree
// about whether the selection is trustworthy. A product cascade is trusted by phase,
// see TRUSTED_PRODUCT_CASCADE_PHASE.
//
// Input:  LEGACY_CHANGED env var ("true"/"false")
//         SCHEMA_CHANGED env var ("true"/"false") — when set and LEGACY_CHANGED
//         is false, schema-impact.js narrows the matrix to products that
//         depend on the affected posthog.schema types.
//         SELECTION_JSON — path to the backend test selector's output, empty when
//         it did not run or failed. It runs on a legacy diff, and on a ready PR's
//         product-only diff too.
//         SELECTION_APPLIES ("true"/"false") — whether this run is one that selects
//         at all; false leaves the Django matrix alone.
//         SELECTION_DISABLED ("true"/"false") — the DISABLE_BACKEND_TEST_SELECTION
//         kill switch.
//         PR_DRAFT ("true"/"false") — what an untrusted selection falls back to.
//         FULL_RUN_ALREADY_PASSED ("true"/"false") — a full run passed on an earlier head of
//         this PR (backend-full-run-state.js), so a product cascade or a selector full-run
//         request runs the selected subset. QUEUE_KICK_REARMED only reaches telemetry.
//         .github/new-events-schema-targets.txt — the test paths of the events_json leg,
//         which runs them against the native-JSON events table.
// Output: JSON on stdout: { matrix, run_legacy, django_shards, selection }
//         Diagnostics on stderr

const { execFileSync } = require('child_process')
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { analyzeSchemaImpact, readBaseSchema } = require('./schema-impact')

// --- Product shard sizing (same Amdahl shape as Django below) ---
// The test pool is not fungible across products, so a product is the unit of
// work: bin-pack products into target-sized jobs, and multi-shard split any
// single product that overflows on its own. A job runs what it holds
// sequentially, so its wall is the sum of its parts, not the max.
// One flat wall-clock target for every test shard, Django and products alike.
// Predictability is the point: a dev who kicks off CI knows what a shard costs
// without knowing which segment it is. Sizing solves wall = overhead + work/n
// for n, so the target is a promise about the PR lane (where the overheads below
// are fitted); master pays extra overhead (full migration replay) on top.
// A full run's wall is the pre-shard preamble plus the slowest of its shards.
// The preamble (discovery, matrix build, runner start) measures ~5.5 min, and
// sizing bounds the slowest shard at the target rather than the average, so a
// 12-minute shard target puts a full PR run near 18 minutes end to end.
const TARGET_WALL_SECONDS = 12 * 60
// Per-product cost within a runner that the junit-scaled durations do not hold:
// turbo dispatch, pytest collection, Django init for each later product in a
// bucket. The first product's share is in PRODUCT_JOB_BASE_OVERHEAD_SECONDS.
// Fitted Nov 2026 from step logs of full PR runs (20-23s per later leg).
const PRODUCT_PER_PRODUCT_OVERHEAD_SECONDS = 20
// Headroom on a packed bucket, covering error in the recorded durations alone.
// A bucket runs its products sequentially, so its wall is the sum of its parts
// and it needs no allowance for an uneven split. That allowance belongs to the
// split path, which derives its own in productSplitShards.
const PRODUCT_BUCKET_SAFETY_FACTOR = 1.1
// No headroom constant for a split product: the gap between the mean shard that
// sizing solves for and the max shard that sets the wall is derived per product
// in productSplitShards below.
// Per-shard overhead for a split product job: the job base (runner start, docker
// stack, deps, post steps) plus the session cost (collection, session fixtures)
// that every shard of a split pays again, which grows with suite size. Fitted
// Nov 2026 against job walls of full PR runs: a split shard ran
// 135-200s (p50) past its share of the junit-scaled work, and ~55s more at p90.
// The constant sits at that p90 so the slowest shards still land on the target.
const PRODUCT_JOB_OVERHEAD_SECONDS = 260
// The base alone, for packed buckets: their products are small, so the session
// share is the per-product overhead above rather than a large suite's collection.
// Fitted from the same runs: a packed job of 2 to 7 products ran ~175s (p50) and
// ~230s (p90) past its junit-scaled work.
const PRODUCT_JOB_BASE_OVERHEAD_SECONDS = 200
// Sentinel entry the timing workflow writes into .test_durations after it scales
// the product entries to their JUnit-measured totals (see
// optimize_test_durations.py). Product jobs record call-only durations, which
// under-report fixture-heavy suites several-fold (warehouse-sources: 16 min
// recorded vs 38 min real), so unscaled sums must not be trusted as magnitudes.
// The key is not a real file, so pruning drops it: read it before pruning. It
// survives the --store-durations round trip like any restored entry.
const PRODUCTS_SCALED_MARKER = 'products/.junit-scaled'
// Temporal tests of products NOT listed below run in Django CI's Temporal segment,
// so they must not also count toward that product's own size.
const EXCLUDED_PATH_SEGMENTS = ['/temporal/']
// Products that run their OWN temporal suite inside the product test job, so their
// temporal durations count toward product sizing, otherwise a big suite lands in
// one unsharded bucket and times out.
//
// Every shard in backend CI already starts COMPOSE_PROFILES=temporal, in the django
// job and in turbo-tests alike, so running a temporal suite here costs no extra
// infrastructure. The product's backend:test must name its temporal path.
const PRODUCTS_RUNNING_TEMPORAL_IN_JOB = new Set([
    'batch-exports',
    'managed-warehouse',
    'subscriptions',
    'tasks',
    'warehouse-sources',
])
// Products that always get their own matrix entry instead of sharing one, so a
// hang cannot cancel job-mates when the job timeout fires. The cost is a
// dedicated runner, so a product belongs here only while its wall runs close
// enough to the job timeout that a hang is a realistic outcome.
const DEDICATED_BUCKET_PRODUCTS = new Set()

// --- Staleness detection for .test_durations ---
// When a product's test files on disk significantly outnumber what .test_durations
// covers, the duration data is stale and cost estimates are unreliable. In that
// case, fall back to a file-count-based estimate to prevent under-sharding.
// Threshold: if fewer than 70% of on-disk test files appear in .test_durations,
// treat the product's duration data as stale.
const STALENESS_COVERAGE_THRESHOLD = 0.7
// Conservative per-file fallback duration (seconds) when stale. Accounts for
// parametrized tests that expand a single file into many test cases.
const STALENESS_FALLBACK_SECONDS_PER_FILE = 5

// --- Django shard auto-sizing (Amdahl's law) ---
// wall_clock = overhead + (total_from_durations_file / shards)
//
// .test_durations has migration-tax contamination removed by
// optimize_test_durations.py: tests recorded far above their JUnit call
// time (the DB-setup walk lands on the first DB-touching test whenever a
// run built the DB in-pytest) are floored back to that call time.
// Durations reflect actual test work.
//
// Per-segment overhead constants below cover the fixed per-shard cost
// outside test work: job setup, pytest collection, per-shard DB setup,
// per-segment infra.
//
// These are calibrated for the PR path, which is >95% of runs. On PRs the
// test DB is primed from a cached pre-migrated schema dump (restore step in
// ci-backend.yml, ~60s) instead of walking Django migrations, so the per-
// shard overhead stays small. Measured as wall_clock minus the shard's
// corrected test work on a PR run with the schema cache hitting:
//   Core:     median ~4.5 min, max ~9 min  → 4 min is tight but holds
//   CorePOE:  median ~4 min                → 4 min
//   Temporal: median ~4 min                → 6 min has headroom for temporal-server boot
//
// Master pushes SKIP the schema-cache restore and walk migrations fresh
// (~7 min), so master shards carry a much larger overhead. Sizing at a fixed
// efficiency handles that on its own: a bigger O means fewer shards, each
// doing more work, which is the correct response. A fixed wall target could
// not express it, because the same number meant two different things per lane.
//
// Refitted from run 32713377568 as mean(shard wall) - work/shards. The mean is
// exact whatever the split quality was, because the shards partition the work.
//   Core     6 shards, mean 16.32 min, work 68.3 min -> 4.93
//   CorePOE  3 shards, mean  6.67 min, work  6.0 min -> 4.67
//   Temporal 6 shards, mean 12.17 min, work 54.8 min -> 3.03
// Temporal was previously the highest of the three and is in fact the lowest,
// which is what left it under-sharded relative to Core.
const DJANGO_OVERHEAD_SECONDS_BY_SEGMENT = {
    Core: 295,
    CorePOE: 280,
    Temporal: 182,
    // The events_json leg is a Core job over its own path list, so it takes Core's overhead.
    JsonTargets: 295,
}
const DJANGO_MIN_SHARDS = 3
const DJANGO_MAX_SHARDS = 50

const TURBO_EXEC_OPTS = { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'], maxBuffer: 50 * 1024 * 1024 }
// CI puts turbo on PATH without installing the workspace. A local checkout has it installed.
const LOCAL_TURBO_BIN = './node_modules/.bin/turbo'
const TURBO_BIN = fs.existsSync(LOCAL_TURBO_BIN) ? LOCAL_TURBO_BIN : 'turbo'

function runTurbo(args) {
    return execFileSync(TURBO_BIN, args, TURBO_EXEC_OPTS)
}

function parseTurboTasks(raw) {
    return JSON.parse(raw).tasks.filter((t) => !/NONEXISTENT/.test(t.command))
}

function parseAffectedTasks(raw) {
    return JSON.parse(raw).data.affectedTasks.items
}

const PRODUCT_PACKAGE_PREFIX = '@posthog/products-'

function isProductPackage(pkg) {
    return pkg.startsWith(PRODUCT_PACKAGE_PREFIX)
}

function packageToProduct(pkg) {
    return pkg.replace(PRODUCT_PACKAGE_PREFIX, '')
}

function getAffectedTaskProducts(tasks) {
    return [
        ...new Set(
            tasks
                .map((t) => t.package.name)
                .filter(isProductPackage)
                .map(packageToProduct)
        ),
    ].sort()
}

// The lib packages a diff touched, as { name, directory }. The affected query
// reports package names only, so the directory comes from the dry-run task list,
// which carries both. A package present in one list and not the other would mean
// the two turbo runs disagree, so it throws rather than dropping a cascade source.
function getAffectedLibPackages(testTasks, affectedTasks) {
    const directories = new Map(
        testTasks.filter((t) => !isProductPackage(t.package)).map((t) => [t.package, t.directory])
    )
    return [...new Set(affectedTasks.map((t) => t.package.name).filter((name) => !isProductPackage(name)))]
        .sort()
        .map((name) => {
            const directory = directories.get(name)
            if (!directory) {
                throw new Error(`affected package '${name}' has no directory in the backend:test task list`)
            }
            return { name, directory }
        })
}

function getAllProducts(testTasks) {
    return [...new Set(testTasks.map((t) => t.package).filter(isProductPackage).map(packageToProduct))].sort()
}

function affectedArgs(taskName) {
    const args = ['query', 'affected', '--tasks', taskName]
    if (process.env.TURBO_SCM_BASE) {
        args.push('--base', process.env.TURBO_SCM_BASE)
    }
    if (process.env.TURBO_SCM_HEAD) {
        args.push('--head', process.env.TURBO_SCM_HEAD)
    }
    return args
}

// Turbo's affected query for one task, null when it fails. The caller decides whether
// that is fatal (a products-only diff has nothing else to go on) or only disables the
// narrowed product matrix on a legacy diff.
function queryAffectedTasks(taskName) {
    try {
        return parseAffectedTasks(runTurbo(affectedArgs(taskName)))
    } catch (e) {
        console.error(`::warning::turbo affected query for ${taskName} failed: ${e.message}`)
        if (e.stderr) {
            console.error(e.stderr.toString().slice(0, 1000))
        }
        return null
    }
}

function logAffectedReasons(label, tasks) {
    const reasons = {}
    for (const task of tasks) {
        const reason = task.reason?.__typename || 'Unknown'
        reasons[reason] = (reasons[reason] || 0) + 1
    }
    console.error(`${label} affected reasons: ${JSON.stringify(reasons)}`)
}

// --- Test quarantine (.test_quarantine.json) ---
// Schema contract: tools/hogli-commands/hogli_commands/quarantine/core.py.
// This script consumes a deliberately trivial subset of it: pytest entries
// with an explicit `product:<dashed-name>` selector and `mode: "skip"` drop
// the whole product from the matrix (mode "run" entries need no matrix change
// — their tests xfail in-shard). ISO date strings compare lexicographically;
// an entry is active while today <= expires.
const QUARANTINE_FILE = '.test_quarantine.json'

function quarantinedSkipProducts(jsonText, todayISO) {
    const parsed = JSON.parse(jsonText)
    if (parsed?.version !== 1 || !Array.isArray(parsed.entries)) {
        return new Set()
    }
    const products = new Set()
    for (const entry of parsed.entries) {
        if (typeof entry?.id !== 'string' || !entry.id.startsWith('product:')) {continue}
        if ((entry.runner ?? 'pytest') !== 'pytest' || entry.mode !== 'skip') {continue}
        if (typeof entry.expires !== 'string' || entry.expires < todayISO) {continue}
        products.add(entry.id.slice('product:'.length))
    }
    return products
}

function loadQuarantinedSkipProducts(todayISO) {
    try {
        return quarantinedSkipProducts(fs.readFileSync(QUARANTINE_FILE, 'utf-8'), todayISO)
    } catch (e) {
        // Fail-open: a missing or malformed file means no quarantine, never a blocked matrix.
        console.error(`Warning: could not read ${QUARANTINE_FILE} (${e.message}) — quarantine ignored`)
        return new Set()
    }
}

function loadBaseQuarantinedSkipProducts(base, todayISO) {
    // Fail-open: file absent at base (or unreadable ref) means nothing was quarantined there.
    try {
        const raw = readBaseSchema(base, QUARANTINE_FILE)
        return raw === null ? new Set() : quarantinedSkipProducts(raw, todayISO)
    } catch {
        return new Set()
    }
}

// Warn on names matching no real product (catches the dash/underscore mixup:
// the dir is batch_exports but the product is batch-exports), then drop the
// rest from the matrix.
function dropProducts(products, allProducts, names, label) {
    const allProductSet = new Set(allProducts)
    for (const name of names) {
        if (!allProductSet.has(name)) {
            console.error(
                `::warning::${label}: unknown product '${name}' — use the dashed name (e.g. 'batch-exports'), not the directory form`
            )
        }
    }
    const remaining = products.filter((p) => !names.has(p))
    console.error(`${label}: ${[...names].join(',')} — dropped ${products.length - remaining.length} product(s)`)
    return remaining
}

// A product whose backend:test only echoes a message runs no test, yet a matrix
// entry for it still pays the whole Docker stack and dependency setup.
function testlessProducts(testTasks) {
    return new Set(
        testTasks
            .filter((t) => isProductPackage(t.package) && /^echo[ \t][^;&|`$()<>\n\r]*$/.test(t.command.trim()))
            .map((t) => packageToProduct(t.package))
    )
}

// --- hoglint: the watched sets and the dependent cascade ---
// When a product's contract changes, Turbo's graph has no edges to the
// products that depend on it (no workspace deps, no `dependsOn`), so those
// dependents never get retested — see #70556. `hoglint map` is the graph we
// actually have: it walks the real imports of every Python file under
// hoglint.toml's source roots, the same import graph `hoglint compare` checks
// in CI, so it can't drift from what's importable. It reads the files, so an
// import no config names (a module path in a string, a test that imports
// another product's facade) still cascades. Reuse it to compute who
// transitively depends on a changed product's contract.
//
// A product's contract is its watched set: the files `hoglint watched` names
// because code outside the product runs or reaches them, every file of its
// facade, presentation and migrations, and the package __init__.py files
// above them. Hoglint derives the set from the tree; nobody keeps a list.
//
// One `hoglint watched --map` run writes both answers. hoglint_run.py pins Hoglint
// and Django in its PEP 723 block and runs under `uv run --no-project`, so the
// callers need uv and nothing from the Python project.
const HOGLINT_RUN_SCRIPT = path.join(__dirname, 'hoglint_run.py')
const PRODUCTS_DIR = 'products/'

// Turbo package names are dashed; product directories are underscored. Every
// boundary crossing goes through these, so the convention is stated once
// rather than re-derived at each call site.
const productToModule = (product) => product.replace(/-/g, '_')
const moduleToProduct = (module) => module.replace(/_/g, '-')

// The product that owns a file path from the map, or null for a file outside
// products/ (posthog, ee, common, tools) and for the loose files directly under
// products/ (conftest.py, __init__.py).
function productOfFile(file) {
    if (!file.startsWith(PRODUCTS_DIR)) {
        return null
    }
    const [product, rest] = file.slice(PRODUCTS_DIR.length).split('/', 2)
    return rest === undefined ? null : product
}

// Markdown in a product's prompts/ directory is a prompt that product code sends to a model, or that
// its tests read, so a change to it reaches the product. Any other Markdown is documentation.
// The product_prompts_read_at_runtime filter in ci-backend.yml starts this workflow for the same
// files, because the backend filter's Markdown exclude drops them.
const PRODUCT_PROMPT_MARKDOWN = /^products\/[^/]+\/(?!frontend\/)(.+\/)?prompts\/.+\.md$/

function isProductPromptMarkdown(file) {
    return PRODUCT_PROMPT_MARKDOWN.test(file)
}

// Core Markdown that Django reads at runtime. posthog/views.py renders the llms.txt template.
// Keep in step with the core_markdown_read_at_runtime filter in ci-backend.yml, which sets
// LEGACY_CHANGED for these files.
const CORE_MARKDOWN_READ_AT_RUNTIME = ['posthog/templates/llms_txt.md']

// A file in a product's skills/ directory other than Python: Markdown, templates, data. Product code
// reads these at runtime, and no code outside products/ reads them, so core cannot reach a change
// to one. It runs the suites of the products that read it, its own and CROSS_PRODUCT_SKILLS_READERS,
// and never Django. Python under skills/ is code that Turbo and the selector see like any other.
const PRODUCT_SKILLS_DATA = /^products\/[^/]+\/skills\/.+(?<!\.py)$/

function isProductSkillsData(file) {
    return PRODUCT_SKILLS_DATA.test(file)
}

// The products whose backend reads another product's skills at runtime, with the path each one reads.
// A skills file reaches its own product, and every reader whose path it sits under. A product that
// reads only its own skills, such as context_layer, needs no entry.
// The product_skills_read_at_runtime filter in ci-backend.yml starts this workflow for every skills file.
const CROSS_PRODUCT_SKILLS_READERS = [
    // tasks/backend/logic/services/local_skills.py walks and hashes every products/*/skills tree to
    // build the skills that task sandboxes get.
    { path: 'products/', reader: 'tasks' },
    // skills/backend/bundled_skills.py reads the name of every products/*/skills skill.
    { path: 'products/', reader: 'skills' },
    // signals/backend/scout_harness/lazy_seed.py seeds this skill into each team's scout skills.
    { path: 'products/replay_vision/skills/exploring-replay-vision-observations/', reader: 'signals' },
]

function skillsReadersOf(file) {
    if (!isProductSkillsData(file)) {
        return []
    }
    return CROSS_PRODUCT_SKILLS_READERS.filter(({ path }) => file.startsWith(path)).map(({ reader }) => reader)
}

const UNDECLARED_PRODUCT_INPUT = /^products\/([^/]+)\/(backend|skills)\/(.+)$/

function isUndeclaredProductInput(file) {
    if (isProductPromptMarkdown(file)) {
        return true
    }
    const match = UNDECLARED_PRODUCT_INPUT.exec(file)
    if (!match) {
        return false
    }
    const [, , root, rest] = match
    return !rest.includes('__pycache__/') && !(root === 'backend' && rest.endsWith('.md'))
}

function productsWithUndeclaredInputChanges(changedFiles, allProductSet) {
    const products = new Set()
    for (const file of changedFiles) {
        if (!isUndeclaredProductInput(file)) {
            continue
        }
        for (const product of [moduleToProduct(productOfFile(file)), ...skillsReadersOf(file)]) {
            if (allProductSet.has(product)) {
                products.add(product)
            }
        }
    }
    return [...products].sort()
}

// `-z` keeps each path as written. Without it git quotes a non-ASCII path ("products/x/caf\303\251.py"),
// which matches no watched file.
function listChangedFiles(base, head) {
    return execFileSync('git', ['diff', '--name-only', '--no-renames', '-z', base, head], TURBO_EXEC_OPTS)
        .split('\0')
        .filter(Boolean)
}

// Collapse Hoglint's file map ({ file: [files that import it] }) into
// product -> [products it imports]. Keys and values are product directory
// names (underscores); callers normalize to/from Turbo's dashed names. Every
// product that owns a file in the map is a key, with or without cross-product
// imports, so a reader can tell "no importers" from "not walked".
//
// Files outside products/ (posthog, ee, common) are dropped on both sides
// deliberately. See importDependents for why routing through them would be
// wrong, not just inconvenient. Test files stay in: a test that imports
// another product's facade depends on that product as much as production
// code does.
function productGraphFromImportMap(fileMap) {
    const graph = new Map()
    const node = (product) => {
        if (!graph.has(product)) {
            graph.set(product, new Set())
        }
        return graph.get(product)
    }
    for (const [imported, importers] of Object.entries(fileMap)) {
        const importedProduct = productOfFile(imported)
        if (importedProduct !== null) {
            node(importedProduct)
        }
        for (const importer of importers) {
            const importerProduct = productOfFile(importer)
            if (importerProduct === null) {
                continue
            }
            const deps = node(importerProduct)
            if (importedProduct !== null && importedProduct !== importerProduct) {
                deps.add(importedProduct)
            }
        }
    }
    return new Map([...graph].map(([product, deps]) => [product, [...deps].sort()]))
}

// Reverse transitive closure over the product graph: who (transitively)
// depends on any of `changedProducts`? Input/output are Turbo-style names
// (dashes); moduleGraph keys/values are directory names (underscores) — convert
// at the boundary in both directions, since a mismatch here doesn't error,
// it just silently returns nothing (a false negative — exactly the bug this
// is fixing).
//
// Deliberately never traverses through posthog/ee (moduleGraph has already
// dropped them as nodes): routing through core degenerates the cascade to
// "every product" — most products depend on core and core depends on most
// products, so any path through it reaches the whole graph. Core's own tests
// aren't at risk either way — a contract change already forces runLegacy so
// the full Django suite runs. The accepted gap is the mediated path (product
// A -> a core wrapper -> product X's facade); measurement showed it's mostly
// either unreachable (no product imports the file) or funnels through a few
// composition-root hubs where "imports Team" doesn't mean "depends on a
// product's behavior" — the residual after excluding those is a handful of
// narrow wrappers reaching at most a few products each.
//
// `direct` stops the walk after the first hop. A change in A can break C's
// tests through B without C ever importing A, so the merge gate stays
// transitive; see contractCascadeIsDirect for the runs that take one hop.
// Merge-queue lane assignment asks a narrower question and passes direct: true;
// see trunk-impacted-targets.js for why one hop is the boundary there.
function importDependents(changedProducts, moduleGraph, { direct = false } = {}) {
    const reverse = new Map()
    for (const [product, deps] of moduleGraph) {
        for (const dep of deps) {
            if (!reverse.has(dep)) {reverse.set(dep, [])}
            reverse.get(dep).push(product)
        }
    }

    const changedSet = new Set(changedProducts.map(productToModule))
    const visited = new Set()
    const queue = [...changedSet]
    while (queue.length > 0) {
        const current = queue.shift()
        for (const dependent of reverse.get(current) || []) {
            if (visited.has(dependent) || changedSet.has(dependent)) {continue}
            visited.add(dependent)
            if (!direct) {queue.push(dependent)}
        }
    }
    return [...visited].map(moduleToProduct)
}

// The JSON format of `hoglint watched` this script reads.
const WATCHED_FORMAT = 1
// A cold run takes about a minute. Past this the run counts as failed.
const HOGLINT_TIMEOUT_MS = 6 * 60 * 1000

// No product is isolated when Hoglint gives no complete answer: more tests, never fewer.
function unreadWatchedSets(status, digest = null) {
    return { status, digest, isolated: new Set(), watched: new Map() }
}

const isPlainObject = (value) => typeof value === 'object' && value !== null && !Array.isArray(value)

// Reads the JSON of `hoglint watched` into { status, digest, isolated, watched }:
//   status    'ok'; 'incomplete' when Hoglint says an unknown can make a set too small;
//             'unavailable' when the text is no answer in the format this script reads
//   digest    the start of the answer's sha256: the same tree, policy and engine give the
//             same bytes, so the digest names the sets a selection read
//   isolated  the product directories that pass the Isolated level
//   watched   product directory -> Set of the repo-relative paths it watches
// A product that fails the level, or that is missing, is not isolated.
function parseWatchedAnswer(text) {
    let answer
    try {
        answer = JSON.parse(text)
    } catch (e) {
        console.error(`::warning::Could not parse hoglint's watched answer (${e.message}) — no product counts as isolated`)
        return unreadWatchedSets('unavailable')
    }
    if (answer?.format !== WATCHED_FORMAT || typeof answer.groups !== 'object' || answer.groups === null) {
        console.error(`::warning::hoglint's watched answer is not format ${WATCHED_FORMAT} — no product counts as isolated`)
        return unreadWatchedSets('unavailable')
    }
    const digest = crypto.createHash('sha256').update(text).digest('hex').slice(0, 16)
    if (answer.complete !== true) {
        console.error(
            `::warning::hoglint's watched answer is incomplete (${JSON.stringify(answer.problems ?? [])}) — no product counts as isolated`
        )
        return unreadWatchedSets('incomplete', digest)
    }
    const isolated = new Set()
    const watched = new Map()
    for (const [product, group] of Object.entries(answer.groups)) {
        // An empty set would read as "no watched file changed" and skip Django.
        if (!isPlainObject(group?.watched)) {
            console.error(`::warning::hoglint's watched answer has no readable watched files for ${product} — no product counts as isolated`)
            return unreadWatchedSets('unavailable', digest)
        }
        watched.set(product, new Set(Object.keys(group.watched)))
        if (group.passes === true) {
            isolated.add(product)
        }
    }
    return { status: 'ok', digest, isolated, watched }
}

// Hoglint map exits 0 and reads no import from a file it cannot parse, so a
// syntax error hides that file's imports. That cannot under-test here: a file broken on master
// fails ruff and every import of it, and a file the PR broke sits in a product
// Turbo already selects.
function readImportMap(file) {
    try {
        return JSON.parse(fs.readFileSync(file, 'utf-8'))
    } catch (e) {
        console.error(
            `::warning::Could not parse the hoglint map (${e.message}) — the dependent cascade widens to every product and no product counts as isolated`
        )
        return null
    }
}

// The other repo paths a file runs through: each hop of a symlink chain, the real location of the
// file and of each hop (a symlinked directory on the way names a path that is not the file's own),
// and the real path the chain ends at. Every one counts: a change to an intermediate link
// retargets the chain, and a deleted last hop leaves the chain dangling, where realpath fails.
// The hops resolve by text against each link's directory, so a dangling chain still names its
// deleted file. A regular file outside any symlinked directory has none.
const MAX_SYMLINK_HOPS = 40

function linkedPaths(file, repoRoot) {
    const realRoot = fs.realpathSync(repoRoot)
    const paths = []
    const addRealLocation = (full) => {
        try {
            paths.push(path.relative(realRoot, path.join(fs.realpathSync(path.dirname(full)), path.basename(full))))
        } catch {
            // A deleted directory has no real location; its text path is already in the list.
        }
    }
    let current = path.join(repoRoot, file)
    addRealLocation(current)
    for (let hop = 0; hop < MAX_SYMLINK_HOPS; hop++) {
        let isLink
        try {
            isLink = fs.lstatSync(current).isSymbolicLink()
        } catch {
            break
        }
        if (!isLink) {
            break
        }
        current = path.resolve(path.dirname(current), fs.readlinkSync(current))
        paths.push(path.relative(repoRoot, current))
        addRealLocation(current)
    }
    try {
        paths.push(path.relative(realRoot, fs.realpathSync(current)))
    } catch {
        // The chain dangles: its last hop is the deleted file.
    }
    return [...new Set(paths)].filter((linked) => linked !== file)
}

// Whether a changed path touches a path a file runs through: the path itself, a file under it,
// or a directory above it (a retargeted or deleted directory symlink).
function touchesPath(changed, runPath) {
    return changed === runPath || changed.startsWith(`${runPath}/`) || runPath.startsWith(`${changed}/`)
}

// Python runs the __init__.py of every package above a module before the module itself. These
// are the ones inside the product, from the file's own package up to products/<product>/.
function packageInitsAbove(file, product, repoRoot) {
    const productDir = `${PRODUCTS_DIR}${product}`
    const found = []
    let dir = path.posix.dirname(file)
    while (dir === productDir || dir.startsWith(`${productDir}/`)) {
        const init = `${dir}/__init__.py`
        if (init !== file && fs.existsSync(path.join(repoRoot, init))) {
            found.push(init)
        }
        dir = path.posix.dirname(dir)
    }
    return found
}

// Code outside a product runs more of the product than the files it imports: each of those
// files runs what it imports in turn, and the package __init__.py files above it. So a
// product's watched set grows by every file of the product that is reachable inside it from a
// file code outside imports or from a watched file. The map holds every import, a
// function-local one too, so the closure follows those as well. Without a map no product
// counts as isolated.
function closeWatchedSets(watched, fileMap, repoRoot = process.cwd()) {
    if (watched.status !== 'ok') {
        return watched
    }
    if (fileMap === null) {
        return unreadWatchedSets('unavailable', watched.digest)
    }
    const importsInside = new Map()
    const importedFromOutside = new Map()
    const add = (map, key, value) => {
        if (!map.has(key)) {
            map.set(key, new Set())
        }
        map.get(key).add(value)
    }
    for (const [imported, importers] of Object.entries(fileMap)) {
        const product = productOfFile(imported)
        if (product === null) {
            continue
        }
        for (const importer of importers) {
            if (productOfFile(importer) === product) {
                add(importsInside, importer, imported)
            } else {
                add(importedFromOutside, product, imported)
            }
        }
    }
    const closed = new Map()
    for (const [product, files] of watched.watched) {
        const reached = new Set()
        const queue = [...files, ...(importedFromOutside.get(product) ?? [])]
        while (queue.length > 0) {
            const file = queue.pop()
            if (reached.has(file)) {
                continue
            }
            reached.add(file)
            queue.push(...(importsInside.get(file) ?? []), ...packageInitsAbove(file, product, repoRoot))
        }
        closed.set(product, reached)
    }
    // A watched file runs every path it resolves through, so those are watched too.
    for (const files of closed.values()) {
        for (const file of [...files]) {
            for (const linked of linkedPaths(file, repoRoot)) {
                files.add(linked)
            }
        }
    }
    return { ...watched, watched: closed }
}

// Runs `hoglint watched --map` in repoRoot and returns { graph, watched }: the product graph or
// null, and parseWatchedAnswer's result. When uv is missing, the run fails or it times out, the
// graph is null and no product is isolated. Callers must treat
// a null graph as "unknown dependents" and widen the matrix — never as "no dependents", which
// would silently under-test exactly the contract changes this cascade guards.
function runHoglint(repoRoot) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hoglint-'))
    const watchedFile = path.join(dir, 'watched.json')
    const mapFile = path.join(dir, 'map.json')
    try {
        execFileSync(
            'uv',
            // No level has `claimed_by`, so Hoglint needs the level named.
            ['run', '--no-project', HOGLINT_RUN_SCRIPT, 'watched', '--level', 'isolated', '--out', watchedFile, '--map', mapFile],
            { ...TURBO_EXEC_OPTS, cwd: repoRoot, timeout: HOGLINT_TIMEOUT_MS }
        )
        const fileMap = readImportMap(mapFile)
        const watched = closeWatchedSets(parseWatchedAnswer(fs.readFileSync(watchedFile, 'utf-8')), fileMap, repoRoot)
        return { graph: fileMap === null ? null : productGraphFromImportMap(fileMap), watched }
    } catch (e) {
        console.error(
            `::warning::hoglint watched failed (${e.message}) — no product counts as isolated and the dependent cascade widens to every product`
        )
        return { graph: null, watched: unreadWatchedSets('unavailable') }
    } finally {
        fs.rmSync(dir, { recursive: true, force: true })
    }
}

// The run reads every Python file and takes most of a minute, so its answer is kept per
// process; a second caller gets the same answer, a failure included.
const hoglintByRoot = new Map()

function loadHoglint(repoRoot) {
    if (!hoglintByRoot.has(repoRoot)) {
        hoglintByRoot.set(repoRoot, runHoglint(repoRoot))
    }
    return hoglintByRoot.get(repoRoot)
}

function loadImportGraph(repoRoot = process.cwd()) {
    return loadHoglint(repoRoot).graph
}

function loadWatchedSets(repoRoot = process.cwd()) {
    return loadHoglint(repoRoot).watched
}

// What the selection telemetry records of the run: whether the answer was read, and which.
// Empty when no Hoglint run happened in this process.
function watchedTelemetry(repoRoot = process.cwd()) {
    const answer = hoglintByRoot.get(repoRoot)
    return {
        watched_status: answer ? answer.watched.status : '',
        watched_digest: answer ? answer.watched.digest : null,
    }
}

// Python files under products/ that the diff deleted, or null when the diff
// cannot be read. Renames count as deletions of the old path. Empty without a
// base ref: a push run tests everything regardless.
//
// The map is read from the head tree, so a deleted file is not a key in it and
// an importer of that file has no edge left; the importer's suite would be the
// one that fails on the missing module. Any such file makes the cascade
// unknown, so callers widen on it as they do on an unreadable map.
function deletedProductPythonFiles() {
    const base = process.env.TURBO_SCM_BASE
    if (!base) {
        return []
    }
    try {
        return execFileSync(
            'git',
            ['diff', '--name-only', '--no-renames', '-z', '--diff-filter=D', `${base}...HEAD`, '--', 'products/'],
            TURBO_EXEC_OPTS
        )
            .split('\0')
            .filter((file) => file.endsWith('.py') && productOfFile(file) !== null)
    } catch (e) {
        console.error(`::warning::Could not list deleted files against ${base} (${e.message}) — the dependent cascade widens to every product`)
        return null
    }
}

// Whether a contract change cascades to direct dependents only. On a selecting
// PR run it does: a direct importer is the only product that can reference the
// changed symbols, and a product further out sees only its importer's unchanged
// code, the same exposure an isolated product's internal edit gives its
// dependents, which retests none of them. The product cycle in the import map
// makes the transitive walk reach most products from any seed inside it. The
// merge queue and master do not select, so they keep the transitive walk and
// catch a break mediated through an intermediate product before it lands.
function contractCascadeIsDirect({ applies, disabled }) {
    return applies && !disabled
}

// Products that depend on `products` per the Hoglint map, transitively unless
// `direct`, or null when the map cannot be read. Callers treat null as
// "unknown dependents" and widen.
function importDependentProducts(products, allProductSet, { direct = false } = {}) {
    const deleted = deletedProductPythonFiles()
    if (deleted === null) {
        return null
    }
    if (deleted.length > 0) {
        console.error(`Deleted product files have no importer edges in the hoglint map: ${JSON.stringify(deleted)} — the dependent cascade widens to every product`)
        return null
    }
    const importGraph = loadImportGraph()
    if (importGraph === null) {
        return null
    }
    return importDependents(products, importGraph, { direct }).filter((p) => allProductSet.has(p))
}

// The files that make Hoglint's policy or engine. A diff that changes one would be
// judged by watched sets that its own change computed.
const WATCHED_POLICY_FILES = ['hoglint.toml', 'pyproject.toml', '.github/scripts/hoglint_run.py']
const WATCHED_POLICY_DIRS = ['tools/hoglint/']

function watchedPolicyChanges(changedFiles) {
    return (changedFiles ?? []).filter(
        (file) => WATCHED_POLICY_FILES.includes(file) || WATCHED_POLICY_DIRS.some((dir) => file.startsWith(dir))
    )
}

// A file under a product that the product's code, or core's, can run or read: anything outside
// its frontend and test directories, other than Markdown that is not a prompt. Skills data is not
// one either: productsWithUndeclaredInputChanges adds its readers apart from any core cascade.
const NOT_PRODUCT_INPUT_DIRS = ['frontend', 'tests', 'test', '__pycache__']

function isProductInputFile(file) {
    if (productOfFile(file) === null || isProductSkillsData(file)) {
        return false
    }
    if (file.endsWith('.md') && !isProductPromptMarkdown(file)) {
        return false
    }
    const directories = file.split('/').slice(2, -1)
    return !directories.some((directory) => NOT_PRODUCT_INPUT_DIRS.includes(directory))
}

// A non-Python product input: a seed, a template or a manifest that product or core code reads,
// or the product's package.json or turbo.json, which decide what Turbo selects. Hoglint watches
// Python modules only, so a change to one counts as a watched change.
function isProductDataFile(file) {
    return !file.endsWith('.py') && isProductInputFile(file)
}

// The products (dashed names, among allProducts) that a product input or a product test input of
// the diff sits in. Turbo's affected query sees only a product's declared backend:test inputs,
// and a product's own turbo.json can narrow those, so it can report none of these.
// Skills data is left out: core cannot reach it, so it must not start a product's cascade into
// Django. The script adds its readers' suites after the cascade.
function productsReachedByFiles(changedFiles, allProducts, repoRoot = process.cwd()) {
    const allProductSet = new Set(allProducts)
    const inputProducts = (changedFiles ?? [])
        .filter(isProductInputFile)
        .map((file) => moduleToProduct(productOfFile(file)))
        .filter((product) => allProductSet.has(product))
    const testInputProducts = productsWithUndeclaredInputChanges(
        (changedFiles ?? []).filter((file) => !isProductSkillsData(file)),
        allProductSet
    )
    const links = linksToChangedFiles(changedFiles ?? [], repoRoot)
    if (links === null) {
        console.error('::warning::git ls-files failed, so a changed symlink target is unknown — reaching every product')
        return [...allProducts].sort()
    }
    const linkProducts = links
        .map(productOfFile)
        .filter((product) => product !== null)
        .map(moduleToProduct)
        .filter((product) => allProductSet.has(product))
    return [...new Set([...inputProducts, ...testInputProducts, ...linkProducts])].sort()
}

// The tracked symlinks under products/ whose target the diff changed, or null when git cannot list
// them. A symlink runs or reads its target, and the target can sit where a change reaches no
// product (tests/, frontend/).
function linksToChangedFiles(changedFiles, repoRoot) {
    if (changedFiles.length === 0) {
        return []
    }
    let listing
    try {
        // The listing of every file under products/ runs to megabytes, past execFileSync's 1 MB default.
        listing = execFileSync('git', ['ls-files', '-s', '-z', '--', PRODUCTS_DIR], {
            cwd: repoRoot,
            encoding: 'utf8',
            maxBuffer: 256 * 1024 * 1024,
        })
    } catch {
        return null
    }
    const links = []
    for (const entry of listing.split('\0')) {
        if (!entry.startsWith('120000 ')) {
            continue
        }
        const link = entry.slice(entry.indexOf('\t') + 1)
        const linked = linkedPaths(link, repoRoot)
        if (linked.some((runPath) => changedFiles.some((file) => touchesPath(file, runPath)))) {
            links.push(link)
        }
    }
    return links
}

// The products among `products` (dashed names) whose watched set the diff touched: a
// changed file in the set, a data file of the product, or a deleted or renamed-away
// file under the product. A deleted file is in no set of the head tree, so any deletion
// counts. Without a list of changed files every product counts.
function productsWithWatchedChanges(products, changedFiles, deletedFiles, watched) {
    if (changedFiles === null) {
        return [...products].sort()
    }
    return products
        .filter((product) => {
            const prefix = `${PRODUCTS_DIR}${productToModule(product)}/`
            const files = watched.get(productToModule(product)) ?? new Set()
            return changedFiles.some(
                (file) =>
                    files.has(file) ||
                    (file.startsWith(prefix) && (deletedFiles.has(file) || isProductDataFile(file))) ||
                    // A changed directory symlink sits above the watched paths it redirects.
                    [...files].some((runPath) => runPath.startsWith(`${file}/`))
            )
        })
        .sort()
}

// What a diff with no legacy edit runs for the products it reached: the ones Turbo's affected
// query reports, and every product a changed product file sits in.
// Pure: Hoglint's answer, the diff and the dependent cascade come in as arguments.
//   affectedProducts  the products Turbo's affected query reports, dashed names
//   allProducts       every product
//   watched           parseWatchedAnswer's result
//   changedFiles      the diff's files, or null when there is no base to diff against
//   deletedFiles      the diff's files the head tree no longer has, as a Set
//   direct            whether a watched change cascades to direct dependents only
//   dependentsOf      (products, { direct }) => the products that depend on them, or null
//                     when unknown
// Returns { products, runLegacy, runLegacyReason, diffProducts, dependentCascade }.
// diffProducts is the set the diff reached when a cascade widened the matrix, else null.
function decideProductChange({ affectedProducts, allProducts, watched, changedFiles, deletedFiles, direct, dependentsOf }) {
    const none = { runLegacyReason: '', diffProducts: null, dependentCascade: '' }
    const everything = (runLegacyReason) => ({ ...none, products: allProducts, runLegacy: true, runLegacyReason })
    // Before the empty check: a policy-only diff reaches no product, yet it changes every watched set.
    const policyChanges = watchedPolicyChanges(changedFiles)
    if (policyChanges.length > 0) {
        console.error(
            `hoglint's policy or engine changed (${JSON.stringify(policyChanges)}) — the watched sets come from this diff, so all products + Django run`
        )
        return everything('watched_policy')
    }
    // A file directly under products/ (the package's __init__.py, the shared conftest.py,
    // db_routing.yaml that settings read) belongs to no one product and runs for all of them.
    // So does a symlink there whose target changed.
    const isLooseRoot = (f) => f.startsWith(PRODUCTS_DIR) && !f.slice(PRODUCTS_DIR.length).includes('/')
    const links = linksToChangedFiles(changedFiles ?? [], process.cwd())
    if (links === null) {
        console.error('git ls-files failed, so a changed symlink target under products/ is unknown — testing all products + Django')
        return everything('products_root')
    }
    const looseRoot = [...(changedFiles ?? []).filter((f) => isLooseRoot(f) && !f.endsWith('.md')), ...links.filter(isLooseRoot)]
    if (looseRoot.length > 0) {
        console.error(`Shared files under products/ changed (${JSON.stringify(looseRoot)}) — testing all products + Django`)
        return everything('products_root')
    }
    const reached = [...new Set([...affectedProducts, ...productsReachedByFiles(changedFiles, allProducts)])].sort()
    if (reached.length === 0) {
        console.error('No product changes detected')
        return { ...none, products: [], runLegacy: false }
    }
    if (watched.status !== 'ok') {
        console.error(`hoglint gave no complete watched answer (${watched.status}) — testing all products + Django`)
        return everything('watched_unavailable')
    }
    const nonIsolated = reached.filter((p) => !watched.isolated.has(productToModule(p)))
    if (nonIsolated.length > 0) {
        console.error(`Non-isolated products changed: ${JSON.stringify(nonIsolated)} — testing all products + Django`)
        // Products that import the changed product's internals keep their events_json paths too.
        const dependents = dependentsOf(nonIsolated, { direct: false })
        return {
            ...everything('non_isolated_product'),
            diffProducts: dependents === null ? null : [...new Set([...reached, ...dependents])].sort(),
        }
    }
    const touched = productsWithWatchedChanges(reached, changedFiles, deletedFiles, watched.watched)
    if (touched.length === 0) {
        console.error('Only unwatched files of isolated products changed — Django can be skipped')
        return { ...none, products: reached, runLegacy: false }
    }
    console.error(`Watched files of isolated products changed: ${JSON.stringify(touched)} — Django will run`)
    const dependentCascade = direct ? 'direct' : 'transitive'
    const dependents = dependentsOf(touched, { direct })
    if (dependents === null) {
        // Fail toward over-testing, like the quarantine loaders above: without the
        // graph we cannot know which products depend on the changed contract, and
        // guessing "none" silently recreates the gap this cascade exists to close.
        console.error('Dependent cascade unavailable — testing all products rather than risk skipping a dependent')
        return { ...everything('contract_cascade'), dependentCascade }
    }
    if (dependents.length > 0) {
        console.error(
            `Dependent products cascaded in via hoglint map: ${JSON.stringify(dependents)} (${dependentCascade}ly depend on ${JSON.stringify(touched)})`
        )
    }
    const products = [...new Set([...reached, ...dependents])].sort()
    return { products, runLegacy: true, runLegacyReason: 'contract_cascade', diffProducts: products, dependentCascade }
}

// Products a schema change reaches, [] for a purely additive change, or null when
// the schema diff is unavailable and every product has to run.
function schemaAffectedProducts() {
    const impact = analyzeSchemaImpact({ scmBase: process.env.TURBO_SCM_BASE })
    console.error(`Schema impact: ${JSON.stringify({ kind: impact.kind, counts: impact.counts, reason: impact.reason })}`)
    if (impact.kind === 'fallback') {
        return null
    }
    if (impact.kind !== 'impacting') {
        console.error('Schema change is purely additive — no extra products needed')
        return []
    }
    console.error(`Schema-affected products: ${JSON.stringify(impact.affectedProducts)}`)
    if (impact.wildcardProducts && impact.wildcardProducts.length > 0) {
        console.error(
            `Products with unresolved schema module imports (always tested): ${JSON.stringify(impact.wildcardProducts)}`
        )
    }
    return impact.affectedProducts
}

// The products a legacy diff must test whatever the backend test selector reached: the
// ones Turbo saw change, their import dependents, and the ones a schema change reaches.
// Null when any of that is unknowable, which callers must treat as "do not narrow".
function legacyMustRunProducts(affectedTasks, allProductSet, schemaChanged) {
    const affected = getAffectedTaskProducts(affectedTasks)
    const dependents = importDependentProducts(affected, allProductSet)
    if (dependents === null) {
        return null
    }
    const schemaProducts = schemaChanged ? schemaAffectedProducts() : []
    if (schemaProducts === null) {
        return null
    }
    return [...new Set([...affected, ...dependents, ...schemaProducts])]
}

// The backend test selector's output (tools/snob_backend_test_selection_shadow.py), or
// null when it is absent or unreadable.
function loadSelection(path) {
    if (!path) {
        return null
    }
    try {
        return JSON.parse(fs.readFileSync(path, 'utf-8'))
    } catch (e) {
        console.error(`::warning::Could not read the backend test selection at ${path} (${e.message}) — the full matrices will run`)
        return null
    }
}

// Products to test on a legacy diff once the selection is trusted: the must-run set
// plus the products the selector reached through the import graph. Callers narrow only
// on a `selected` verdict, so the trust rules live in decideSelection, not here.
function narrowedProducts(products, mustRunProducts, selection) {
    const selected = ((selection.combined && selection.combined.products) || []).map(moduleToProduct)
    const keep = new Set([...mustRunProducts, ...selected])
    console.error(`Products reached by the backend test selector: ${JSON.stringify(selected)}`)
    return products.filter((p) => keep.has(p))
}

// Strips non-finite values so a single corrupted entry can't NaN-poison the
// matrix (Math.ceil(NaN) silently propagates through sort/compare, making a
// product vanish from packing without an error). Returns null when the file is
// absent or is not a JSON object.

function loadDurationsFile(file) {
    let parsed
    try {
        parsed = JSON.parse(fs.readFileSync(file, 'utf-8'))
    } catch {
        return null
    }
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        console.error(`Warning: ${file} is not a JSON object, ignoring it`)
        return null
    }
    let dropped = 0
    for (const [k, v] of Object.entries(parsed)) {
        if (typeof v !== 'number' || !Number.isFinite(v)) {
            delete parsed[k]
            dropped++
        }
    }
    if (dropped > 0) {
        console.error(`Warning: dropped ${dropped} non-numeric entries from ${file}`)
    }
    return parsed
}

function loadTestDurations() {
    const parsed = loadDurationsFile('.test_durations')
    if (!parsed) {
        console.error('Warning: .test_durations not usable, sharding disabled')
    }
    return parsed
}

// The per-segment plan files are scoped to the node ids one run's JUnit
// actually recorded. Used here only as an allowlist: DJANGO_SEGMENTS stays the
// definition of what a segment runs, and JUnit removes what did not run.
const SEGMENT_PLAN_FILES = { Core: '.test_durations.core', Temporal: '.test_durations.temporal' }

function loadRanNodeIds() {
    const ran = {}
    for (const [segment, file] of Object.entries(SEGMENT_PLAN_FILES)) {
        // Cache-only files. Absent on a miss, and the pruned union covers that.
        const parsed = loadDurationsFile(file)
        if (parsed) {
            ran[segment] = new Set(Object.keys(parsed))
        }
    }
    return ran
}

const fileExistsCache = new Map()

function nodeIdFileExists(nodeId) {
    const file = nodeId.split('::')[0]
    let exists = fileExistsCache.get(file)
    if (exists === undefined) {
        exists = fs.existsSync(file)
        fileExistsCache.set(file, exists)
    }
    return exists
}

// Splitting is immune to dead entries, because pytest-split drops unknown node ids
// before it weights anything. Sizing is not: every total here is a raw sum
// over the union, so dead seconds inflate the shard count with no symptom
// other than fast green shards.
function pruneDeadDurations(durations) {
    if (!durations) {return durations}
    const live = {}
    let deadIds = 0
    let deadSeconds = 0
    for (const [nodeId, dur] of Object.entries(durations)) {
        if (nodeIdFileExists(nodeId)) {
            live[nodeId] = dur
        } else {
            deadIds++
            deadSeconds += dur
        }
    }
    if (deadIds > 0) {
        console.error(
            `  .test_durations: dropped ${deadIds} entries (${(deadSeconds / 60).toFixed(1)} min) for files no longer on disk`
        )
    }
    return live
}

// Recursively collect test files (test_*.py / *_test.py) under a directory.
function collectTestFiles(dir) {
    const files = []
    let entries
    try {
        entries = fs.readdirSync(dir, { withFileTypes: true })
    } catch {
        return files
    }
    for (const entry of entries) {
        const full = path.join(dir, entry.name)
        if (entry.isDirectory()) {
            files.push(...collectTestFiles(full))
        } else if (
            entry.isFile() &&
            entry.name.endsWith('.py') &&
            (entry.name.startsWith('test_') || entry.name.endsWith('_test.py'))
        ) {
            files.push(full)
        }
    }
    return files
}

function productPrefix(product) {
    return `products/${productToModule(product)}/`
}

// --- Lib package consumers (import scan) ---
// The Hoglint map cannot answer who uses a lib package: the package is a uv
// distribution, so Hoglint resolves `import owners_yaml` as third-party and records
// no edge to it. The import statements themselves are the only record, and unlike
// a declared edge they cannot drift from what the code does.
//
// Roots that hold no product, so an importer there can only be answered with the
// full suite.
const CORE_SCAN_DIRS = ['posthog', 'ee', 'common']
// Enough core importers to name in the log; the decision needs only the first.
const CORE_IMPORTER_SAMPLE = 3
const SKIPPED_SCAN_DIRS = new Set(['__pycache__', 'node_modules', '.venv'])

// The Python module a lib package ships, declared in its package.json rather than
// derived from the package name: the two names are independent (@posthog/owners-yaml
// ships owners_yaml). A missing or malformed declaration throws rather than
// returning a guess, because a module name nothing imports scans clean, which
// reads as "no consumer to test" and skips exactly the products the cascade
// exists to select. The character check also keeps the name safe to interpolate
// into the import-scan regex.
function libImportName(directory) {
    const manifest = path.join(directory, 'package.json')
    let declared
    try {
        declared = JSON.parse(fs.readFileSync(manifest, 'utf-8')).pythonImportName
    } catch (e) {
        throw new Error(`could not read ${manifest} (${e.message})`)
    }
    if (typeof declared !== 'string' || !/^[a-z_][a-z0-9_]*$/.test(declared)) {
        throw new Error(
            `${manifest} must declare "pythonImportName" as the Python module the package ships, so a change to it can select the products that import it`
        )
    }
    return declared
}

function collectPythonFiles(dir) {
    const files = []
    let entries
    try {
        entries = fs.readdirSync(dir, { withFileTypes: true })
    } catch {
        return files
    }
    for (const entry of entries) {
        if (SKIPPED_SCAN_DIRS.has(entry.name)) {continue}
        const full = path.join(dir, entry.name)
        if (entry.isDirectory()) {
            files.push(...collectPythonFiles(full))
        } else if (entry.isFile() && entry.name.endsWith('.py')) {
            files.push(full)
        }
    }
    return files
}

// Matches `import <module>` and `from <module> ...`. The anchor at the start of a
// line keeps mentions in comments, docstrings and other prose out, and the
// required `.` or whitespace after the name stops owners_yaml from matching
// owners_yaml_extra. An import under `if TYPE_CHECKING:` still matches, which
// over-tests rather than missing a consumer.
function importPatternFor(module) {
    return new RegExp(`^[ \\t]*(from|import)[ \\t]+${module}([. \\t]|$)`, 'm')
}

// Products with at least one file importing the module, as product ids.
function productsImportingModule(module, productsDir = PRODUCTS_DIR) {
    const importPattern = importPatternFor(module)
    let entries
    try {
        entries = fs.readdirSync(productsDir, { withFileTypes: true })
    } catch {
        return []
    }
    const consumers = []
    for (const entry of entries) {
        if (!entry.isDirectory() || SKIPPED_SCAN_DIRS.has(entry.name)) {continue}
        const files = collectPythonFiles(path.join(productsDir, entry.name))
        if (files.some((file) => importPattern.test(fs.readFileSync(file, 'utf-8')))) {
            consumers.push(moduleToProduct(entry.name))
        }
    }
    return consumers.sort()
}

// Core importers of a lib, as file paths. Core carries no product id, so the only
// sound response to one is the full suite, and running this scan is what keeps the
// "a lib change can skip Django" path honest without a separate lint.
function coreFilesImportingModule(module, dirs = CORE_SCAN_DIRS) {
    const importPattern = importPatternFor(module)
    const found = []
    for (const dir of dirs) {
        for (const file of collectPythonFiles(dir)) {
            if (!importPattern.test(fs.readFileSync(file, 'utf-8'))) {continue}
            found.push(file)
            if (found.length >= CORE_IMPORTER_SAMPLE) {return found}
        }
    }
    return found
}

// Check if .test_durations is stale for a product by comparing on-disk test
// file coverage vs recorded entries. Returns { stale, fileCount, coveredCount, coverage }.
function checkProductStaleness(product, durations) {
    if (!durations) {return { stale: true, fileCount: 0, coveredCount: 0, coverage: 0 }}
    const dirName = productToModule(product)
    const productDir = path.join('products', dirName)
    const testFiles = collectTestFiles(productDir)
    if (testFiles.length === 0) {return { stale: false, fileCount: 0, coveredCount: 0, coverage: 0 }}

    const prefix = productPrefix(product)
    // Build set of file paths that have at least one entry in durations
    const coveredFiles = new Set()
    for (const testPath of Object.keys(durations)) {
        if (testPath.startsWith(prefix)) {
            // Extract file path (everything before ::)
            const filePart = testPath.split('::')[0]
            coveredFiles.add(filePart)
        }
    }

    let coveredCount = 0
    for (const file of testFiles) {
        if (coveredFiles.has(file)) {coveredCount++}
    }

    const coverage = coveredCount / testFiles.length
    return { stale: coverage < STALENESS_COVERAGE_THRESHOLD, fileCount: testFiles.length, coveredCount, coverage }
}

function getProductDuration(product, durations) {
    if (!durations) {
        return 0
    }
    const prefix = productPrefix(product)
    // Temporal tests are normally excluded (they run in the Django Temporal segment), but a product
    // that runs its own temporal suite in the product job must count them toward its size.
    const excluded = PRODUCTS_RUNNING_TEMPORAL_IN_JOB.has(product) ? [] : EXCLUDED_PATH_SEGMENTS
    let total = 0
    for (const [test, dur] of Object.entries(durations)) {
        if (test.startsWith(prefix) && !excluded.some((seg) => test.includes(seg))) {
            total += dur
        }
    }
    return total
}

// The longest single test in a product. pytest-split cuts between tests, never
// inside one, so this is the irreducible grain of any split and it bounds how
// far the worst chunk can run past the mean.
// Budget of test work one product shard can hold, mirroring calculateShards.
function productShardBudget() {
    return Math.max(TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS, PRODUCT_JOB_OVERHEAD_SECONDS / 2, 1)
}

// The parts of a product's duration distribution that sizing needs. Two tests
// longer than half a shard's budget can never share a shard, so those are counted
// rather than summed; the rest are summed, with their own longest, because a
// contiguous chunk of them runs at most one of them past the mean.
function getProductShape(product, durations) {
    const shape = { work: 0, maxTest: 0, heavyCount: 0, lightWork: 0, maxLight: 0, testCount: 0 }
    if (!durations) {
        return shape
    }
    const prefix = productPrefix(product)
    const excluded = PRODUCTS_RUNNING_TEMPORAL_IN_JOB.has(product) ? [] : EXCLUDED_PATH_SEGMENTS
    const heavyThreshold = productShardBudget() / 2
    for (const [test, dur] of Object.entries(durations)) {
        if (!test.startsWith(prefix) || excluded.some((seg) => test.includes(seg))) {
            continue
        }
        shape.work += dur
        shape.testCount += 1
        shape.maxTest = Math.max(shape.maxTest, dur)
        if (dur > heavyThreshold) {
            shape.heavyCount += 1
        } else {
            shape.lightWork += dur
            shape.maxLight = Math.max(shape.maxLight, dur)
        }
    }
    return shape
}

// One definition of a product's work estimate, shared by the split decision
// (buildMatrix) and the bucket cost (packProducts), so they cannot disagree.
//
// When the union carries the scaled marker, its product sums equal the
// JUnit-measured totals and are trusted as magnitudes; the file-count guess then
// only covers products with no entries at all (a brand-new product). Without the
// marker the sums are call-only undercounts, so the legacy staleness guard
// applies: with poor coverage, guess work from file counts to avoid
// under-sharding. `staleUnionWork` is non-null exactly when the guess replaced
// the recorded sum, so the caller can log it once.
function resolveProductSizing(product, durations, productsScaled = false) {
    const shape = getProductShape(product, durations)
    if (productsScaled && shape.work > 0) {
        return { ...shape, staleUnionWork: null, staleness: null }
    }
    const staleness = checkProductStaleness(product, durations)
    if (staleness.stale && staleness.fileCount > 0) {
        const fallbackWork = staleness.fileCount * STALENESS_FALLBACK_SECONDS_PER_FILE
        if (fallbackWork > shape.work) {
            // The tests the map does record are still measurements, and a heavy one
            // holds a shard whatever the coverage. Keep those and treat only the
            // guessed remainder as light, at one file's worth per test.
            const recordedHeavyWork = shape.work - shape.lightWork
            return {
                work: fallbackWork,
                maxTest: Math.max(shape.maxTest, STALENESS_FALLBACK_SECONDS_PER_FILE),
                heavyCount: shape.heavyCount,
                lightWork: Math.max(fallbackWork - recordedHeavyWork, 0),
                maxLight: Math.max(shape.maxLight, STALENESS_FALLBACK_SECONDS_PER_FILE),
                testCount: Math.max(shape.testCount, staleness.fileCount),
                staleUnionWork: shape.work,
                staleness,
            }
        }
    }
    return { ...shape, staleUnionWork: null, staleness: null }
}

function productEffectiveCost(product, durations, productsScaled = false) {
    const { work } = resolveProductSizing(product, durations, productsScaled)
    return work * PRODUCT_BUCKET_SAFETY_FACTOR + PRODUCT_PER_PRODUCT_OVERHEAD_SECONDS
}

// First-fit-decreasing bin packing into TARGET-sized jobs. Sorts products by
// effective cost descending so the largest products land first and small ones
// fill the gaps. Each job caps at the wall target minus the base overhead it
// pays once, so the effective costs only compete for the remaining budget.
// `seedJobs` are jobs that already hold work — a split product's last shard —
// and they sit first so their leftover budget is used before a new runner is
// started. A seed carries its own base overhead, which is a large product's
// session cost rather than the packed-bucket base.
function packProducts(products, durations, productsScaled = false, seedJobs = []) {
    const items = products
        .map((product) => ({ product, cost: productEffectiveCost(product, durations, productsScaled) }))
        .sort((a, b) => b.cost - a.cost)

    const buckets = [...seedJobs]
    for (const { product, cost } of items) {
        let placed = false
        for (const bucket of buckets) {
            if (bucket.cost + cost <= TARGET_WALL_SECONDS - bucket.baseOverhead) {
                bucket.products.push(product)
                bucket.cost += cost
                placed = true
                break
            }
        }
        if (!placed) {
            buckets.push({
                label: null,
                legs: [],
                products: [product],
                cost,
                baseOverhead: PRODUCT_JOB_BASE_OVERHEAD_SECONDS,
            })
        }
    }
    return buckets
}

// Path filters matching the Django workflow pytest invocations. A segment that
// drifts from its pytest targets sizes shards for a run that never happens, so
// turbo-discover.test.js asserts these against ci-backend.yml itself.
// Core: posthog/ + ee/ minus the paths the Core invocation --ignore's
// CorePOE: the POE-off safeguard allowlist, a subset of Core's pool run under the legacy joined mode
// Temporal: posthog/temporal + the product temporal/emission suites it runs alongside
const DJANGO_SEGMENTS = {
    Core: {
        include: ['posthog/', 'ee/'],
        exclude: ['posthog/temporal/', 'posthog/dags/', 'common/hogvm/python/test/', 'posthog/test/repo_invariants/'],
    },
    CorePOE: {
        // Keep in sync with the person-on-events pytest targets in
        // ci-backend.yml's "Run Core tests" step.
        include: ['posthog/clickhouse/', 'ee/clickhouse/'],
        exclude: [
            'posthog/temporal/',
            'posthog/dags/',
            'common/hogvm/python/test/',
            'posthog/test/repo_invariants/',
            'posthog/hogql_queries/',
            'posthog/hogql/',
        ],
    },
    // batch-exports, tasks, product-analytics and subscriptions used to run their
    // temporal suites here. They now run them in their own product jobs, which cost
    // no extra infrastructure because every shard already starts the temporal
    // profile. signals/emission is listed because select-tests routes it here;
    // leaving it out under-counted the segment.
    Temporal: {
        include: ['posthog/temporal/', 'products/signals/backend/emission/'],
        exclude: [],
    },
}

// ranNodeIds, when given, restricts the sum to node ids a real run recorded.
// The union keeps entries for tests another segment ran, so the prefix rules
// alone over-count a segment by more than dead entries do.
function getSegmentDuration(segment, durations, ranNodeIds = null) {
    if (!durations) {return 0}
    const { include, exclude } = DJANGO_SEGMENTS[segment]
    let total = 0
    for (const [test, dur] of Object.entries(durations)) {
        if (!include.some((p) => test.startsWith(p))) {continue}
        if (exclude.some((p) => test.startsWith(p))) {continue}
        if (ranNodeIds && !ranNodeIds.has(test)) {continue}
        total += dur
    }
    return total
}

// --- events_json leg ---
// The listed paths run a second time with CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=true, as
// Core-style rows of the Django matrix. The file's header says what belongs in it.
const JSON_TARGETS_FILE = '.github/new-events-schema-targets.txt'

// The listed paths without comments, blank lines, or trailing slashes. A checkout that has
// no list yields no paths, and the leg then runs nothing.
function loadJsonTargets(file = JSON_TARGETS_FILE) {
    let text
    try {
        text = fs.readFileSync(file, 'utf-8')
    } catch {
        console.error(`::warning::${file} is missing, so the events_json leg runs no tests`)
        return []
    }
    return text
        .split('\n')
        .map((line) => line.replace(/#.*/, '').trim().replace(/\/+$/, ''))
        .filter(Boolean)
}

function isUnderPath(file, target) {
    return file === target || file.startsWith(`${target}/`)
}

// Recorded seconds of every node id under the given files and directories.
function pathsDuration(paths, durations) {
    if (!durations) {return 0}
    let total = 0
    for (const [test, dur] of Object.entries(durations)) {
        const file = test.split('::')[0]
        if (paths.some((target) => isUnderPath(file, target))) {
            total += dur
        }
    }
    return total
}

// Fallback shard counts used when .test_durations is missing.
const DJANGO_FALLBACK_SHARDS = { Core: 38, CorePOE: 7, Temporal: 7, JsonTargets: 5 }

// A shard's wall is overhead + work/shards. Sizing solves that for the shared
// TARGET_WALL_SECONDS: each shard carries (target - overhead) of work, so
// shards = ceil(work / (target - overhead)) and every shard in every lane lands
// near the same, predictable duration. Ceil, so the target is a ceiling, not an
// average.
//
// The floor on the work budget covers a pathological overhead at or above the
// target: the budget stops at half the overhead instead of going to zero or
// negative, so the shard count stays bounded.
//
// minShards: full runs keep the DJANGO_MIN_SHARDS floor, but a narrowed
// (test-selection) run may legitimately fit one shard.
function calculateShards(totalWorkSeconds, overheadSeconds, minShards = DJANGO_MIN_SHARDS) {
    // The floor stops an overhead near the target from exploding the shard
    // count. It sits at half the overhead: a floor at the full overhead pinned
    // split product shards at twice their overhead, above any target below it.
    const budget = Math.max(TARGET_WALL_SECONDS - overheadSeconds, overheadSeconds / 2, 1)
    const shards = Math.ceil(totalWorkSeconds / budget)
    return Math.max(minShards, Math.min(DJANGO_MAX_SHARDS, shards))
}

// Shards for one product. Sizing a split by work/n sizes the MEAN shard, but the
// run's wall is the MAX shard, and pytest-split cuts between tests rather than
// inside one, so size the worst chunk instead.
//
// Split the suite at half the budget. Two tests above that cannot share a shard
// at all, so each takes one and they set a floor no packing goes below. What is
// left is at most half a budget per test, so a contiguous chunk of it runs at
// most one such test past its mean, giving lightWork/n + maxLight <= budget and
// so n = ceil(lightWork / (budget - maxLight)). That denominator is at least
// half the budget, so it cannot collapse.
//
// The cuts are contiguous, so a heavy test sitting between light ones divides
// the light run rather than lifting out of it. H heavy tests leave at most H + 1
// light runs, and each run rounds up on its own, so the light side can cost H
// shards beyond its own bound. Charge that whenever any light work exists.
//
// That charge assumes a fragmentation the suite may not have, so cap the count
// at the number of tests. Past it a shard is guaranteed to collect nothing
// (pytest exit 5) and spends a runner without shortening the critical path.
//
// Reading the distribution rather than a fitted ratio ties the sizing to the
// map: a suite of heavy tests gets the shards they force, an evenly grained one
// gets none it does not need, and no constant carries a past map's error.
//
// A product whose whole suite fits one shard is not split, and the bound does
// not apply to it -- an unsplit chunk is the work itself, with nothing on top.
function productSplitShards(shape) {
    const budget = productShardBudget()
    const { work = 0, heavyCount = 0, lightWork = 0, maxLight = 0, testCount = Infinity } = shape ?? {}
    if (work <= budget) {
        return 1
    }
    const lightShards = lightWork > 0 ? Math.ceil(lightWork / (budget - maxLight)) : 0
    const fragmentation = lightWork > 0 ? heavyCount : 0
    const wanted = Math.min(heavyCount + lightShards + fragmentation, testCount)
    // The two-shard floor cannot outrank the test count: a product holding one
    // test that overruns the budget still gets one job, because the second would
    // collect nothing and splitting cannot shorten the first.
    return Math.max(Math.min(2, testCount), Math.min(DJANGO_MAX_SHARDS, wanted))
}

// Selector segment key -> Django matrix segment name.
const MATRIX_NAME_BY_SEGMENT = { core: 'Core', poe: 'CorePOE', temporal: 'Temporal' }

// Shards per segment for a narrowed run: the full matrix's per-shard budget applied to
// the selected tests' recorded seconds, so a wide selection spreads over several jobs
// instead of running to the job timeout in one. Sizing from the selection's own seconds
// keeps a skewed selection honest — picking the heavy half of a segment costs more
// shards than picking the light half. The floor is 1 rather than DJANGO_MIN_SHARDS: a
// narrow selection should stay a single job. Anything missing degrades to 1.
function selectedShards(selection) {
    const seconds = selection?.durations?.selected_seconds_by_segment ?? {}
    const shards = {}
    for (const [segment, matrixName] of Object.entries(MATRIX_NAME_BY_SEGMENT)) {
        const overhead = DJANGO_OVERHEAD_SECONDS_BY_SEGMENT[matrixName]
        shards[segment] = calculateShards(Number(seconds[segment]) || 0, overhead, 1)
    }
    return shards
}

// Counts the telemetry reports, whether or not the selection was used. Null throughout
// when the selector produced nothing to read.
function selectionMetrics(selection) {
    return {
        changed_file_count: selection?.changed_file_count ?? null,
        selected_test_count: selection?.combined?.count ?? null,
        full_run_reasons_count: selection ? (selection.ast?.full_run_reasons ?? []).length : null,
        selected_test_seconds: selection?.durations?.selected_seconds ?? null,
        skipped_test_seconds: selection?.durations?.skipped_seconds ?? null,
        selected_django_seconds: selection?.durations?.selected_django_seconds ?? null,
        django_baseline_seconds: selection?.durations?.narrowable_baseline_seconds ?? null,
        selected_product_seconds: selection?.durations?.selected_product_seconds ?? null,
    }
}

// What a run with nothing selected hands each matrix leg.
function emptySegments() {
    return {
        core_files: '',
        poe_files: '',
        temporal_files: '',
        compat_files: '',
        run_poe: false,
        run_temporal: false,
        segment_shards: null,
    }
}

// An untrusted selection runs the full matrices on a ready PR and skips them on a draft,
// which is the pre-selection draft behavior: a draft has a later ready run to defer to,
// and skipping is the cheaper of the two mistakes.
function fallbackSelection(fallbackMode, reason, selection) {
    console.error(`Backend test selection not used (${reason}) — Django matrix mode=${fallbackMode}`)
    return {
        mode: fallbackMode,
        narrowed: false,
        skip_reason: reason,
        waived_full_run_reason: '',
        ...emptySegments(),
        ...selectionMetrics(selection),
    }
}

// Whether every legacy edit in the diff is Dagster Python under posthog/dags/. ci-dagster.yml runs
// the tests there, and the selector assigns them to no Django segment. No module that Django loads
// imports posthog.dags, because its __init__.py calls django.setup() again, so a Django test reaches
// Dagster code only through its own import, which the selector follows. That makes an empty Django
// selection correct for such a diff. A deleted file has no imports left to follow, so it does not
// qualify. Products and Markdown are not legacy edits, so they may sit beside the Dagster files.
// The core Markdown that Django reads at runtime is the exception.
function isDagsterOnlyLegacyEdit(changedFiles, fileExists) {
    if (!Array.isArray(changedFiles)) {
        return false
    }
    const isDagsterPython = (file) => file.startsWith('posthog/dags/') && file.endsWith('.py')
    const isDocumentation = (file) => /\.mdx?$/.test(file) && !CORE_MARKDOWN_READ_AT_RUNTIME.includes(file)
    const dagsterFiles = changedFiles.filter(isDagsterPython)
    return (
        dagsterFiles.length > 0 &&
        dagsterFiles.every((file) => fileExists(file)) &&
        changedFiles.every((file) => isDagsterPython(file) || file.startsWith('products/') || isDocumentation(file))
    )
}

// The runLegacyReason values of a diff that edited products only. A schema or lib change
// reaches core directly, so the events_json leg keeps the whole list for those.
const PRODUCT_CASCADE_REASONS = new Set(['non_isolated_product', 'contract_cascade'])

// Which Django tests this run should execute, and whether the product matrix may narrow.
// Pure: every input is an argument, so each branch is unit-tested rather than inferred
// from a workflow run.
//   applies        this run selects at all (a PR, off the merge queue, no force label)
//   disabled       the DISABLE_BACKEND_TEST_SELECTION kill switch
//   draft          fall back by skipping rather than by running everything
//   legacyChanged  the paths filter saw an edit under posthog/ or ee/
//   dagsterOnlyLegacyEdit  every legacy edit is Dagster Python, see isDagsterOnlyLegacyEdit
//   runLegacy      whether the Django suite runs, and why
//   productCascadePhase         see productCascadePhase
//   trustedProductCascadePhase  the highest phase whose selection is used
//   selection      the selector's parsed output, null when it did not produce one
//   fullRunAlreadyPassed  a full run passed on an earlier head of this ready PR, see
//                  backend-full-run-state.js
function decideSelection({
    applies,
    disabled,
    draft,
    legacyChanged,
    dagsterOnlyLegacyEdit,
    runLegacy,
    runLegacyReason,
    productCascadePhase = null,
    trustedProductCascadePhase = TRUSTED_PRODUCT_CASCADE_PHASE,
    selection,
    fullRunAlreadyPassed = false,
}) {
    if (!applies || runLegacy === false) {
        // Nothing to narrow: either the event never selects, or the Django suite is
        // skipped outright. An empty mode leaves every consumer on its own default.
        return {
            mode: '',
            narrowed: null,
            skip_reason: '',
            waived_full_run_reason: '',
            ...emptySegments(),
            ...selectionMetrics(null),
        }
    }
    const fallbackMode = draft ? 'skip' : 'full'
    if (disabled) {
        // Its own reason string, so flipping the kill switch during an incident stays
        // distinguishable from a genuine cascade in the selection telemetry.
        return fallbackSelection(fallbackMode, 'disabled', selection)
    }
    // Once a full run passed on this PR, the full matrices already covered what the trust
    // rules and the selector's full-run patterns guard against, and the merge queue runs
    // them again before anything lands. A missing selection, a schema or lib cascade, and
    // an empty selection stay full: there the subset is absent, or blind to what changed.
    const waivesFullRun = fullRunAlreadyPassed && !draft
    let waivedFullRunReason = ''
    if (
        runLegacy &&
        runLegacyReason !== 'legacy_changed' &&
        !isTrustedProductCascade(runLegacyReason, productCascadePhase, trustedProductCascadePhase)
    ) {
        // Legacy impact was inferred from a product, contract, or schema change rather
        // than seen as a direct edit. The diff-based selector cannot see that cascade, so
        // its subset would be incomplete. A direct legacy edit is the selector's home
        // turf and is deliberately trusted — its own FULL_RUN_PATTERNS decide when a
        // legacy change is too broad to narrow.
        // A product cascade with no selector subset to fall back to stays full.
        if (!(waivesFullRun && PRODUCT_CASCADE_REASONS.has(runLegacyReason) && selection)) {
            return fallbackSelection(fallbackMode, 'untrusted', selection)
        }
        waivedFullRunReason = 'untrusted'
    }
    if (!selection) {
        return fallbackSelection(fallbackMode, 'selector_error', selection)
    }
    if (PRODUCT_CASCADE_REASONS.has(runLegacyReason) && selection.snob?.status !== 'ok') {
        // A product cascade has no legacy edit for the empty_selection guard below to catch,
        // so only the import graph shows which core tests reach the product. A failed Snob
        // run still exits cleanly with the AST-only subset, which can be no test at all.
        return fallbackSelection(fallbackMode, 'selector_error', selection)
    }
    const fullRunReasons = selection.ast?.full_run_reasons ?? []
    if (fullRunReasons.length > 0) {
        console.error(`Selector requested a full run:\n  ${fullRunReasons.join('\n  ')}`)
        if (!waivesFullRun) {
            return fallbackSelection(fallbackMode, 'full_run_requested', selection)
        }
        waivedFullRunReason = waivedFullRunReason || 'full_run_requested'
    }
    if (!(Number(selection.durations?.total_seconds) > 0)) {
        return fallbackSelection(fallbackMode, 'no_durations', selection)
    }
    const segments = selection.combined?.segments ?? {}
    const core = segments.core ?? []
    const poe = segments.poe ?? []
    const temporal = segments.temporal ?? []
    const compat = segments.compat ?? []
    // The Dagster exemption trusts the import graph. A failed Snob run still exits cleanly, with
    // segments that the graph never filled, so it cannot claim the exemption.
    const dagsterExempt = dagsterOnlyLegacyEdit && selection.snob?.status === 'ok'
    if (legacyChanged && !dagsterExempt && core.length === 0 && temporal.length === 0) {
        // A diff that touched legacy code but selected no Django test at all means the
        // selector had no rule for it, not that there is nothing to run — a non-Python
        // legacy file (C++ parser sources, a JSON config) reaches no import edge.
        // Narrowing to zero would silently gate on nothing. FULL_RUN_PATTERNS covers the
        // known cases; this catches the ones added to the `legacy` paths filter and
        // forgotten there. Products-only diffs legitimately select nothing and are not legacy.
        // A diff whose legacy edits are all Dagster Python also legitimately selects nothing.
        return fallbackSelection(fallbackMode, 'empty_selection', selection)
    }
    console.error(`Selected: ${core.length} core, ${poe.length} POE-eligible, ${temporal.length} temporal, ${compat.length} compat`)
    if (waivedFullRunReason) {
        console.error(`A full run already passed on this PR, so the ${waivedFullRunReason} fallback is waived`)
    }
    return {
        mode: 'selected',
        narrowed: true,
        skip_reason: '',
        waived_full_run_reason: waivedFullRunReason,
        core_files: core.join(' '),
        poe_files: poe.join(' '),
        temporal_files: temporal.join(' '),
        compat_files: compat.join(' '),
        run_poe: poe.length > 0,
        run_temporal: temporal.length > 0,
        segment_shards: selectedShards(selection),
        ...selectionMetrics(selection),
    }
}

// The highest product cascade phase whose selection gates a ready PR. A cascade in a higher
// phase still runs the full matrices, and its telemetry reports what the selection would
// have run (would_trust_phase, shadow_*). See productCascadePhase for the phases.
const TRUSTED_PRODUCT_CASCADE_PHASE = 1

const PRODUCT_FRONTEND_FILE = /^products\/[^/]+\/frontend\//
const PRODUCT_MODEL_OR_MIGRATION_FILE = /^products\/[^/]+\/.*\b(models|migrations)(\/|\.py$)/

// Test modules pytest collects, and syrupy snapshots. Nothing else imports a test module.
// Any other file under a test directory can reach core by a path no import edge shows: a
// helper loaded by name (warehouse_sources' facade/testing.py loads backend/test/utils.py
// through __getattr__), or a fixture core tests read from disk (the hogql tests read
// products/logs/backend/test/test_logs.jsonnd).
function isProductTestFile(file) {
    const parts = file.split('/')
    const name = parts.at(-1) ?? ''
    if (parts.at(-2) === '__snapshots__') {
        return name.endsWith('.ambr')
    }
    return /^test_.*\.py$/.test(name) || /_test\.py$/.test(name)
}

// How far a product cascade has to be trusted for the selector's subset to replace the
// full matrices, or null when no phase covers it.
// The full matrices exist because core can reach a product's internals through edges no
// import shows: signal receivers, URL registration, Celery task names. Each phase widens
// what the selector is trusted to see past them.
//   1  every changed product file is a test module or a snapshot. Facade files are not here:
//      core imports many facades inside functions, and the selector's import graph records
//      module-level imports only, so it cannot see those callers
//   2  an isolated product's contract cascade
//   3  a non-isolated product change, while it touches no models or migrations
// A changed file outside products/ that the backend can read leaves the cascade unclassified,
// because the cascade logic cannot say what it reaches. Markdown other than a prompt, skills data,
// and frontend code, cannot.
function productCascadePhase(runLegacyReason, changedFiles) {
    if (!PRODUCT_CASCADE_REASONS.has(runLegacyReason) || !Array.isArray(changedFiles)) {
        return null
    }
    const productFiles = []
    for (const file of changedFiles) {
        const isDocumentation = /\.mdx?$/.test(file) && !isProductPromptMarkdown(file)
        if (isDocumentation || isProductSkillsData(file) || file.startsWith('frontend/') || PRODUCT_FRONTEND_FILE.test(file)) {
            continue
        }
        if (productOfFile(file) === null) {
            return null
        }
        productFiles.push(file)
    }
    if (productFiles.length > 0 && productFiles.every(isProductTestFile)) {
        return 1
    }
    if (runLegacyReason === 'contract_cascade') {
        return 2
    }
    return productFiles.some((file) => PRODUCT_MODEL_OR_MIGRATION_FILE.test(file)) ? null : 3
}

// A product cascade in a trusted phase changed nothing core reaches past an import, so the
// selector's subset covers it like a direct legacy edit.
function isTrustedProductCascade(runLegacyReason, phase, trustedPhase) {
    return PRODUCT_CASCADE_REASONS.has(runLegacyReason) && phase !== null && phase <= trustedPhase
}

// decideSelection, plus what an untrusted product cascade would have run had its phase been
// trusted. The shadow fields only reach telemetry, so a phase can be measured before it gates.
function decideSelectionWithShadow(args) {
    const decision = decideSelection(args)
    const phase = args.productCascadePhase ?? null
    const shadowFields = { would_trust_phase: phase, shadow_mode: '', shadow_skip_reason: '', shadow_selection_size: null }
    if (phase === null || decision.skip_reason !== 'untrusted') {
        return { ...decision, ...shadowFields }
    }
    console.error(`Shadow selection, had product cascade phase ${phase} been trusted:`)
    const shadow = decideSelection({ ...args, trustedProductCascadePhase: phase })
    const djangoFiles = new Set(`${shadow.core_files} ${shadow.temporal_files}`.split(' ').filter(Boolean))
    return {
        ...decision,
        ...shadowFields,
        shadow_mode: shadow.mode,
        shadow_skip_reason: shadow.skip_reason,
        shadow_selection_size: shadow.mode === 'selected' ? djangoFiles.size : null,
    }
}

function isUnderProduct(target, products) {
    return products.some((product) => target.startsWith(productPrefix(product)))
}

// The events_json paths a full run takes: the whole list, less the paths of products that
// SKIP_PRODUCT_TESTS or the quarantine file dropped from the product matrix.
function fullRunJsonTargets(targets, skippedProducts) {
    return targets.filter((target) => !isUnderProduct(target, skippedProducts))
}

// Which events_json paths this run executes. The leg follows the legacy tests. Null means
// the whole list at the full-run shard count. An array is the list to run, and an empty
// one means the leg does not run.
//   mode             the Django selection mode: 'selected', 'full', 'skip', or '' when this
//                    run does not select
//   runLegacy        whether the Django suite runs. When it does not, the leg still runs the
//                    paths of the products in the product matrix, because their own jobs
//                    read the legacy table only.
//   selectedTests    every test file the selector picked, product tests included
//   products         the product matrix after narrowing
//   skippedProducts  products that SKIP_PRODUCT_TESTS or the quarantine file dropped
//   draft            the PR is a draft. Only read in selected mode, the one mode that the
//                    merge queue's draft trunk-merge/** PR never reaches.
//   doubled          retain only paths the schema copies do not cover
//   skipReason       why the selection fell back, from decideSelection
//   runLegacyReason  why the Django suite runs
//   diffProducts     the products the diff reached before a cascade widened the matrix to
//                    all products, or null when that set is unknown
function decideJsonTargets({
    targets,
    mode,
    runLegacy,
    selectedTests,
    products,
    skippedProducts = [],
    draft = false,
    doubled = false,
    skipReason = '',
    runLegacyReason = '',
    diffProducts = null,
}) {
    if (doubled) {
        // The label asks for the widest events_json coverage, so a product cascade does not narrow it.
        const paths = decideJsonTargets({ targets, mode, runLegacy, selectedTests, products, skippedProducts, draft })
        // Dagster tests are excluded from the doubled Django suites and have no product job.
        return (paths ?? targets).filter(
            (target) =>
                !isUnderProduct(target, products) &&
                !Object.values(DJANGO_SEGMENTS).some(
                    (segment) =>
                        segment.include.some((path) => isUnderPath(target, path.replace(/\/$/, ''))) &&
                        !segment.exclude.some((path) => isUnderPath(target, path.replace(/\/$/, '')))
                )
        )
    }
    if (mode === 'skip') {
        return []
    }
    const productPaths = targets.filter((target) => isUnderProduct(target, products))
    if (!runLegacy) {
        return productPaths
    }
    if (mode !== 'selected') {
        const kept = fullRunJsonTargets(targets, skippedProducts)
        if (mode === 'full' && skipReason === 'untrusted' && diffProducts !== null && PRODUCT_CASCADE_REASONS.has(runLegacyReason)) {
            // A product-only diff runs the whole Django suite because core can import the
            // product's internals, and no selector can see that edge. The events_json leg
            // then keeps the paths of the products the diff reached and leaves the legacy
            // paths to the merge queue, which runs the whole list before anything lands.
            return kept.filter((target) => isUnderProduct(target, diffProducts))
        }
        return kept.length === targets.length ? null : kept
    }
    // Product test files come in through productPaths instead, so that the leg tests the
    // same products as the product matrix. A draft runs no product tests, so it takes none.
    const legacyPaths = selectedTests.filter(
        (file) => !file.startsWith(PRODUCTS_DIR) && targets.some((target) => isUnderPath(file, target))
    )
    return [...new Set([...legacyPaths, ...(draft ? [] : productPaths)])].sort()
}

// Shards for a narrowed events_json leg: the full-run budget over the chosen paths' recorded
// seconds, floored at one like a selected Django segment.
function narrowedJsonTargetsShards(paths, durations) {
    if (paths.length === 0) {
        return 0
    }
    // Without durations the work reads as zero, which would size the list to one shard.
    if (!durations) {
        return DJANGO_FALLBACK_SHARDS.JsonTargets
    }
    return calculateShards(pathsDuration(paths, durations), DJANGO_OVERHEAD_SECONDS_BY_SEGMENT.JsonTargets, 1)
}

// The run identity the selection telemetry event carries, from the runner's own env.
function runContext() {
    let pullRequest = null
    try {
        pullRequest = JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH, 'utf-8')).pull_request ?? null
    } catch {
        // Not a GitHub run, or no event payload: the fields stay null.
    }
    return {
        event_type: process.env.GITHUB_EVENT_NAME ?? null,
        branch: process.env.GITHUB_HEAD_REF || process.env.GITHUB_REF_NAME || null,
        sha: process.env.GITHUB_SHA ?? null,
        pr_number: pullRequest?.number ?? null,
        pr_draft: pullRequest?.draft ?? null,
        merge_queue: (process.env.GITHUB_HEAD_REF ?? '').startsWith('trunk-merge/'),
        run_id: process.env.GITHUB_RUN_ID ?? null,
    }
}

function sizeDjangoSegment(segment, duration, durations, source) {
    const overhead = DJANGO_OVERHEAD_SECONDS_BY_SEGMENT[segment]
    const shards = durations ? calculateShards(duration, overhead) : DJANGO_FALLBACK_SHARDS[segment]
    const wall = overhead + duration / shards
    console.error(
        `  Django ${segment}: ${(duration / 60).toFixed(1)} min total, ${shards} shards (${durations ? source : 'fallback'}), ~${(wall / 60).toFixed(1)} min est. wall`
    )
    return { duration_seconds: duration, shards, estimated_wall_seconds: wall }
}

function buildDjangoShards(durations, ranNodeIds = {}, jsonTargets = []) {
    const result = {}
    for (const [segment] of Object.entries(DJANGO_SEGMENTS)) {
        const ran = ranNodeIds[segment] || null
        const duration = getSegmentDuration(segment, durations, ran)
        result[segment] = sizeDjangoSegment(segment, duration, durations, ran ? 'auto, junit-scoped' : 'auto, union')
    }
    // No per-segment file records what the events_json leg ran, so it sizes from the union.
    result.JsonTargets = sizeDjangoSegment('JsonTargets', pathsDuration(jsonTargets, durations), durations, 'auto, union')
    return result
}

// The pytest arguments of every product leg, run from the product's folder. They are the
// part every backend:test script shared, with the whole folder as the target, so
// products/conftest.py decides which subtrees a product run skips.
// tools/hogli-commands/hogli_commands/test_runner.py holds the same list for
// `hogli test products/<x>`, so a change here needs the same change there.
const PRODUCT_PYTEST_ARGV = Object.freeze(['-c', '../../pytest.ini', '--rootdir', '../..', '-v', '--tb=short', '.'])

// product -> its folder, from the backend:test task list. The task list is where the
// package lives, so the folder never comes from the product name.
function getProductDirectories(testTasks) {
    return new Map(
        testTasks.filter((t) => isProductPackage(t.package)).map((t) => [packageToProduct(t.package), t.directory])
    )
}

// One pytest run of one product: the CI loop runs `pytest <argv> <shard.argv>` from cwd.
// The split flags stay out of argv because the quarantine rerun reuses argv unsplit.
function productLeg(product, productDirs, shard = null) {
    const cwd = productDirs.get(product)
    if (!cwd) {
        throw new Error(`product '${product}' has no directory in the backend:test task list`)
    }
    const label = shard ? `${product} [shard ${shard.group}/${shard.splits}]` : product
    return { product, label, cwd, argv: [...PRODUCT_PYTEST_ARGV], shard }
}

// optimal_chunks (PostHog pytest-split fork) makes the same contiguous,
// order-preserving cuts as duration_based_chunks but balances them
// optimally. The greedy rule in duration_based_chunks lets every shard
// overrun the per-shard average, which on skewed suites starves trailing
// shards down to zero tests (pytest exit 5, "no tests collected").
// File granularity keeps that balance but skips the other shards' test files
// before pytest imports them, so a shard collects only its own share.
function productShard(group, splits) {
    return {
        group,
        splits,
        argv: [
            '--splits',
            String(splits),
            '--group',
            String(group),
            '--splitting-algorithm',
            'optimal_chunks',
            '--split-granularity',
            'file',
        ],
    }
}

// Refuses a matrix the CI loop would run wrong without noticing, so the discover job
// fails loudly instead: a product that never runs, two legs writing one report, a split
// product missing a shard, a leg with no pytest arguments, or a working directory outside
// products/.
function checkMatrix(matrix, products, fileExists = fs.existsSync) {
    const legsByProduct = new Map()
    for (const entry of matrix) {
        const seen = new Set()
        for (const leg of entry.legs) {
            // Two legs of one product in one job write the same products/<dir>/junit-product.xml.
            if (seen.has(leg.product)) {
                throw new Error(`matrix entry '${entry.group}' holds product '${leg.product}' twice`)
            }
            seen.add(leg.product)
            if (!/^products\/[a-z0-9_]+$/.test(leg.cwd) || !fileExists(path.join(leg.cwd, 'package.json'))) {
                throw new Error(`leg of '${leg.product}' runs from '${leg.cwd}', which is not a product folder`)
            }
            if (!Array.isArray(leg.argv) || leg.argv.length === 0) {
                throw new Error(`leg of '${leg.product}' has no pytest arguments`)
            }
            // A shard without its split flags runs the whole product, once per shard.
            if (leg.shard !== null && (!Array.isArray(leg.shard.argv) || leg.shard.argv.length === 0)) {
                throw new Error(`shard leg of '${leg.product}' has no split flags`)
            }
            if (!legsByProduct.has(leg.product)) {
                legsByProduct.set(leg.product, [])
            }
            legsByProduct.get(leg.product).push(leg)
        }
    }
    for (const product of products) {
        const legs = legsByProduct.get(product) ?? []
        if (legs.length === 0) {
            throw new Error(`product '${product}' has no leg in the matrix`)
        }
        if (legs.length === 1 && legs[0].shard === null) {
            continue
        }
        const splits = legs[0].shard?.splits
        const shardError = `split product '${product}' does not run shards 1..${splits} exactly once`
        if (legs.some((leg) => leg.shard === null || leg.shard.splits !== splits)) {
            throw new Error(shardError)
        }
        const groups = legs.map((leg) => leg.shard.group).sort((a, b) => a - b)
        if (groups.length !== splits || groups.some((group, i) => group !== i + 1)) {
            throw new Error(shardError)
        }
    }
}

function buildMatrix(products, durations, productsScaled, productDirs) {
    const matrix = []
    const packable = []
    const fillableJobs = []

    // Split a product across multiple shards with the same rule Django uses:
    // enough shards that each lands at the shared wall target. Unlike packing,
    // the split carries no safety factor -- productSplitShards derives its own
    // headroom from the product's longest test instead. That leaves it trusting
    // the recorded sum, which holds only while the map carries
    // PRODUCTS_SCALED_MARKER: call-only durations undercount a fixture-heavy
    // suite several-fold, and sizing an unscaled sum under-shards it.
    for (const product of products) {
        const sizing = resolveProductSizing(product, durations, productsScaled)
        const { work, maxTest, staleUnionWork, staleness } = sizing
        if (staleUnionWork !== null) {
            console.error(
                `  ${product}: .test_durations stale, ${staleness.coveredCount}/${staleness.fileCount} test files covered ` +
                `(${(staleness.coverage * 100).toFixed(0)}%). Using fallback estimate: ${(work / 60).toFixed(1)} min (was ${(staleUnionWork / 60).toFixed(1)} min)`
            )
            console.error(
                `::warning title=Stale .test_durations::Product '${product}' has only ${staleness.coveredCount}/${staleness.fileCount} ` +
                `test files covered in .test_durations. Duration estimates are unreliable, using fallback sharding.`
            )
        }

        const shards = productSplitShards(sizing)
        if (shards > 1) {
            console.error(`  ${product}: ${(work / 60).toFixed(1)} min work → split across ${shards} shards`)
            const shardCost = work / shards + maxTest
            for (let i = 1; i <= shards; i++) {
                const leg = productLeg(product, productDirs, productShard(i, shards))
                // work/shards + maxTest bounds every shard, whichever one
                // optimal_chunks leaves lightest, so one shard can be offered to the
                // packer without knowing which. Do not tighten this to work/shards:
                // the bound is what keeps a filled shard inside the job budget.
                if (i === shards && !DEDICATED_BUCKET_PRODUCTS.has(product)) {
                    fillableJobs.push({
                        label: `${product} (${i}/${shards})`,
                        legs: [leg],
                        products: [],
                        cost: shardCost,
                        baseOverhead: PRODUCT_JOB_OVERHEAD_SECONDS,
                    })
                } else {
                    matrix.push({ group: `${product} (${i}/${shards})`, legs: [leg] })
                }
            }
        } else if (DEDICATED_BUCKET_PRODUCTS.has(product)) {
            console.error(`  ${product}: ${(work / 60).toFixed(1)} min work → dedicated job (never shared)`)
            matrix.push({ group: product, legs: [productLeg(product, productDirs)] })
        } else {
            packable.push(product)
        }
    }

    for (const bucket of packProducts(packable, durations, productsScaled, fillableJobs)) {
        const group = [bucket.label, ...bucket.products].filter(Boolean).join(', ')
        console.error(`  job (${(bucket.cost / 60).toFixed(1)} min effective): ${group}`)
        // One leg per product, so a failing product does not stop the ones after it.
        const legs = [...bucket.legs, ...bucket.products.map((p) => productLeg(p, productDirs))]
        matrix.push({ group, legs })
    }

    return matrix
}

// Exported for unit tests.
module.exports = {
    runContext,
    narrowedProducts,
    decideSelection,
    decideSelectionWithShadow,
    productCascadePhase,
    isDagsterOnlyLegacyEdit,
    decideJsonTargets,
    loadJsonTargets,
    selectedShards,
    calculateShards,
    pruneDeadDurations,
    getSegmentDuration,
    getProductDuration,
    resolveProductSizing,
    buildMatrix,
    checkMatrix,
    getProductDirectories,
    PRODUCT_PYTEST_ARGV,
    PRODUCT_JOB_OVERHEAD_SECONDS,
    PRODUCT_BUCKET_SAFETY_FACTOR,
    productSplitShards,
    getProductShape,
    PRODUCTS_SCALED_MARKER,
    TARGET_WALL_SECONDS,
    DJANGO_OVERHEAD_SECONDS_BY_SEGMENT,
    DJANGO_FALLBACK_SHARDS,
    narrowedJsonTargetsShards,
    DJANGO_SEGMENTS,
    parseWatchedAnswer,
    closeWatchedSets,
    productsReachedByFiles,
    loadWatchedSets,
    watchedPolicyChanges,
    productsWithWatchedChanges,
    decideProductChange,
    listChangedFiles,
    deletedProductPythonFiles,
    testlessProducts,
    collectTestFiles,
    checkProductStaleness,
    productPrefix,
    productEffectiveCost,
    STALENESS_COVERAGE_THRESHOLD,
    STALENESS_FALLBACK_SECONDS_PER_FILE,
    productGraphFromImportMap,
    loadImportGraph,
    importDependents,
    contractCascadeIsDirect,
    getAffectedLibPackages,
    libImportName,
    productsImportingModule,
    coreFilesImportingModule,
    productsWithUndeclaredInputChanges,
}

// --- Main ---
if (require.main === module) {

const legacyChanged = process.env.LEGACY_CHANGED === 'true'
const schemaChanged = process.env.SCHEMA_CHANGED === 'true'
const selection = loadSelection(process.env.SELECTION_JSON)

let allTestTasks, affectedTestTasks
try {
    allTestTasks = parseTurboTasks(runTurbo(['run', 'backend:test', '--dry-run=json']))
} catch (e) {
    console.error(`turbo discovery failed: ${e.message}`)
    if (e.stderr) {
        console.error(e.stderr.toString().slice(0, 1000))
    }
    process.exit(1)
}
console.error(`Turbo affected base: ${process.env.TURBO_SCM_BASE || '(default)'}`)
console.error(`Turbo affected head: ${process.env.TURBO_SCM_HEAD || '(default)'}`)
if (!legacyChanged) {
    affectedTestTasks = queryAffectedTasks('backend:test')
    if (affectedTestTasks === null) {
        console.error('turbo discovery failed')
        process.exit(1)
    }
} else if (process.env.SELECTION_JSON) {
    // A legacy diff with a backend test selection still asks which products changed:
    // that set seeds the narrowed product matrix. A failed query only disables it.
    affectedTestTasks = queryAffectedTasks('backend:test')
}
const allProducts = getAllProducts(allTestTasks)
const allProductSet = new Set(allProducts)

// The diff's files, and the ones the head tree no longer has. Null without a base: then
// every affected isolated product counts as having changed a watched file.
let changedFiles = null
let deletedFiles = new Set()
if (process.env.TURBO_SCM_BASE) {
    try {
        changedFiles = listChangedFiles(process.env.TURBO_SCM_BASE, process.env.TURBO_SCM_HEAD || 'HEAD')
    } catch (e) {
        console.error(`changed-file listing failed: ${e.message}`)
        process.exit(1)
    }
    deletedFiles = new Set(changedFiles.filter((file) => !fs.existsSync(file)))
}

let products
let runLegacy
// Why runLegacy was set, so ci-backend's test selection can tell a direct legacy edit
// (which the diff-based selector handles) from an inferred product->legacy cascade
// (which it cannot see). Empty when runLegacy is false.
let runLegacyReason = ''
// On a legacy diff the full product matrix is the fallback. Given a backend test
// selection, the matrix narrows to these products plus the ones the selector reached
// through the import graph. Null when that narrowing is not safe.
let mustRunProducts = null
// The products a product-only diff reached, kept apart from a matrix that a cascade widened
// to all products. Null when a change reaches core directly or the reach is unknown.
let diffProducts = null
// 'direct' or 'transitive' when a contract change cascaded to dependents, else empty.
let dependentCascade = ''

if (legacyChanged) {
    console.error('Legacy code changed — testing all products')
    products = allProducts
    runLegacy = true
    runLegacyReason = 'legacy_changed'
    if (affectedTestTasks) {
        mustRunProducts = legacyMustRunProducts(affectedTestTasks, allProductSet, schemaChanged)
    }
} else {
    const affectedProducts = getAffectedTaskProducts(affectedTestTasks)
    console.error(`Affected products: ${JSON.stringify(affectedProducts)}`)
    logAffectedReasons('backend:test', affectedTestTasks)

    // Hoglint runs only when a product changed, or below when a lib change reaches one.
    const watched =
        affectedProducts.length > 0 || productsReachedByFiles(changedFiles, allProducts).length > 0 ? loadWatchedSets() : null
    if (watched !== null) {
        const isolated = [...watched.isolated].map(moduleToProduct).sort()
        console.error(`Isolated products (hoglint watched, ${watched.status}): ${JSON.stringify(isolated)}`)
    }
    const decision = decideProductChange({
        affectedProducts,
        allProducts,
        watched,
        changedFiles,
        deletedFiles,
        direct: contractCascadeIsDirect({
            applies: process.env.SELECTION_APPLIES === 'true',
            disabled: process.env.SELECTION_DISABLED === 'true',
        }),
        dependentsOf: (seeds, { direct }) => importDependentProducts(seeds, allProductSet, { direct }),
    })
    products = decision.products
    runLegacy = decision.runLegacy
    runLegacyReason = decision.runLegacyReason
    diffProducts = decision.diffProducts
    dependentCascade = decision.dependentCascade

    // The scan only ever yields product directory names, so a lib package can never
    // reach the matrix, whose filters resolve @posthog/products-* packages.
    const affectedLibs = getAffectedLibPackages(allTestTasks, affectedTestTasks)
    if (affectedLibs.length > 0) {
        const directConsumers = new Set()
        for (const lib of affectedLibs) {
            const libModule = libImportName(lib.directory)
            const importers = productsImportingModule(libModule).filter((p) => allProductSet.has(p))
            console.error(`Lib package changed: ${lib.name} (${libModule}) — imported by ${JSON.stringify(importers)}`)
            for (const importer of importers) {
                directConsumers.add(importer)
            }
            const coreImporters = coreFilesImportingModule(libModule)
            if (coreImporters.length > 0) {
                console.error(`${libModule} is imported by core (${coreImporters.join(', ')}) — Django will run`)
                runLegacy = true
                runLegacyReason = runLegacyReason || 'lib_cascade'
                diffProducts = null
            }
        }
        if (directConsumers.size === 0) {
            console.error('No product imports the changed lib packages — nothing cascaded in')
        } else {
            const cascaded = importDependentProducts([...directConsumers], allProductSet)
            if (cascaded === null) {
                // Fail toward over-testing, like the contract cascade above: without the
                // graph we cannot know which products depend on the changed package.
                console.error('Lib dependent cascade unavailable — testing all products rather than risk skipping a dependent')
                products = allProducts
                runLegacy = true
                runLegacyReason = runLegacyReason || 'lib_cascade'
                diffProducts = null
            } else {
                if (cascaded.length > 0) {
                    console.error(`Products depending on those importers via the hoglint map: ${JSON.stringify(cascaded)}`)
                }
                const reached = [...new Set([...directConsumers, ...cascaded])].sort()
                products = [...new Set([...products, ...reached])].sort()
                if (diffProducts !== null) {
                    diffProducts = [...new Set([...diffProducts, ...reached])].sort()
                }
                const isolated = loadWatchedSets().isolated
                const nonIsolatedReached = reached.filter((p) => !isolated.has(productToModule(p)))
                if (nonIsolatedReached.length > 0) {
                    console.error(
                        `Non-isolated products cascaded in from a lib change: ${JSON.stringify(nonIsolatedReached)} — Django will run, since core can import their internals`
                    )
                    runLegacy = true
                    runLegacyReason = runLegacyReason || 'lib_cascade'
                }
            }
        }
    }

    if (schemaChanged) {
        const schemaProducts = schemaAffectedProducts()
        if (schemaProducts === null) {
            console.error('Schema diff unavailable — falling back to all products + Django')
            products = allProducts
        } else {
            // The schema scan walks every products/ folder, including the ones with no backend:test task.
            const testedSchemaProducts = schemaProducts.filter((p) => allProductSet.has(p))
            products = [...new Set([...products, ...testedSchemaProducts])].sort()
        }
        // Core (posthog/, ee/, etc.) imports schema heavily; always run Django on schema changes.
        runLegacy = true
        runLegacyReason = 'schema'
    }
}

let undeclaredInputProductsAdded = []
if (changedFiles !== null) {
    const undeclaredInputProducts = productsWithUndeclaredInputChanges(changedFiles, allProductSet)
    const unselected = undeclaredInputProducts.filter((p) => !products.includes(p))
    if (unselected.length > 0) {
        console.error(
            `Products whose non-Python test inputs changed, which Turbo's affected query cannot see: ${JSON.stringify(unselected)}`
        )
        products = [...new Set([...products, ...unselected])].sort()
        undeclaredInputProductsAdded = unselected
    }
    if (mustRunProducts !== null) {
        mustRunProducts = [...new Set([...mustRunProducts, ...undeclaredInputProducts])].sort()
    }
    if (diffProducts !== null) {
        diffProducts = [...new Set([...diffProducts, ...undeclaredInputProducts])].sort()
    }
}

// Kill switch: products named in the SKIP_PRODUCT_TESTS repo variable (comma-
// separated) are dropped from the matrix without a code change — use it to stop
// running, and blocking on, a product whose tests are temporarily too flaky.
const skipProducts = new Set((process.env.SKIP_PRODUCT_TESTS || '').split(',').map((p) => p.trim()).filter(Boolean))
if (skipProducts.size > 0) {
    products = dropProducts(products, allProducts, skipProducts, 'SKIP_PRODUCT_TESTS')
}

const todayISO = new Date().toISOString().slice(0, 10)
const quarantinedProducts = loadQuarantinedSkipProducts(todayISO)
if (quarantinedProducts.size > 0) {
    products = dropProducts(products, allProducts, quarantinedProducts, 'Quarantined products (mode: skip)')
}

// Un-quarantining must re-run the suite. The ci-backend `legacy` paths-filter still
// pulls every product into the matrix on any PR touching the quarantine file, so this
// diff against the merge base rarely changes the outcome — it is the backstop that
// keeps product re-runs correct if that coarse trigger is ever narrowed (Turbo itself
// never sees .test_quarantine.json as a product input). Django's side of the same
// invariant is carried by FULL_RUN_PATTERNS in the backend test selector, since a
// legacy diff no longer implies a full Django run on its own.
const liftedProducts = []
if (process.env.TURBO_SCM_BASE) {
    const baseQuarantined = loadBaseQuarantinedSkipProducts(process.env.TURBO_SCM_BASE, todayISO)
    const allProductSet = new Set(allProducts)
    const productSet = new Set(products)
    for (const name of baseQuarantined) {
        if (quarantinedProducts.has(name) || skipProducts.has(name)) {continue}
        if (!allProductSet.has(name) || productSet.has(name)) {continue}
        console.error(`Quarantine lifted for '${name}' since ${process.env.TURBO_SCM_BASE} — forced into matrix`)
        products.push(name)
        liftedProducts.push(name)
    }
    products.sort()
}

const selectionDecision = decideSelectionWithShadow({
    applies: process.env.SELECTION_APPLIES === 'true',
    disabled: process.env.SELECTION_DISABLED === 'true',
    draft: process.env.PR_DRAFT === 'true',
    legacyChanged,
    dagsterOnlyLegacyEdit: isDagsterOnlyLegacyEdit(selection?.changed_files, fs.existsSync),
    runLegacy,
    runLegacyReason,
    productCascadePhase: productCascadePhase(runLegacyReason, changedFiles),
    selection,
    fullRunAlreadyPassed: process.env.FULL_RUN_ALREADY_PASSED === 'true',
})

// Narrow the legacy-diff matrix after every drop and lift above, so narrowing can only
// remove products. The matrix is then packed from the narrowed list.
const productCountBeforeNarrowing = products.length
let productMatrixNarrowed = false
if (diffProducts !== null && selectionDecision.mode === 'selected' && PRODUCT_CASCADE_REASONS.has(runLegacyReason)) {
    // A trusted product cascade keeps the products the diff reached, not every product.
    const mustRun = [...new Set([...diffProducts, ...liftedProducts])].sort()
    console.error(`Products that must run after a trusted product cascade: ${JSON.stringify(mustRun)}`)
    products = narrowedProducts(products, mustRun, selection)
    productMatrixNarrowed = true
}
let shadowProductCount = null
if (selectionDecision.shadow_mode === 'selected') {
    shadowProductCount =
        diffProducts === null
            ? products.length
            : narrowedProducts(products, [...new Set([...diffProducts, ...liftedProducts])], selection).length
}
if (mustRunProducts !== null && selectionDecision.mode === 'selected') {
    const mustRun = [...new Set([...mustRunProducts, ...liftedProducts])].sort()
    console.error(`Products that must run if the matrix is narrowed: ${JSON.stringify(mustRun)}`)
    products = narrowedProducts(products, mustRun, selection)
    productMatrixNarrowed = true
} else if (diffProducts !== null && selectionDecision.waived_full_run_reason === 'untrusted') {
    // A waived product cascade keeps the products the diff reached, not every product.
    const mustRun = [...new Set([...diffProducts, ...liftedProducts])].sort()
    console.error(`Products that must run after a waived product cascade: ${JSON.stringify(mustRun)}`)
    products = narrowedProducts(products, mustRun, selection)
    productMatrixNarrowed = true
}

const testless = testlessProducts(allTestTasks)
if (products.some((p) => testless.has(p))) {
    products = dropProducts(products, allProducts, testless, 'Products whose backend:test runs no tests')
}

console.error(`Products to test: ${JSON.stringify(products)}`)
console.error(`Run legacy (Django): ${runLegacy}${runLegacyReason ? ` (${runLegacyReason})` : ''}`)

const rawDurations = loadTestDurations()
// Read before pruning: the marker's key is not a real file, so pruning drops it.
const productsScaled = Boolean(rawDurations && rawDurations[PRODUCTS_SCALED_MARKER])
if (productsScaled) {
    console.error('Product entries in .test_durations are junit-scaled, trusting their magnitudes')
}
const durations = pruneDeadDurations(rawDurations)
const ranNodeIds = loadRanNodeIds()

const jsonTargets = loadJsonTargets()
const skippedProducts = [...new Set([...skipProducts, ...quarantinedProducts])]
const jsonTargetFiles = decideJsonTargets({
    targets: jsonTargets,
    mode: selectionDecision.mode,
    runLegacy,
    selectedTests: selection?.combined?.tests ?? [],
    products,
    skippedProducts,
    draft: process.env.PR_DRAFT === 'true',
    doubled: process.env.RUN_NEW_EVENTS_SCHEMA === 'true',
    skipReason: selectionDecision.skip_reason,
    runLegacyReason,
    diffProducts,
})

console.error('\nDjango shard calculation:')
const djangoShards = buildDjangoShards(durations, ranNodeIds, fullRunJsonTargets(jsonTargets, skippedProducts))
if (jsonTargetFiles !== null) {
    console.error(`events_json leg runs ${jsonTargetFiles.length} of ${jsonTargets.length} paths: ${JSON.stringify(jsonTargetFiles)}`)
}

const { mode, core_files, poe_files, temporal_files, compat_files, run_poe, run_temporal, segment_shards, ...metrics } =
    selectionDecision
const matrix = buildMatrix(products, durations, productsScaled, getProductDirectories(allTestTasks))
checkMatrix(matrix, products)
const result = {
    matrix,
    run_legacy: runLegacy,
    run_legacy_reason: runLegacyReason,
    django_shards: djangoShards,
    // What the Django matrix jobs read, as one job output; segment_shards stays a JSON
    // string because build_django_matrix parses it itself.
    selection: {
        mode,
        core_files,
        poe_files,
        temporal_files,
        compat_files,
        run_poe,
        run_temporal,
        segment_shards: segment_shards ? JSON.stringify(segment_shards) : '',
        // Empty on a run that takes the whole list. A full run sizes from django_shards.JsonTargets,
        // and build_django_matrix lowers that to json_targets_shards when this list is shorter.
        json_targets_files: jsonTargetFiles === null ? '' : jsonTargetFiles.join(' '),
        json_targets_shards: jsonTargetFiles === null ? '' : narrowedJsonTargetsShards(jsonTargetFiles, durations),
    },
    // The posthog-ci-test-selection event, ready for the capture-test-selection job.
    telemetry: {
        suite: 'backend',
        mode,
        run_poe,
        run_temporal,
        ...metrics,
        run_legacy: runLegacy,
        run_legacy_reason: runLegacyReason,
        product_matrix_narrowed: productMatrixNarrowed,
        product_count: products.length,
        product_count_full: productCountBeforeNarrowing,
        shadow_product_count: shadowProductCount,
        undeclared_input_products: undeclaredInputProductsAdded,
        full_run_already_passed: process.env.FULL_RUN_ALREADY_PASSED === 'true',
        rearmed_by_queue_kick: process.env.QUEUE_KICK_REARMED === 'true',
        dependent_cascade: dependentCascade,
        ...watchedTelemetry(),
        ...runContext(),
    },
}
// eslint-disable-next-line no-console
process.stdout.write(JSON.stringify(result) + '\n')

} // end if (require.main === module)
