// Run with: node --test .github/scripts/turbo-discover-sizing.test.js
//
// Unit tests for how turbo-discover.js sizes Django segments. Sharding reads
// raw sums, so an unpruned or unscoped input inflates the shard count with no
// symptom other than fast green shards. These tests pin both guards.

const test = require('node:test')
const assert = require('node:assert/strict')

const { pruneDeadDurations, getSegmentDuration, calculateShards, resolveProductSizing, buildMatrix, checkMatrix, PRODUCT_PYTEST_ARGV, productSplitShards, narrowedJsonTargetsShards, DJANGO_FALLBACK_SHARDS, PRODUCT_JOB_OVERHEAD_SECONDS, TARGET_WALL_SECONDS } = require('./turbo-discover.js')

// A path that exists in every checkout, so the existence check is deterministic.
const LIVE_FILE = '.github/scripts/turbo-discover.js'
const DEAD_FILE = 'posthog/test/test_file_that_was_deleted.py'

test('pruneDeadDurations drops entries whose file is gone from disk', () => {
    const pruned = pruneDeadDurations({
        [`${LIVE_FILE}::test_kept`]: 10,
        [`${DEAD_FILE}::test_removed`]: 900,
        [`${DEAD_FILE}::test_renamed_away`]: 100,
    })

    assert.deepEqual(Object.keys(pruned), [`${LIVE_FILE}::test_kept`])
})

test('pruneDeadDurations passes through a null input', () => {
    assert.equal(pruneDeadDurations(null), null)
})

// The union keeps a segment's prefix match even when a different segment ran
// the test, so the JUnit allowlist is what stops the double count.
const UNION = { 'posthog/test/test_a.py::test_a': 100, 'posthog/test/test_b.py::test_b': 900 }

test('getSegmentDuration counts only node ids the segment actually ran', () => {
    const ran = new Set(['posthog/test/test_a.py::test_a'])

    assert.equal(getSegmentDuration('Core', UNION, ran), 100)
})

test('getSegmentDuration sums the whole union when no allowlist was restored', () => {
    assert.equal(getSegmentDuration('Core', UNION, null), 1000)
})

test('getSegmentDuration still applies the segment exclude rules under an allowlist', () => {
    const union = { 'posthog/temporal/test_w.py::test_w': 50, 'posthog/test/test_a.py::test_a': 100 }
    const ran = new Set(Object.keys(union))

    // posthog/temporal/ is excluded from Core even though JUnit recorded it.
    assert.equal(getSegmentDuration('Core', union, ran), 100)
})

// Sizing to the shared flat wall target: every shard carries
// (target - overhead) of work, so walls land near the target in every lane.
test('a narrowed events_json list without durations takes the fallback shard count, not one shard', () => {
    assert.equal(narrowedJsonTargetsShards(['posthog/hogql'], null), DJANGO_FALLBACK_SHARDS.JsonTargets)
    assert.equal(narrowedJsonTargetsShards([], null), 0)
})

test('calculateShards sizes shards to the flat wall target', () => {
    // 105 min of work, 5 min overhead: each shard gets 7 min of tests,
    // walls land at the 12 min target.
    assert.equal(calculateShards(6300, 300, 1), 15)
})

test('calculateShards rounds up, so the target is a ceiling, not an average', () => {
    assert.equal(calculateShards(6301, 300, 1), 16)
})

test('calculateShards keeps the floor and ceiling', () => {
    assert.equal(calculateShards(1, 600), 3)
    assert.equal(calculateShards(100000, 300, 1), 50)
})

test('calculateShards floors the work budget at half the overhead', () => {
    // Overhead above the target makes it unreachable; the work budget floors at
    // half the overhead instead of going negative.
    assert.equal(calculateShards(6000, TARGET_WALL_SECONDS + 100, 1), Math.ceil(6000 / ((TARGET_WALL_SECONDS + 100) / 2)))
})

// Product sizing: with the junit-scaled marker the union's product sums are
// measured magnitudes; without it they are call-only undercounts and the
// file-count staleness guard may override them.

const O = PRODUCT_JOB_OVERHEAD_SECONDS

// The folders the dry-run task list would report for these test products.
function dirsOf(...products) {
    return new Map(products.map((product) => [product, `products/${product.replace(/-/g, '_')}`]))
}

// The fixture products have no folder on disk, so the package.json check passes them.
const anyFolder = () => true

// What a matrix runs, without the leg's argv: the job, then each leg's product and shard.
function shape(matrix) {
    return matrix.map((entry) => [
        entry.group,
        entry.legs.map((leg) => [leg.product, leg.shard && `${leg.shard.group}/${leg.shard.splits}`]),
    ])
}

test('resolveProductSizing trusts scaled sums and skips the file-count guess', () => {
    const union = { 'products/big_one/backend/test_a.py::test_a': 900 }

    const sizing = resolveProductSizing('big-one', union, true)

    assert.equal(sizing.work, 900)
    assert.equal(sizing.staleUnionWork, null)
})

test('buildMatrix splits a product to the shared wall target', () => {
    const union = {}
    for (let i = 0; i < 40; i++) {
        union[`products/big_one/backend/test_${i}.py::test_${i}`] = 50
    }

    const matrix = buildMatrix(['big-one'], union, true, dirsOf('big-one'))

    // 2000s of work, with the imbalance margin, over a (target - overhead) budget.
    assert.equal(matrix.length, productSplitShards({ work: 2000, heavyCount: 0, lightWork: 2000, maxLight: 50, testCount: 40 }))
    assert.match(matrix[0].group, /^big-one \(1\/\d+\)$/)
    assert.equal(matrix[0].legs[0].label, `big-one [shard 1/${matrix.length}]`)
})

test('buildMatrix leaves a small product packed', () => {
    const union = { 'products/small_one/backend/test_c.py::test_c': 100 }

    const matrix = buildMatrix(['small-one'], union, true, dirsOf('small-one'))

    assert.deepEqual(matrix, [
        {
            group: 'small-one',
            legs: [{ product: 'small-one', label: 'small-one', cwd: 'products/small_one', argv: [...PRODUCT_PYTEST_ARGV], shard: null }],
        },
    ])
})

test('a packed job runs one leg per product, so a failing product does not stop the next', () => {
    const union = {
        'products/small_one/backend/test_c.py::test_c': 100,
        'products/small_two/backend/test_d.py::test_d': 50,
    }

    const matrix = buildMatrix(['small-one', 'small-two'], union, true, dirsOf('small-one', 'small-two'))

    assert.deepEqual(shape(matrix), [['small-one, small-two', [['small-one', null], ['small-two', null]]]])
})

test('a product the task list gave no folder fails the build instead of running from a guessed one', () => {
    const union = { 'products/small_one/backend/test_c.py::test_c': 100 }

    assert.throws(() => buildMatrix(['small-one'], union, true, new Map()), /'small-one' has no directory/)
})

const LEG = (product, shard = null) => ({
    product,
    cwd: `products/${product.replace(/-/g, '_')}`,
    argv: [...PRODUCT_PYTEST_ARGV],
    shard,
})
const SHARD = (group, splits) => ({ group, splits, argv: ['--splits', String(splits), '--group', String(group)] })

for (const { name, matrix, error } of [
    {
        name: 'a selected product with no leg',
        matrix: [{ group: 'a', legs: [LEG('a')] }],
        error: /'b' has no leg/,
    },
    {
        name: 'one job holding a product twice',
        matrix: [{ group: 'a, b', legs: [LEG('a'), LEG('b'), LEG('a')] }],
        error: /holds product 'a' twice/,
    },
    {
        name: 'a split product missing a shard',
        matrix: [
            { group: 'a', legs: [LEG('a')] },
            { group: 'b (1/3)', legs: [LEG('b', SHARD(1, 3))] },
            { group: 'b (3/3)', legs: [LEG('b', SHARD(3, 3))] },
        ],
        error: /'b' does not run shards 1..3 exactly once/,
    },
    {
        name: 'a split product that also runs unsplit',
        matrix: [
            { group: 'a', legs: [LEG('a')] },
            { group: 'b (1/2)', legs: [LEG('b', SHARD(1, 2))] },
            { group: 'b (2/2), b', legs: [LEG('b', SHARD(2, 2))] },
            { group: 'b', legs: [LEG('b')] },
        ],
        error: /'b' does not run shards 1..2 exactly once/,
    },
    {
        name: 'a product that runs unsplit in two jobs',
        matrix: [
            { group: 'a', legs: [LEG('a')] },
            { group: 'b', legs: [LEG('b')] },
            { group: 'b again', legs: [LEG('b')] },
        ],
        error: /'b' does not run shards/,
    },
    {
        name: 'a leg with no pytest arguments',
        matrix: [{ group: 'a, b', legs: [LEG('a'), { ...LEG('b'), argv: [] }] }],
        error: /'b' has no pytest arguments/,
    },
    {
        name: 'a shard leg with no split flags',
        matrix: [
            { group: 'a', legs: [LEG('a')] },
            { group: 'b (1/2)', legs: [LEG('b', SHARD(1, 2))] },
            { group: 'b (2/2)', legs: [LEG('b', { ...SHARD(2, 2), argv: [] })] },
        ],
        error: /shard leg of 'b' has no split flags/,
    },
    {
        name: 'a working directory outside products/',
        matrix: [{ group: 'a, b', legs: [LEG('a'), { ...LEG('b'), cwd: 'products/../etc' }] }],
        error: /runs from 'products\/\.\.\/etc'/,
    },
]) {
    test(`checkMatrix refuses ${name}`, () => {
        assert.throws(() => checkMatrix(matrix, ['a', 'b'], anyFolder), error)
    })
}

test('checkMatrix refuses a product folder without a package.json', () => {
    // The folder name passes the pattern check, so only the package.json check refuses it.
    const matrix = [{ group: 'a', legs: [{ ...LEG('a'), cwd: 'products/nonexistent_product' }] }]

    assert.throws(() => checkMatrix(matrix, ['a']), /not a product folder/)
})

test('productSplitShards sizes the worst chunk, not the mean', () => {
    const budget = TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS
    const evenly = { work: 1000, heavyCount: 0, lightWork: 1000, maxLight: 10, testCount: 100 }
    const coarse = { work: 1000, heavyCount: 0, lightWork: 1000, maxLight: 150, testCount: 100 }

    // Same total work; the coarser grain cannot be cut as finely, so it needs more
    // shards to keep its worst chunk inside the budget.
    assert.ok(productSplitShards(coarse) > productSplitShards(evenly))
    assert.ok(evenly.lightWork / productSplitShards(evenly) + evenly.maxLight <= budget)
    assert.ok(coarse.lightWork / productSplitShards(coarse) + coarse.maxLight <= budget)
})

test('tests above half the budget each hold a shard of their own', () => {
    const budget = TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS
    const heavy = Math.ceil(budget * 0.8)

    // Ten tests this size cannot pair, so no count below ten holds the budget,
    // however the total work divides.
    assert.equal(productSplitShards({ work: heavy * 10, heavyCount: 10, lightWork: 0, maxLight: 0, testCount: 10 }), 10)
    // One heavy test and a sliver stays bounded rather than asking for a shard per
    // second of remainder. Two tests cannot fill three shards, so the count stops
    // there rather than planning one that collects nothing.
    assert.equal(
        productSplitShards({ work: budget + 1, heavyCount: 1, lightWork: 1, maxLight: 1, testCount: 2 }),
        2
    )
})

test('the count never exceeds the tests there are to place', () => {
    // The fragmentation charge assumes a shape the suite may not have. Past the
    // test count a shard collects nothing and spends a runner for it.
    const many = { work: 10000, heavyCount: 3, lightWork: 100, maxLight: 10, testCount: 5 }

    assert.equal(productSplitShards(many), 5)
})

test('a product holding one test is never split', () => {
    const budget = TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS

    // One test over the budget still gets one job: a second would collect nothing,
    // and no split shortens the first.
    assert.equal(
        productSplitShards({ work: budget + 1, heavyCount: 1, lightWork: 0, maxLight: 0, testCount: 1 }),
        1
    )
})

test('a heavy test between light ones splits the light run', () => {
    // Ordered [first, heavy, last] against the budget: either contiguous cut leaves a
    // chunk past the budget, so two shards cannot hold it however it is cut.
    const budget = TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS
    const [first, heavy, last] = [0.15, 0.9, 0.4].map((share) => Math.round(budget * share))
    assert.ok(first + heavy > budget && heavy + last > budget)

    assert.equal(
        productSplitShards({ work: first + heavy + last, heavyCount: 1, lightWork: first + last, maxLight: last, testCount: 3 }),
        3
    )
})

test('a product that fits one shard is packed, not split by its own margin', () => {
    // 300s of work sits under the (target - overhead) budget, so the margin must
    // not be what pushes it over into a two-way split.
    const union = {}
    for (let i = 0; i < 10; i++) {
        union[`products/mid_one/backend/test_${i}.py::test_${i}`] = 30
    }

    assert.ok(300 <= TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS)
    assert.equal(productSplitShards({ work: 300, heavyCount: 0, lightWork: 300, maxLight: 30, testCount: 10 }), 1)

    const matrix = buildMatrix(['mid-one'], union, true, dirsOf('mid-one'))

    assert.equal(matrix.length, 1)
    assert.equal(matrix[0].group, 'mid-one')
})

test("a split product's last shard absorbs a small product without leaking split flags", () => {
    const testCount = Math.floor((TARGET_WALL_SECONDS - PRODUCT_JOB_OVERHEAD_SECONDS) / 30) + 1
    const union = {}
    for (let i = 0; i < testCount; i++) {
        union[`products/big_one/backend/test_${i}.py::test_${i}`] = 30
    }
    union['products/small_one/backend/test_s.py::test_s'] = 40

    const work = testCount * 30
    assert.equal(productSplitShards({ work, heavyCount: 0, lightWork: work, maxLight: 30, testCount }), 2)

    const matrix = buildMatrix(['big-one', 'small-one'], union, true, dirsOf('big-one', 'small-one'))

    // Two jobs, not three: small-one rides along in the lighter second shard. These
    // group names and shard counts are what the matrix had before legs carried argv.
    assert.deepEqual(shape(matrix), [
        ['big-one (1/2)', [['big-one', '1/2']]],
        ['big-one (2/2), small-one', [['big-one', '2/2'], ['small-one', null]]],
    ])
    checkMatrix(matrix, ['big-one', 'small-one'], anyFolder)
    // Both shards split by file, so neither collects the other's test files.
    assert.deepEqual(matrix[1].legs[0].shard.argv, [
        '--splits',
        '2',
        '--group',
        '2',
        '--splitting-algorithm',
        'optimal_chunks',
        '--split-granularity',
        'file',
    ])
    // The split flags live in shard, never in argv, so the whole product in the same
    // job and the quarantine rerun of a shard both run unsplit.
    for (const leg of matrix.flatMap((entry) => entry.legs)) {
        assert.deepEqual(leg.argv, [...PRODUCT_PYTEST_ARGV])
    }
})
