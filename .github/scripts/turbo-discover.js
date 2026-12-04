#!/usr/bin/env node

// Schedules the backend test jobs that PostMono's plan asks for, and builds the GitHub Actions
// outputs the downstream jobs read.
//
// `postmono pick` decides what runs: which products (units), which Django variants, full or as the
// selector's subset. This script only places that work: it sizes and packs the product matrix from
// .test_durations, sizes the Django shards, and picks the events_json paths that follow the Django
// verdict. It reads no diff, no Hoglint answer and no Turbo output.
//
//   --plan <plan.json>  the plan pick wrote
//   --full              an everything-plan built from the tree, for when pick wrote no plan or
//                       --plan failed. It reads no policy, facts or evidence: only the products'
//                       test files, root pytest.ini, SKIP_PRODUCT_TESTS and the head quarantine file.
//
// Products under SMALL_THRESHOLD duration get grouped into one matrix entry
// to avoid spinning up a full Docker stack for a handful of tests.
// Durations come from .test_durations (maintained by pytest-split).
// DEDICATED_BUCKET_PRODUCTS opt out of grouping and always run alone.
//
// Further input (env): SELECTION_JSON (the selector's raw output, for the events_json paths of a
// subset run and telemetry), RUN_NEW_EVENTS_SCHEMA, PR_DRAFT, FORCE_LABEL, CORE_ONLY_RUN,
// GITHUB_EVENT_NAME, GITHUB_HEAD_REF, SKIP_PRODUCT_TESTS (--full only), FACTS_JSON (--full only,
// for the stage it reports), FALLBACK_REASON (--full only).
// Output: JSON on stdout: { matrix, run_legacy, run_legacy_reason, django_shards, selection, telemetry,
//         planner, stage, matrix_scope, expect_products, expect_django }. Diagnostics on stderr.
// A plan the self-check refuses throws, so the workflow runs --full instead.

const { execFileSync } = require('child_process')
const crypto = require('crypto')
const fs = require('fs')
const path = require('path')
const { headQuarantinedSkipNames } = require('./quarantine-skips')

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

// A product's dashed name (`batch-exports`) is its unit directory with `_` as `-`, the name SKIP_PRODUCT_TESTS,
// the quarantine file, the matrix labels and junit paths use.
function productToModule(product) {
    return product.replace(/-/g, '_')
}

function moduleToProduct(unit) {
    return unit.replace(/_/g, '-')
}

function productPrefix(product) {
    return `products/${productToModule(product)}/`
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

function isUnderProduct(target, products) {
    return products.some((product) => target.startsWith(productPrefix(product)))
}

// The events_json paths a full run takes: the whole list, less the paths of products that
// SKIP_PRODUCT_TESTS or the quarantine file dropped from the product matrix.
function fullRunJsonTargets(targets, skippedProducts) {
    return targets.filter((target) => !isUnderProduct(target, skippedProducts))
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

// Every product leg runs these from its folder. The target is the whole folder, so
// products/conftest.py decides which subtrees a product run skips.
// tools/hogli-commands/hogli_commands/test_runner.py holds the same list for
// `hogli test products/<x>`, so change both.
const PRODUCT_PYTEST_ARGV = Object.freeze(['-c', '../../pytest.ini', '--rootdir', '../..', '-v', '--tb=short', '.'])

// One pytest run of one product: the CI loop runs `pytest <argv> <shard.argv>` from cwd.
// The split flags stay out of argv because the quarantine rerun reuses argv unsplit.
function productLeg(product, productDirs, shard = null) {
    const cwd = productDirs.get(product)
    if (!cwd) {
        throw new Error(`product '${product}' has no unit directory in the plan`)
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

// The CI loop would run a broken matrix wrong without noticing (a product that never runs, two legs writing one
// report, a split product missing a shard, a leg with no argv, a cwd outside products/), so discover fails loudly.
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
            if (!/^products\/[a-z0-9_]+$/.test(leg.cwd) || !fileExists(leg.cwd)) {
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

// --- Scheduling a PostMono plan ---

const UNITS_DIR = 'products'
const DJANGO_SUITE = 'django'
const PLAN_FORMAT = 1
// The stages whose run is the full matrices: today's runs that do not select report an empty mode.
const UNSELECTED_STAGES = new Set(['master', 'forced', 'queue', 'unnarrowed'])
// The stages where turbo-discover.js waived an untrusted product cascade for the events_json leg: a
// product-only diff keeps the reached units' paths and leaves the rest to the merge queue.
const JSON_TARGETS_WAIVER_STAGES = new Set(['ready', 'recovery'])
const PRODUCT_CASCADE_KINDS = new Set(['unit_cascade', 'model_cascade'])

// Coverage build_django_matrix drops whatever the plan asks for. No stage row can say so, since rows
// defer kinds, not variants. expect_django and the self-check read this, so a variant the YAML never
// runs is never expected.
//   poe       RUN_LEGACY_MODE_LEG: the legacy-mode leg runs only for an event other than pull_request
//   CORE_ONLY_RUN  the off-hour schedule runs: default-variant Core, events_json, no product matrix
const YAML_DROPS = Object.freeze({
    poeOnPullRequest: true,
    coreOnlyRunKeeps: Object.freeze(['core']),
})

// Fallback product pytest file patterns, pytest's own default when pytest.ini sets none.
const DEFAULT_PYTHON_FILES = ['test_*.py', '*_test.py']
// The subtrees products/conftest.py skips in a product run (its _SUBTREES_RUN_ELSEWHERE), plus every
// top-level dags/. turbo-discover.test.js pins this copy against the conftest.
const PRODUCT_SUBTREES_RUN_ELSEWHERE = Object.freeze([
    'signals/backend/emission',
    'signals/eval',
    'stamphog/packages',
    'warehouse_sources/sources',
])

// The run's context from the workflow env.
function runEnv(env = process.env) {
    const event = env.GITHUB_EVENT_NAME ?? ''
    const headRef = env.GITHUB_HEAD_REF ?? ''
    const draft = env.PR_DRAFT === 'true'
    const label = env.FORCE_LABEL === 'true'
    return {
        event,
        pullRequest: event === 'pull_request',
        // A trunk-merge/** PR opens as a draft but is the merge gate; the label forces a draft full.
        draftWithoutLabel: event === 'pull_request' && draft && !headRef.startsWith('trunk-merge/') && !label,
        coreOnlyRun: env.CORE_ONLY_RUN === 'true',
        doubled: env.RUN_NEW_EVENTS_SCHEMA === 'true',
    }
}

function sha256(text) {
    return `sha256:${crypto.createHash('sha256').update(text).digest('hex')}`
}

// -> the parsed plan. Throws on a plan the scheduler cannot read whole, so the workflow runs --full.
function readPlan(text) {
    const plan = JSON.parse(text)
    if (plan?.format !== PLAN_FORMAT || typeof plan.stage !== 'string') {
        throw new Error(`the plan is not format ${PLAN_FORMAT} or names no stage`)
    }
    if (typeof plan.targets !== 'object' || plan.targets === null || !plan.targets[DJANGO_SUITE]) {
        throw new Error(`the plan has no ${DJANGO_SUITE} target`)
    }
    if (!Array.isArray(plan.testless)) {
        throw new Error('the plan has no testless list')
    }
    return plan
}

// The plan's units by what the scheduler does with them. Unit ids are directory names.
function unitVerdicts(plan) {
    const testless = new Set(plan.testless)
    const run = []
    const skipped = []
    for (const [target, entry] of Object.entries(plan.targets)) {
        if (target === DJANGO_SUITE || entry.variants !== undefined) {
            continue
        }
        if (entry.verdict === 'skipped') {
            skipped.push(target)
        } else if (entry.verdict === 'run' && !testless.has(target)) {
            run.push(target)
        }
    }
    return { run: run.sort(), skipped: skipped.sort(), testless: [...testless].sort() }
}

// The Django verdict as the matrix jobs read it: whether the suite runs, the mode, and the files per
// variant for a subset run.
function djangoDecision(plan, planner) {
    const entry = plan.targets[DJANGO_SUITE]
    const files = { core: [], poe: [], temporal: [], compat: [] }
    if (entry.verdict !== 'run') {
        // A draft runs no Django; any other stage keeps the events_json rows, which build_django_matrix
        // builds only outside mode `skip`, and `selected` keeps the selection telemetry firing.
        return { runs: false, full: false, mode: plan.stage === 'draft' ? 'skip' : 'selected', files }
    }
    if (entry.full) {
        // The fallback reports an empty mode like a run that does not select, which build_django_matrix
        // turns into `skip` on a draft without the label, as today's draft fallback does.
        const unselected = planner === 'full' || UNSELECTED_STAGES.has(plan.stage)
        return { runs: true, full: true, mode: unselected ? '' : 'full', files }
    }
    for (const [variant, decision] of Object.entries(entry.variants ?? {})) {
        if (!(variant in files)) {
            throw new Error(`the plan names Django variant ${variant}, which no matrix row runs`)
        }
        if (decision.run === 'full') {
            throw new Error(`the plan runs Django variant ${variant} in full inside a subset run`)
        }
        if (decision.run === 'subset') {
            files[variant] = [...decision.files]
        }
    }
    return { runs: true, full: false, mode: 'selected', files }
}

function obligationKinds(entry) {
    return new Set((entry?.obligations ?? []).map((obligation) => obligation.kind))
}

// Which events_json paths this run executes, by the Django verdict, as decideJsonTargets did. Null
// means the whole list at the full-run shard count; an array is the list, and an empty one runs nothing.
//   targets       the listed paths
//   django        djangoDecision
//   plan          the plan, for its stage, the Django obligations and the units the diff reached
//   runUnits      units whose product job runs
//   skippedUnits  units an operator skips
//   selectedTests every test file the selector picked, from its raw output
//   doubled       the test-new-events-schema label: keep only paths the doubled matrices do not cover
function planJsonTargets({ targets, django, plan, runUnits, skippedUnits, selectedTests, doubled }) {
    const prefixes = (units) => units.map((unit) => `${UNITS_DIR}/${unit}/`)
    const under = (target, units) => prefixes(units).some((prefix) => target.startsWith(prefix))
    let paths
    if (django.mode === 'skip') {
        paths = []
    } else if (!django.runs) {
        paths = targets.filter((target) => under(target, runUnits))
    } else if (django.full) {
        const kept = targets.filter((target) => !under(target, skippedUnits))
        // A selector pick rides along with the cascade that made the run full, so it says nothing
        // about where the full run came from.
        const kinds = obligationKinds(plan.targets[DJANGO_SUITE])
        kinds.delete('selected')
        const productCascadeOnly = kinds.size > 0 && [...kinds].every((kind) => PRODUCT_CASCADE_KINDS.has(kind))
        if (JSON_TARGETS_WAIVER_STAGES.has(plan.stage) && productCascadeOnly && !doubled) {
            // A product-only diff runs the whole Django suite because core can import the product's
            // internals. The leg keeps the paths of the units the diff reached and leaves the legacy
            // paths to the merge queue, which runs the whole list.
            paths = kept.filter((target) => under(target, plan.reached ?? []))
        } else {
            paths = kept.length === targets.length ? null : kept
        }
    } else {
        // Product test files come in through the units' paths, so the leg tests the same products as
        // the product matrix. A draft runs no product tests, so it takes none.
        const legacyPaths = selectedTests.filter(
            (file) => !file.startsWith(`${UNITS_DIR}/`) && targets.some((target) => isUnderPath(file, target))
        )
        const unitPaths = plan.stage === 'draft' ? [] : targets.filter((target) => under(target, runUnits))
        paths = [...new Set([...legacyPaths, ...unitPaths])].sort()
    }
    if (!doubled) {
        return paths
    }
    // The label asks for the widest events_json coverage. Dagster tests are excluded from the doubled
    // Django suites and have no product job, so they stay here.
    return (paths ?? targets).filter(
        (target) =>
            !under(target, runUnits) &&
            !Object.values(DJANGO_SEGMENTS).some(
                (segment) =>
                    segment.include.some((p) => isUnderPath(target, p.replace(/\/$/, ''))) &&
                    !segment.exclude.some((p) => isUnderPath(target, p.replace(/\/$/, '')))
            )
    )
}

// Shards per segment for a subset run: the full matrix's per-shard budget over the chosen files'
// recorded seconds, floored at one shard, so a narrow subset stays a single job.
function subsetShards(files, durations) {
    const shards = {}
    for (const [variant, segment] of Object.entries(MATRIX_NAME_BY_SEGMENT)) {
        const seconds = pathsDuration(files[variant], durations)
        shards[variant] = calculateShards(seconds, DJANGO_OVERHEAD_SECONDS_BY_SEGMENT[segment], 1)
    }
    return shards
}

// Whether build_django_matrix builds any row for this output, after the named YAML drops. A draft
// without the label builds none in mode '' or `skip`.
function djangoRowsExpected(django, jsonTargetsFiles, env) {
    if (django.mode === 'skip' || (env.draftWithoutLabel && django.mode === '')) {
        return false
    }
    const jsonRows = jsonTargetsFiles !== ''
        ? jsonTargetsFiles.split(' ').filter(Boolean).length > 0
        : django.runs && django.full
    if (!django.runs) {
        return jsonRows
    }
    if (django.full) {
        return true
    }
    const { core, temporal, compat, poe } = django.files
    if (env.coreOnlyRun) {
        return core.length > 0 || jsonRows
    }
    const poeRows = poe.length > 0 && !(YAML_DROPS.poeOnPullRequest && env.pullRequest)
    return core.length > 0 || temporal.length > 0 || compat.length > 0 || poeRows || jsonRows
}

// `full` records a full pass for later pushes of this PR (backend-full-run-state.js). Only a run that
// ran every Django variant in full and deferred nothing may record one. A run that deferred a unit
// records partial, which at worst costs one more full run later. A draft runs no matrix.
function matrixScope(plan, django, env) {
    if (env.draftWithoutLabel || !django.runs || !django.full) {
        return 'partial'
    }
    for (const [target, entry] of Object.entries(plan.targets)) {
        if (target === DJANGO_SUITE) {
            continue
        }
        if (entry.verdict === 'deferred' || (entry.verdict === 'run' && (entry.decisions ?? []).some((id) => !id.endsWith('.everything')))) {
            return 'partial'
        }
    }
    return 'full'
}

// Throws when the output would run less than the plan asks, so the workflow runs --full instead.
function checkOutput(result, plan, units, django, jsonTargetFiles) {
    // build_django_matrix reads an empty list as "no rows" in selected mode and as "every path" in a full
    // one, so only a full run may hand over the whole list.
    if (jsonTargetFiles === null && django.mode === 'selected') {
        throw new Error('a selected run hands over the whole events_json list')
    }
    const legProducts = new Set(result.matrix.flatMap((entry) => entry.legs.map((leg) => leg.product)))
    for (const unit of units.testless) {
        if (legProducts.has(moduleToProduct(unit))) {
            throw new Error(`testless unit ${unit} has a leg`)
        }
    }
    if (result.selection.mode === 'skip' && (plan.stage !== 'draft' || result.selection.json_targets_files !== '')) {
        throw new Error('mode skip outside the draft stage, or with events_json paths')
    }
    if (result.run_legacy !== django.runs) {
        throw new Error('run_legacy disagrees with the plan')
    }
    for (const [variant, files] of Object.entries(django.files)) {
        if (files.length > 0 && result.selection[`${variant}_files`] !== files.join(' ')) {
            throw new Error(`the ${variant} files disagree with the plan`)
        }
    }
}

// The plan, scheduled. `durations` may be null, which sizes from fallback counts.
function schedule({ plan, planner, fallbackReason = '', env, durations, productsScaled, ranNodeIds, jsonTargets, selection, digests }) {
    const units = unitVerdicts(plan)
    const django = djangoDecision(plan, planner)
    const products = units.run.map(moduleToProduct)
    const productDirs = new Map(units.run.map((unit) => [moduleToProduct(unit), `${UNITS_DIR}/${unit}`]))
    console.error(`Stage ${plan.stage} (${planner}). Products to test: ${JSON.stringify(products)}`)
    console.error(`Skipped: ${JSON.stringify(units.skipped)}. Testless: ${JSON.stringify(units.testless)}`)
    console.error(`Django: ${django.runs ? (django.full ? 'full' : 'subset') : 'does not run'} (mode ${JSON.stringify(django.mode)})`)

    const jsonTargetFiles = planJsonTargets({
        targets: jsonTargets,
        django,
        plan,
        runUnits: units.run,
        skippedUnits: units.skipped,
        selectedTests: selection?.combined?.tests ?? [],
        doubled: env.doubled,
    })
    if (jsonTargetFiles !== null) {
        console.error(`events_json leg runs ${jsonTargetFiles.length} of ${jsonTargets.length} paths`)
    }
    console.error('\nDjango shard calculation:')
    const skippedPrefixes = units.skipped.map(moduleToProduct)
    const djangoShards = buildDjangoShards(durations, ranNodeIds, fullRunJsonTargets(jsonTargets, skippedPrefixes))
    const matrix = buildMatrix(products, durations, productsScaled, productDirs)
    checkMatrix(matrix, products)

    const { core, poe, temporal, compat } = django.files
    const subset = django.runs && !django.full
    const selectionOutput = {
        mode: django.mode,
        core_files: core.join(' '),
        poe_files: poe.join(' '),
        temporal_files: temporal.join(' '),
        compat_files: compat.join(' '),
        run_poe: poe.length > 0,
        run_temporal: temporal.length > 0,
        segment_shards: subset ? JSON.stringify(subsetShards(django.files, durations)) : '',
        json_targets_files: jsonTargetFiles === null ? '' : jsonTargetFiles.join(' '),
        json_targets_shards: jsonTargetFiles === null ? '' : narrowedJsonTargetsShards(jsonTargetFiles, durations),
    }
    const djangoKinds = [...obligationKinds(plan.targets[DJANGO_SUITE])].sort()
    const runLegacyReason = django.runs ? djangoKinds.join(',') || 'everything' : ''
    const result = {
        matrix,
        run_legacy: django.runs,
        run_legacy_reason: runLegacyReason,
        django_shards: djangoShards,
        selection: selectionOutput,
        planner,
        stage: plan.stage,
        fallback_reason: fallbackReason,
        matrix_scope: matrixScope(plan, django, env),
        expect_products: matrix.length > 0 && !env.coreOnlyRun && !env.draftWithoutLabel,
        expect_django: djangoRowsExpected(django, selectionOutput.json_targets_files, env),
    }
    result.telemetry = {
        suite: 'backend',
        mode: django.mode,
        run_poe: selectionOutput.run_poe,
        run_temporal: selectionOutput.run_temporal,
        narrowed: subset,
        skip_reason: '',
        waived_full_run_reason: '',
        would_trust_phase: null,
        shadow_mode: null,
        shadow_skip_reason: null,
        shadow_selection_size: null,
        ...selectionMetrics(selection),
        run_legacy: django.runs,
        run_legacy_reason: runLegacyReason,
        product_matrix_narrowed: null,
        product_count: products.length,
        product_count_full: null,
        shadow_product_count: null,
        undeclared_input_products: null,
        full_run_already_passed: plan.full_pass ?? null,
        rearmed_by_queue_kick: null,
        dependent_cascade: null,
        watched_status: null,
        watched_digest: null,
        planner,
        stage: plan.stage,
        fallback_reason: fallbackReason,
        plan_digest: digests.plan,
        model_digest: plan.inputs?.config ?? null,
        ...runContext(),
    }
    checkOutput(result, plan, units, django, jsonTargetFiles)
    return result
}

// The product test file patterns from root pytest.ini. Throws on a value it cannot read, so a product
// with differently named tests is never dropped silently.
function pythonFilePatterns(iniText) {
    const section = iniText.split(/^\[/m).find((part) => part.startsWith('pytest]'))
    const line = section?.split('\n').find((entry) => /^python_files\s*=/.test(entry))
    if (!line) {
        return DEFAULT_PYTHON_FILES
    }
    const patterns = line.replace(/^python_files\s*=/, '').trim().split(/\s+/).filter(Boolean)
    if (patterns.length === 0 || patterns.some((pattern) => !/^[A-Za-z0-9_.*-]+$/.test(pattern))) {
        throw new Error(`pytest.ini python_files is not a list of plain patterns: ${line}`)
    }
    return patterns
}

function matchesPattern(name, pattern) {
    const regex = new RegExp(`^${pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*')}$`)
    return regex.test(name)
}

// Units that hold a test module outside the subtrees their product run skips, from the tracked tree.
function unitsWithTests(trackedFiles, patterns) {
    const tested = new Set()
    const all = new Set()
    for (const file of trackedFiles) {
        const parts = file.split('/')
        if (parts[0] !== UNITS_DIR || parts.length < 3) {
            continue
        }
        const unit = parts[1]
        all.add(unit)
        const inUnit = parts.slice(1).join('/')
        const skipped =
            (parts.length > 3 && parts[2] === 'dags') ||
            PRODUCT_SUBTREES_RUN_ELSEWHERE.some((subtree) => inUnit === subtree || inUnit.startsWith(`${subtree}/`))
        if (!skipped && patterns.some((pattern) => matchesPattern(parts.at(-1), pattern))) {
            tested.add(unit)
        }
    }
    return { all: [...all].sort(), tested }
}

// An everything-plan from the tree: every unit with tests runs, every Django variant runs in full,
// operator skips hold. It reads no policy, facts or evidence.
function everythingPlan({ trackedFiles, pytestIni, skipProductTests, quarantined, stage }) {
    const { all, tested } = unitsWithTests(trackedFiles, pythonFilePatterns(pytestIni))
    const skipNames = new Set([
        ...(skipProductTests ?? '').split(',').map((name) => name.trim()).filter(Boolean),
        ...quarantined,
    ])
    const targets = {}
    for (const unit of all) {
        targets[unit] = skipNames.has(moduleToProduct(unit)) ? { verdict: 'skipped', reason: 'operator' } : { verdict: 'run' }
    }
    const variants = { core: { run: 'full' }, temporal: { run: 'full' }, poe: { run: 'full' }, compat: { run: 'full' } }
    targets[DJANGO_SUITE] = { verdict: 'run', full: true, variants }
    return {
        format: PLAN_FORMAT,
        stage,
        full_pass: null,
        reached: [],
        testless: all.filter((unit) => !tested.has(unit)),
        targets,
        inputs: {},
    }
}

// The stage --full reports: the facts' stage when a facts file was written, else `unknown`. It only
// labels the run: the everything-plan defers nothing whatever the stage.
function factsStage(file) {
    try {
        const stage = JSON.parse(fs.readFileSync(file, 'utf-8')).stage
        return typeof stage === 'string' ? stage : 'unknown'
    } catch {
        return 'unknown'
    }
}

function loadSchedulingInputs() {
    const rawDurations = loadTestDurations()
    // Read before pruning: the marker's key is not a real file, so pruning drops it.
    const productsScaled = Boolean(rawDurations && rawDurations[PRODUCTS_SCALED_MARKER])
    return {
        durations: pruneDeadDurations(rawDurations),
        productsScaled,
        ranNodeIds: loadRanNodeIds(),
        jsonTargets: loadJsonTargets(),
    }
}

function main(argv) {
    const env = runEnv()
    const inputs = loadSchedulingInputs()
    let result
    if (argv[0] === '--plan' && argv[1]) {
        const text = fs.readFileSync(argv[1], 'utf-8')
        result = schedule({
            ...inputs,
            plan: readPlan(text),
            planner: 'postmono',
            env,
            selection: loadSelection(process.env.SELECTION_JSON),
            digests: { plan: sha256(text) },
        })
    } else if (argv[0] === '--full') {
        const trackedFiles = execFileSync('git', ['ls-files', '-z', '--', `${UNITS_DIR}/`], { encoding: 'utf-8', maxBuffer: 256 * 1024 * 1024 })
            .split('\0')
            .filter(Boolean)
        const plan = everythingPlan({
            trackedFiles,
            pytestIni: fs.readFileSync('pytest.ini', 'utf-8'),
            skipProductTests: process.env.SKIP_PRODUCT_TESTS,
            quarantined: headQuarantinedSkipNames(new Date().toISOString().slice(0, 10)),
            stage: process.env.FACTS_JSON ? factsStage(process.env.FACTS_JSON) : 'unknown',
        })
        const fallbackReason = process.env.FALLBACK_REASON || 'no plan'
        console.error(`::warning::Backend tests run in full without a PostMono plan: ${fallbackReason}`)
        result = schedule({ ...inputs, plan, planner: 'full', fallbackReason, env, selection: null, digests: { plan: null } })
    } else {
        throw new Error('usage: turbo-discover.js --plan <plan.json> | --full')
    }
    process.stdout.write(JSON.stringify(result) + '\n')
}

module.exports = {
    runContext,
    loadJsonTargets,
    calculateShards,
    pruneDeadDurations,
    getSegmentDuration,
    getProductDuration,
    resolveProductSizing,
    buildMatrix,
    checkMatrix,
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
    collectTestFiles,
    checkProductStaleness,
    productPrefix,
    productEffectiveCost,
    STALENESS_COVERAGE_THRESHOLD,
    STALENESS_FALLBACK_SECONDS_PER_FILE,
    PRODUCT_SUBTREES_RUN_ELSEWHERE,
    YAML_DROPS,
    everythingPlan,
    planJsonTargets,
    pythonFilePatterns,
    readPlan,
    runEnv,
    schedule,
    unitsWithTests,
}

if (require.main === module) {
    main(process.argv.slice(2))
}
