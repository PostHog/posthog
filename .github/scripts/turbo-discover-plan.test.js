// Run with: node --test .github/scripts/turbo-discover-plan.test.js
//
// turbo-discover.js --plan turns PostMono's plan into the matrix outputs. These cases pin what the
// jobs downstream read: which products get a leg, the Django mode and files, and the events_json paths.

const test = require('node:test')
const assert = require('node:assert/strict')

const { runEnv, schedule } = require('./turbo-discover')

const TARGETS = ['posthog/hogql/test', 'posthog/api/test/test_event.py', 'products/alerts/backend/test', 'products/logs/backend']

function plan(stage, { units = {}, django = { verdict: 'unaffected' }, testless = [], reached = [] } = {}) {
    return { format: 1, stage, full_pass: false, reached, testless, inputs: {}, targets: { ...units, django } }
}

const RUN = { verdict: 'run', obligations: [{ kind: 'changed', witness: ['x'] }] }
const fullDjango = (kinds) => ({
    verdict: 'run',
    full: true,
    obligations: kinds.map((kind) => ({ kind, witness: ['x'] })),
    variants: { core: { run: 'full' }, temporal: { run: 'full' }, poe: { run: 'full' }, compat: { run: 'full' } },
})
const subsetDjango = (files) => ({
    verdict: 'run',
    full: false,
    obligations: [{ kind: 'selected', witness: ['x'] }],
    variants: Object.fromEntries(
        Object.entries(files).map(([variant, list]) => [variant, list.length ? { run: 'subset', files: list } : { run: 'deferred', later: ['queue'] }])
    ),
})

function run(p, env = {}, selection = null) {
    return schedule({
        plan: p,
        planner: 'postmono',
        env: runEnv({ GITHUB_EVENT_NAME: 'pull_request', ...env }),
        durations: null,
        productsScaled: false,
        ranNodeIds: {},
        jsonTargets: TARGETS,
        selection,
        digests: { plan: 'sha256:x' },
    })
}

const legs = (result) => result.matrix.flatMap((entry) => entry.legs.map((leg) => leg.product)).sort()

test('only run units with tests get a leg; skipped and testless units get none', () => {
    const units = { alerts: RUN, logs: { verdict: 'skipped', reason: 'quarantined' }, links: RUN, surveys: { verdict: 'deferred' } }
    const result = run(plan('ready', { units, testless: ['links'] }))
    assert.deepEqual(legs(result), ['alerts'])
})

test('the events_json paths follow the Django verdict', () => {
    const units = { alerts: RUN, logs: { verdict: 'skipped', reason: 'SKIP_PRODUCT_TESTS' } }
    const files = (result) => result.selection.json_targets_files
    // Full Django: every listed path less the skipped units' paths.
    assert.equal(files(run(plan('queue', { units, django: fullDjango(['run_all']) }))), 'posthog/hogql/test posthog/api/test/test_event.py products/alerts/backend/test')
    // Full only through a product cascade at ready: the reached units' paths, the rest goes to the queue.
    const cascade = plan('ready', { units, django: fullDjango(['unit_cascade']), reached: ['alerts'] })
    assert.equal(files(run(cascade)), 'products/alerts/backend/test')
    // The selector picking a subset next to the cascade keeps the waiver.
    const cascadeAndSelected = plan('ready', { units, django: fullDjango(['unit_cascade', 'selected']), reached: ['alerts'] })
    assert.equal(files(run(cascadeAndSelected)), 'products/alerts/backend/test')
    // A subset: the selector's legacy files under a listed path, plus the running units' paths.
    const selection = { combined: { tests: ['posthog/api/test/test_event.py', 'posthog/api/test/test_team.py', 'products/logs/backend/test_x.py'] } }
    const subset = plan('ready', { units, django: subsetDjango({ core: ['posthog/api/test/test_event.py'], temporal: [], poe: [], compat: [] }) })
    assert.equal(files(run(subset, {}, selection)), 'posthog/api/test/test_event.py products/alerts/backend/test')
    // Django deferred: the running units' paths, in mode `selected` so the rows are still built.
    const deferred = run(plan('ready', { units, django: { verdict: 'deferred' } }))
    assert.deepEqual([deferred.selection.mode, deferred.run_legacy, files(deferred)], ['selected', false, 'products/alerts/backend/test'])
    // A draft with no Django runs no events_json rows at all.
    const draft = run(plan('draft', { units, django: { verdict: 'deferred' } }), { PR_DRAFT: 'true' })
    assert.deepEqual([draft.selection.mode, files(draft)], ['skip', ''])
})

test('a whole Django run on an unselected stage reports the empty mode and records a full pass only when nothing was deferred', () => {
    const units = { alerts: RUN, logs: { verdict: 'deferred', later: ['queue'] } }
    const queue = run(plan('queue', { units: { alerts: RUN }, django: fullDjango(['run_all']) }))
    assert.deepEqual([queue.selection.mode, queue.matrix_scope], ['', 'full'])
    const ready = run(plan('ready', { units, django: fullDjango(['run_all']) }))
    assert.deepEqual([ready.selection.mode, ready.matrix_scope], ['full', 'partial'])
})

test('a pull request expects no Django rows for a subset that only the dropped poe leg would run', () => {
    const p = plan('ready', { django: subsetDjango({ core: [], temporal: [], poe: ['posthog/clickhouse/test/test_x.py'], compat: [] }) })
    assert.equal(run(p).expect_django, false)
    assert.equal(run(p, { GITHUB_EVENT_NAME: 'workflow_dispatch' }).expect_django, true)
})

test('a plan the matrix cannot run whole is refused', () => {
    const fullInSubset = { verdict: 'run', full: false, obligations: [], variants: { core: { run: 'full' } } }
    assert.throws(() => run(plan('ready', { django: fullInSubset })), /in full inside a subset run/)
    assert.throws(() => run(plan('ready', { django: { verdict: 'run', full: false, obligations: [], variants: { legacy: { run: 'full' } } } })), /no matrix row/)
})
