// Run with: node --test .github/scripts/trunk-lane-telemetry.test.js

const test = require('node:test')
const assert = require('node:assert/strict')

const { allKnownTargets } = require('./trunk-impacted-targets')
const { buildProperties, describeClaims } = require('./trunk-lane-telemetry')

// Stands in for the enumerated set a widening decision now uploads.
const UNIVERSE = ['fe:core', 'fe:product:alpha', 'prose', 'py:core', 'py:product:alpha']

// widening_reason is the field the dashboard acts on: a tripwire hit is a rule
// doing its job, while an unclassified path means a directory exists that no
// rule claims yet. Collapsing the two would hide the second behind the noise of
// the first, which is every workflow edit.
test('widening is attributed to the rule that caused it', () => {
    const cases = [
        [['.github/workflows/ci.yml'], UNIVERSE, 'tripwire'],
        [['terraform/main.tf'], UNIVERSE, 'unclassified_path'],
        [['products/alpha/frontend/Scene.tsx'], ['fe:product:alpha'], null],
        // The compute step widens and exits early when the merge base or diff
        // is unavailable, so the file list never reaches the script. Reading
        // that as unclassified_path would fake a missing-rule alert.
        [[], 'ALL', 'diff_unavailable'],
    ]
    for (const [files, targets, expected] of cases) {
        assert.equal(buildProperties(files, targets, UNIVERSE).widening_reason, expected, files[0])
    }
})

// A widened PR uploads the same array a genuinely repo-wide PR would, so only
// the universe separates them. Without it every widening reads as a PR that
// legitimately claimed every lane.
test('widening is recognized from the enumerated set, not just the sentinel', () => {
    const widened = buildProperties(['bin/start'], UNIVERSE, UNIVERSE)
    assert.equal(widened.is_all, true)
    assert.equal(widened.target_count, UNIVERSE.length)
    assert.deepEqual(widened.tripwire_files, ['bin/start'])

    const narrow = buildProperties(['products/alpha/frontend/Scene.tsx'], ['fe:product:alpha'], UNIVERSE)
    assert.equal(narrow.is_all, false)
})

// ALL is the string "ALL", not an array, so anything reading .length off it
// reports a target_count of 0 for both the widest and the narrowest outcome.
// It survives for the degraded cases, where the universe cannot be built.
test('the ALL sentinel still reports no targets but is flagged', () => {
    const props = buildProperties(['bin/start'], 'ALL', null)
    assert.equal(props.is_all, true)
    assert.equal(props.target_count, 0)
    assert.deepEqual(props.targets, [])
    assert.deepEqual(props.tripwire_files, ['bin/start'])
})

// Which domain widened a PR is the field that says whether a rule is pulling
// its weight, and it is not recoverable from the paths alone once the split
// exists.
test('tripwire domains are counted alongside the files', () => {
    const props = buildProperties(['tsconfig.json', 'mypy.ini', 'hogli.yaml'], UNIVERSE, UNIVERSE)
    assert.deepEqual(props.tripwire_domains, { javascript: 1, python: 1, universal: 1 })
    const rule = '.semgrep/rules/python/example.yml'
    const shared = buildProperties([rule], UNIVERSE, UNIVERSE, null, new Map([[rule, 'python']]))
    assert.deepEqual(shared.tripwire_domains, { python: 1 })
})

test('file paths are summarized rather than sent', () => {
    const files = ['products/alpha/backend/api.py', 'products/beta/frontend/X.tsx', 'posthog/models/team.py']
    const props = buildProperties(files, ['py:core', 'fe:product:beta'])
    assert.deepEqual(props.changed_top_dirs, { products: 2, posthog: 1 })
    assert.deepEqual(props.changed_products, ['alpha', 'beta'])
    assert.equal(props.changed_file_count, 3)
    assert.deepEqual(props.target_domains, { py: 1, fe: 1 })
})

test('the cross-lane verdict and its files ride along, or report unknown', () => {
    const mixed = buildProperties(['posthog/api/x.py', 'nodejs/src/y.ts'], ['node:ingestion', 'py:core'], UNIVERSE, {
        mixed: true,
        heavyFiles: ['posthog/api/x.py'],
        lightFiles: ['nodejs/src/y.ts'],
    })
    assert.equal(mixed.cross_lane, true)
    assert.deepEqual(mixed.cross_lane_heavy_files, ['posthog/api/x.py'])
    assert.deepEqual(mixed.cross_lane_light_files, ['nodejs/src/y.ts'])

    const wide = buildProperties([], ['node:ingestion', 'py:core'], UNIVERSE, {
        mixed: true,
        heavyFiles: Array.from({ length: 150 }, (_, i) => `posthog/file_${i}.py`),
        lightFiles: ['nodejs/src/y.ts'],
    })
    assert.equal(wide.cross_lane_heavy_files.length, 20)
    assert.equal(wide.cross_lane_heavy_file_count, 150)

    assert.equal(buildProperties(['nodejs/src/y.ts'], ['node:ingestion'], UNIVERSE).cross_lane, null)
})

// Enough of a lane context for a product backend file, a workflow and prose. alpha is isolated
// and has no watched set, so any backend file of it cascades to its importer beta.
const CLAIMS_CONTEXT = {
    products: ['alpha', 'beta', 'gamma'],
    services: [],
    isolatedProducts: new Set(['alpha']),
    rustInventory: { crateNames: new Set(), byDir: [] },
    importGraph: {
        graph: new Map(),
        importDependents: (changed) => (changed.includes('alpha') ? ['beta'] : []),
    },
    deletedFiles: new Set(),
}
const HOGLINT_READ = { watched_status: 'ok', watched_digest: 'abc123' }

// Later narrowing needs the full claim and the files behind each lane: the event keeps 20
// targets and no per-file attribution, so a widened PR cannot be traced to the file that widened it.
test('the claims keep every target and name the files behind each claim', () => {
    const everything = allKnownTargets(CLAIMS_CONTEXT)
    const files = ['products/alpha/backend/api.py', '.github/workflows/ci.yml', 'docs/readme.md']
    const claims = describeClaims(files, everything, CLAIMS_CONTEXT, HOGLINT_READ)

    assert.deepEqual(claims.targets, everything)
    assert.equal(claims.is_all, true)
    assert.deepEqual(claims.hoglint, HOGLINT_READ)
    assert.match(claims.policy, /^[0-9a-f]{16}$/)
    assert.deepEqual(claims.by_file, [
        { targets: ['py:product:alpha', 'py:product:beta'], files: ['products/alpha/backend/api.py'] },
        { targets: everything, files: ['.github/workflows/ci.yml'] },
        { targets: ['prose'], files: ['docs/readme.md'] },
    ])
})

// The upload waits for the compute job, so attribution must not start the Hoglint run that the
// target computation skipped. A product file then claims what it claims without Hoglint's answer.
test('without a Hoglint answer a product file is attributed every backend lane', () => {
    const claims = describeClaims(['products/alpha/backend/api.py'], ['py:product:alpha'], CLAIMS_CONTEXT, {
        watched_status: '',
        watched_digest: null,
    })
    assert.deepEqual(claims.by_file, [
        {
            targets: ['py:core', 'py:product:alpha', 'py:product:beta', 'py:product:gamma'],
            files: ['products/alpha/backend/api.py'],
        },
    ])
})

test('the claims of a run without a file list hold the sentinel and no attribution', () => {
    const claims = describeClaims([], 'ALL', null, { watched_status: '', watched_digest: null })
    assert.equal(claims.targets, 'ALL')
    assert.equal(claims.is_all, true)
    assert.equal(claims.by_file, null)
})
