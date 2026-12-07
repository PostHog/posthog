// Run with: node --test .github/scripts/turbo-discover-selection.test.js
//
// Covers the backend test selection verdict: which Django tests run, how many shards
// they get, and which products stay in the matrix. All three read one decision, so a
// branch that regresses here silently changes what a PR is gated on.

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const {
    productsReachedByFiles,
    decideJsonTargets,
    decideProductChange,
    decideSelection,
    decideSelectionWithShadow,
    deletedProductPythonFiles,
    isDagsterOnlyLegacyEdit,
    listChangedFiles,
    narrowedProducts,
    parseWatchedAnswer,
    productCascadeMatrix,
    productCascadePhase,
    productsWithUndeclaredInputChanges,
    selectedShards,
} = require('./turbo-discover')

const segments = (extra) => ({ core: [], poe: [], temporal: [], compat: [], ...extra })

const selectionFixture = (extra) => ({
    changed_file_count: 3,
    ast: { full_run_reasons: [] },
    combined: {
        count: 2,
        products: [],
        segments: segments({ core: ['posthog/models/test_a.py'] }),
    },
    durations: {
        total_seconds: 90000,
        selected_seconds: 120,
        skipped_seconds: 4500,
        narrowable_baseline_seconds: 4600,
        selected_django_seconds: 80,
        selected_product_seconds: 40,
        selected_seconds_by_segment: { core: 0, poe: 0, temporal: 0 },
    },
    ...extra,
})

// A legacy-diff PR that the selector narrowed — the case every branch below departs from.
const decide = (overrides) =>
    decideSelection({
        applies: true,
        disabled: false,
        draft: false,
        legacyChanged: true,
        runLegacy: true,
        runLegacyReason: 'legacy_changed',
        selection: selectionFixture(),
        ...overrides,
    })

test('a run that does not select leaves an empty mode for every consumer to default on', () => {
    for (const overrides of [{ applies: false }, { runLegacy: false, runLegacyReason: '' }]) {
        const decision = decide(overrides)
        assert.equal(decision.mode, '')
        assert.equal(decision.narrowed, null)
        assert.equal(decision.segment_shards, null)
        assert.equal(decision.changed_file_count, null)
    }
})

test('a ready PR falls back to the full matrices and a draft skips them', () => {
    assert.equal(decide({ disabled: true }).mode, 'full')
    assert.equal(decide({ disabled: true, draft: true }).mode, 'skip')
})

test('each distrusted input has its own reason, so telemetry can tell them apart', () => {
    const cases = [
        [{ disabled: true }, 'disabled'],
        [{ runLegacyReason: 'contract_cascade' }, 'untrusted'],
        [{ runLegacyReason: 'schema' }, 'untrusted'],
        [{ selection: null }, 'selector_error'],
        [{ selection: selectionFixture({ ast: { full_run_reasons: ['posthog/settings/base.py'] } }) }, 'full_run_requested'],
        [{ selection: selectionFixture({ combined: { count: 0, products: [], segments: segments() } }) }, 'empty_selection'],
        [
            {
                dagsterOnlyLegacyEdit: true,
                selection: selectionFixture({
                    snob: { status: 'error' },
                    combined: { count: 0, products: [], segments: segments() },
                }),
            },
            'empty_selection',
        ],
        // Django renders this template, and the selector has no rule for it, so it selects no test.
        [
            {
                dagsterOnlyLegacyEdit: isDagsterOnlyLegacyEdit(['posthog/dags/backfill.py', 'posthog/templates/llms_txt.md'], () => true),
                selection: selectionFixture({
                    snob: { status: 'ok' },
                    combined: { count: 0, products: [], segments: segments() },
                }),
            },
            'empty_selection',
        ],
        [{ selection: selectionFixture({ durations: { total_seconds: 0, selected_seconds: 0, skipped_seconds: 0 } }) }, 'no_durations'],
        [{ selection: selectionFixture({ durations: undefined }) }, 'no_durations'],
    ]
    for (const [overrides, reason] of cases) {
        const decision = decide(overrides)
        assert.equal(decision.skip_reason, reason)
        assert.equal(decision.narrowed, false)
        assert.equal(decision.mode, 'full')
        assert.equal(decision.core_files, '')
        assert.equal(decision.run_poe, false)
        assert.equal(decision.run_temporal, false)
    }
})

test('a ready PR runs the subset in place of a full run that the merge queue or an earlier pass covers', () => {
    const requested = selectionFixture({ ast: { full_run_reasons: ['conftest.py'] }, snob: { status: 'ok' } })
    const emptySelection = selectionFixture({ combined: { count: 0, products: [], segments: segments() } })
    const cascade = (runLegacyReason, extra) => ({
        legacyChanged: false,
        runLegacyReason,
        selection: selectionFixture({ snob: { status: 'ok' } }),
        diffProducts: ['tasks'],
        productCascadePhase: 3,
        queueKickStateRead: true,
        ...extra,
    })
    const cases = [
        [cascade('non_isolated_product'), 'selected', '', 'product_cascade'],
        [cascade('non_isolated_product', { fullRunAlreadyPassed: false }), 'selected', '', 'product_cascade'],
        [cascade('contract_cascade', { selection: requested }), 'selected', '', 'product_cascade'],
        [cascade('contract_cascade', { selection: requested, fullRunAlreadyPassed: false }), 'full', 'full_run_requested', ''],
        [cascade('contract_cascade', { productCascadePhase: 1 }), 'selected', '', ''],
        [cascade('contract_cascade', { selection: null }), 'full', 'selector_error', ''],
        [
            cascade('non_isolated_product', { selection: selectionFixture({ snob: { status: 'ok' }, combined: { count: 0, products: [], segments: segments() } }) }),
            'full',
            'empty_selection',
            '',
        ],
        [
            cascade('non_isolated_product', {
                selection: selectionFixture({ snob: { status: 'ok' }, combined: { count: 1, products: [], segments: segments({ temporal: ['posthog/temporal/tests/test_c.py'] }) } }),
            }),
            'selected',
            '',
            'product_cascade',
        ],
        [cascade('contract_cascade', { selection: selectionFixture({ snob: { status: 'error' } }) }), 'full', 'selector_error', ''],
        [
            cascade('contract_cascade', { selection: selectionFixture({ snob: { status: 'ok' }, durations: undefined }) }),
            'full',
            'no_durations',
            '',
        ],
        [cascade('non_isolated_product', { productCascadePhase: null }), 'full', 'untrusted', ''],
        [cascade('contract_cascade', { queueGateDisabled: true }), 'full', 'untrusted', ''],
        [cascade('contract_cascade', { diffProducts: null }), 'full', 'untrusted', ''],
        [cascade('contract_cascade', { fullRunAlreadyPassed: false, queueKickRearmed: true }), 'full', 'untrusted', ''],
        [cascade('contract_cascade', { fullRunAlreadyPassed: false, queueKickStateRead: false }), 'full', 'untrusted', ''],
        [
            cascade('contract_cascade', { productCascadePhase: 1, selection: null, queueKickStateRead: false }),
            'full',
            'selector_error',
            '',
        ],
        [cascade('contract_cascade', { draft: true }), 'skip', 'untrusted', ''],
        [cascade('contract_cascade', { disabled: true }), 'full', 'disabled', ''],
        [cascade('schema'), 'full', 'untrusted', ''],
        [cascade('lib_cascade'), 'full', 'untrusted', ''],
        [{ selection: requested }, 'selected', '', 'full_run_requested'],
        [{ selection: requested, fullRunAlreadyPassed: false }, 'full', 'full_run_requested', ''],
        [{ selection: emptySelection }, 'full', 'empty_selection', ''],
        [{ disabled: true }, 'full', 'disabled', ''],
    ]
    for (const [overrides, mode, skipReason, waivedReason] of cases) {
        const decision = decide({ fullRunAlreadyPassed: true, ...overrides })
        const label = JSON.stringify(overrides)
        assert.equal(decision.mode, mode, label)
        assert.equal(decision.skip_reason, skipReason, label)
        assert.equal(decision.waived_full_run_reason, waivedReason, label)
    }
})

test('the kill switch wins over a selection the selector was happy with', () => {
    // Ordered first on purpose: flipping it during an incident must not depend on why
    // the run would otherwise have been trusted.
    assert.equal(decide({ disabled: true, runLegacyReason: 'contract_cascade' }).skip_reason, 'disabled')
})

test('a fallback still reports the counts the selector produced', () => {
    const decision = decide({ selection: selectionFixture({ ast: { full_run_reasons: ['a', 'b'] } }) })
    assert.equal(decision.full_run_reasons_count, 2)
    assert.equal(decision.changed_file_count, 3)
    assert.equal(decision.selected_test_seconds, 120)
    assert.equal(decision.skipped_test_seconds, 4500)
    assert.equal(decision.selected_django_seconds, 80)
    assert.equal(decision.django_baseline_seconds, 4600)
    assert.equal(decision.selected_product_seconds, 40)
})

test('a selected run hands each matrix leg its own file list', () => {
    const decision = decide({
        selection: selectionFixture({
            combined: {
                count: 4,
                products: [],
                segments: {
                    core: ['posthog/models/test_a.py', 'posthog/clickhouse/test_b.py'],
                    poe: ['posthog/clickhouse/test_b.py'],
                    temporal: ['posthog/temporal/tests/test_c.py'],
                    compat: ['posthog/clickhouse/test_b.py'],
                },
            },
            durations: { total_seconds: 90000, selected_seconds_by_segment: { core: 5000, poe: 0, temporal: 900 } },
        }),
    })

    assert.equal(decision.mode, 'selected')
    assert.equal(decision.narrowed, true)
    assert.equal(decision.skip_reason, '')
    assert.equal(decision.core_files, 'posthog/models/test_a.py posthog/clickhouse/test_b.py')
    assert.equal(decision.poe_files, 'posthog/clickhouse/test_b.py')
    assert.equal(decision.temporal_files, 'posthog/temporal/tests/test_c.py')
    assert.equal(decision.compat_files, 'posthog/clickhouse/test_b.py')
    assert.equal(decision.run_poe, true)
    assert.equal(decision.run_temporal, true)
    assert.deepEqual(decision.segment_shards, { core: 12, poe: 1, temporal: 2 })
})

test('a selection with no temporal file does not start the temporal leg', () => {
    const decision = decide()
    assert.equal(decision.mode, 'selected')
    assert.equal(decision.run_poe, false)
    assert.equal(decision.run_temporal, false)
    assert.equal(decision.temporal_files, '')
})

test('a Dagster-only legacy edit that selects no Django test runs no Django leg', () => {
    const decision = decide({
        dagsterOnlyLegacyEdit: true,
        selection: selectionFixture({
            snob: { status: 'ok' },
            combined: { count: 0, products: [], segments: segments() },
        }),
    })
    assert.equal(decision.mode, 'selected')
    assert.equal(decision.narrowed, true)
    assert.equal(decision.skip_reason, '')
    assert.equal(decision.core_files, '')
    assert.equal(decision.run_poe, false)
    assert.equal(decision.run_temporal, false)
})

test('only Dagster Python that still exists counts as a Dagster-only legacy edit', () => {
    const exists = (file) => !file.includes('deleted')
    const cases = [
        [['posthog/dags/backfill.py'], true],
        [['posthog/dags/backfill.py', 'posthog/dags/README.md', 'products/foo/backend/bar.py'], true],
        [['posthog/dags/backfill.py', 'posthog/models/team.py'], false],
        [['posthog/dags/backfill.py', 'posthog/templates/llms_txt.md'], false],
        [['posthog/dags/schedule.yaml'], false],
        [['posthog/dags/deleted_job.py'], false],
        [undefined, false],
    ]
    for (const [changedFiles, expected] of cases) {
        assert.equal(isDagsterOnlyLegacyEdit(changedFiles, exists), expected, JSON.stringify(changedFiles))
    }
})

test('a product cascade gets the lowest phase that covers every file it changed', () => {
    const cases = [
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py'], 1],
        ['non_isolated_product', ['products/tasks/backend/tests/__snapshots__/test_api.ambr'], 1],
        ['non_isolated_product', ['products/tasks/backend/test/fixtures/run.json'], 3],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/warehouse_sources/backend/test/utils.py'], 3],
        ['non_isolated_product', ['products/tasks/backend/tests/conftest.py'], 3],
        ['non_isolated_product', ['products/tasks/backend/api_test.py'], 1],
        ['non_isolated_product', ['products/logs/backend/test/test_logs.jsonnd', 'products/logs/backend/test/test_api.py'], 3],
        ['contract_cascade', ['products/logs/backend/facade/contracts.py'], 2],
        [
            'non_isolated_product',
            [
                'products/tasks/backend/tests/test_models.py',
                'products/tasks/backend/facade/api.py',
                'products/tasks/frontend/Tasks.tsx',
                'frontend/src/scenes/Home.tsx',
                'products/tasks/backend/AGENTS.md',
            ],
            3,
        ],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/tasks/backend/facade/temporal_types.py'], 3],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/tasks/backend/prompts/plan.md'], 3],
        // Only product code reads skills, so a skills file other than Python cannot reach core.
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/tasks/skills/building-loops/SKILL.md'], 1],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/tasks/skills/x/scripts/run.py'], 3],
        ['contract_cascade', ['products/logs/backend/logic.py'], 2],
        ['contract_cascade', ['products/logs/backend/migrations/0002_add_column.py'], null],
        ['contract_cascade', ['products/logs/backend/facade/contracts.py', 'products/logs/backend/models.py'], null],
        ['non_isolated_product', ['products/tasks/backend/logic.py', 'products/tasks/backend/tests/test_logic.py'], 3],
        ['non_isolated_product', ['products/tasks/backend/models.py'], null],
        ['non_isolated_product', ['products/tasks/backend/models/task.py'], null],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'products/tasks/backend/migrations/0042_x.py'], null],
        ['non_isolated_product', ['products/tasks/backend/tests/test_api.py', 'tach.toml'], null],
        ['contract_cascade', ['products/logs/backend/facade/api.py', 'packages/owners-yaml/owners_yaml/resolve.py'], null],
        ['non_isolated_product', ['products/db_routing.yaml'], null],
        ['non_isolated_product', ['products/tasks/frontend/Tasks.tsx'], 3],
        ['schema', ['products/tasks/backend/tests/test_api.py'], null],
        ['legacy_changed', ['products/tasks/backend/tests/test_api.py'], null],
        ['non_isolated_product', undefined, null],
    ]
    for (const [reason, changedFiles, phase] of cases) {
        assert.equal(productCascadePhase(reason, changedFiles), phase, `${reason} ${JSON.stringify(changedFiles)}`)
    }
})

const cascadeSelection = (extra) => selectionFixture({ snob: { status: 'ok' }, ...extra })

// A ready product-only PR: Django runs only because a product cascaded into it.
const decideCascade = (overrides) =>
    decideSelectionWithShadow({
        applies: true,
        disabled: false,
        draft: false,
        legacyChanged: false,
        runLegacy: true,
        runLegacyReason: 'non_isolated_product',
        selection: cascadeSelection(),
        diffProducts: ['tasks'],
        ...overrides,
    })

test('after a failed queue attempt, only phase 1 product cascades select, and the rest report a shadow selection', () => {
    const noShadow = { shadow_mode: '', shadow_skip_reason: '', shadow_selection_size: null }
    const shadowed = { mode: 'full', skip_reason: 'untrusted', shadow_mode: 'selected', shadow_skip_reason: '', shadow_selection_size: 1 }
    const cases = [
        [{ productCascadePhase: 1 }, { mode: 'selected', skip_reason: '', would_trust_phase: 1, ...noShadow }],
        [
            { productCascadePhase: 1, runLegacyReason: 'contract_cascade' },
            { mode: 'selected', skip_reason: '', would_trust_phase: 1, ...noShadow },
        ],
        [
            { productCascadePhase: 1, selection: cascadeSelection({ combined: { count: 0, products: [], segments: segments() } }) },
            { mode: 'selected', skip_reason: '', core_files: '', would_trust_phase: 1, ...noShadow },
        ],
        [{ productCascadePhase: 2, runLegacyReason: 'contract_cascade' }, { ...shadowed, would_trust_phase: 2 }],
        [{ productCascadePhase: 3 }, { ...shadowed, would_trust_phase: 3 }],
        [
            { productCascadePhase: 3, selection: cascadeSelection({ ast: { full_run_reasons: ['conftest.py'] } }) },
            { ...shadowed, would_trust_phase: 3, shadow_mode: 'full', shadow_skip_reason: 'full_run_requested', shadow_selection_size: null },
        ],
        [{ productCascadePhase: null }, { mode: 'full', skip_reason: 'untrusted', would_trust_phase: null, ...noShadow }],
        [
            { productCascadePhase: 1, runLegacyReason: 'schema' },
            { mode: 'full', skip_reason: 'untrusted', would_trust_phase: 1, shadow_mode: 'full', shadow_skip_reason: 'untrusted' },
        ],
        [
            { productCascadePhase: 1, selection: cascadeSelection({ ast: { full_run_reasons: ['products/tasks/backend/tests/conftest.py'] } }) },
            { mode: 'full', skip_reason: 'full_run_requested', would_trust_phase: 1, ...noShadow },
        ],
        [{ productCascadePhase: 1, selection: null }, { mode: 'full', skip_reason: 'selector_error', would_trust_phase: 1, ...noShadow }],
        [
            { productCascadePhase: 1, selection: cascadeSelection({ snob: { status: 'error' }, combined: { count: 0, products: [], segments: segments() } }) },
            { mode: 'full', skip_reason: 'selector_error', would_trust_phase: 1, ...noShadow },
        ],
        [
            { productCascadePhase: 3, selection: cascadeSelection({ snob: { status: 'error' } }) },
            { ...shadowed, would_trust_phase: 3, shadow_mode: 'full', shadow_skip_reason: 'selector_error', shadow_selection_size: null },
        ],
        [{ productCascadePhase: 1, draft: true, selection: null }, { mode: 'skip', skip_reason: 'selector_error', ...noShadow }],
        [{ productCascadePhase: 1, disabled: true }, { mode: 'full', skip_reason: 'disabled', ...noShadow }],
        [
            { productCascadePhase: 3, trustedProductCascadePhase: 3 },
            { mode: 'selected', skip_reason: '', would_trust_phase: 3, ...noShadow },
        ],
    ]
    for (const [overrides, expected] of cases) {
        const decision = decideCascade({ queueKickRearmed: true, ...overrides })
        for (const [key, value] of Object.entries(expected)) {
            assert.equal(decision[key], value, `${key} for ${JSON.stringify(overrides)}`)
        }
    }
})

test('a changed non-Python test input selects its own product, and a skills file every product that reads it', () => {
    const allProducts = new Set(['access-control', 'context-layer', 'replay-vision', 'signals', 'skills', 'tasks', 'workflows'])
    const cases = [
        [['products/access_control/backend/tests/__snapshots__/test_access_control.ambr'], ['access-control']],
        [['products/signals/skills/authoring-scouts/SKILL.md'], ['signals', 'skills', 'tasks']],
        [['products/context_layer/skills/context-layer-dreaming/SKILL.md'], ['context-layer', 'skills', 'tasks']],
        [
            ['products/replay_vision/skills/exploring-replay-vision-observations/SKILL.md'],
            ['replay-vision', 'signals', 'skills', 'tasks'],
        ],
        [['products/replay_vision/skills/creating-replay-vision-scanners/SKILL.md'], ['replay-vision', 'skills', 'tasks']],
        [['products/workflows/skills/building-workflows/SKILL.md'], ['skills', 'tasks', 'workflows']],
        [['products/signals/backend/AGENTS.md'], []],
        [['products/signals/backend/reviewer/prompts/core.md'], ['signals']],
        [['products/signals/mcp/prompts/query-signals.md'], ['signals']],
        [['products/signals/frontend/prompts/hint.md'], []],
        [['products/signals/frontend/Scouts.tsx'], []],
        [['products/signals/backend/__pycache__/models.cpython-312.pyc'], []],
        [['products/unregistered/backend/fixtures/rows.json'], []],
        [['posthog/test/__snapshots__/test_team.ambr'], []],
    ]
    for (const [changedFiles, expected] of cases) {
        assert.deepEqual(
            productsWithUndeclaredInputChanges(changedFiles, allProducts),
            expected,
            JSON.stringify(changedFiles)
        )
    }
})

test('applies the full-matrix budget to the selected seconds of each segment', () => {
    // Work budget per shard is (target wall - segment overhead), same as the full
    // matrix: Core ceil(5000 / (720 - 295)) = 12, Temporal ceil(900 / (720 - 182)) = 2.
    // POE floors at 1 despite nothing selected.
    const selection = { durations: { selected_seconds_by_segment: { core: 5000, poe: 0, temporal: 900 } } }
    assert.deepEqual(selectedShards(selection), { core: 12, poe: 1, temporal: 2 })
})

test('shard counts floor at one, below the full-run minimum of three, and cap at the maximum', () => {
    const small = { durations: { selected_seconds_by_segment: { core: 30, poe: 30, temporal: 30 } } }
    assert.deepEqual(selectedShards(small), { core: 1, poe: 1, temporal: 1 })
    assert.equal(selectedShards({ durations: { selected_seconds_by_segment: { core: 10_000_000 } } }).core, 50)
})

test('shard counts degrade to one per segment on missing or malformed selector output', () => {
    for (const selection of [{}, { durations: {} }, { durations: { selected_seconds_by_segment: { core: 'wat' } } }]) {
        assert.deepEqual(selectedShards(selection), { core: 1, poe: 1, temporal: 1 })
    }
})

const products = ['batch-exports', 'logs', 'signals', 'tasks', 'warehouse-sources']

test('keeps the must-run set plus what the selector reached, in product directory form', () => {
    const selection = { combined: { products: ['warehouse_sources', 'logs'] } }
    assert.deepEqual(narrowedProducts(products, ['tasks'], selection), ['logs', 'tasks', 'warehouse-sources'])
})

test('a selection that reaches no product runs only the must-run set, which may be nothing', () => {
    assert.deepEqual(narrowedProducts(products, ['signals'], { combined: { products: [] } }), ['signals'])
    assert.deepEqual(narrowedProducts(products, [], { combined: { products: [] } }), [])
    assert.deepEqual(narrowedProducts(products, ['signals'], null), ['signals'])
})

test('a product cascade keeps the products its diff reached only when its subset runs or the merge queue gates it', () => {
    const narrowing = (overrides) =>
        productCascadeMatrix({
            products,
            diffProducts: ['tasks'],
            liftedProducts: ['signals'],
            runLegacyReason: 'non_isolated_product',
            selectionDecision: { mode: 'selected', waived_full_run_reason: 'product_cascade' },
            selection: { combined: { products: ['logs'] } },
            ...overrides,
        })
    const cases = [
        [{}, ['logs', 'signals', 'tasks']],
        [{ selectionDecision: { mode: 'selected', waived_full_run_reason: '' } }, ['logs', 'signals', 'tasks']],
        [{ selectionDecision: { mode: 'full', waived_full_run_reason: '' } }, null],
        [{ selectionDecision: { mode: 'skip', waived_full_run_reason: '' } }, null],
        [{ diffProducts: null }, null],
        [{ runLegacyReason: 'schema' }, null],
        [{ runLegacyReason: 'legacy_changed' }, null],
    ]
    for (const [overrides, expected] of cases) {
        assert.deepEqual(narrowing(overrides), expected, JSON.stringify(overrides))
    }
})

test('products outside the matrix are ignored', () => {
    const selection = { combined: { products: ['not_a_product'] } }
    assert.deepEqual(narrowedProducts(products, ['gone'], selection), [])
})

const JSON_TARGETS = [
    'posthog/hogql',
    'posthog/dags/tests/test_deletes.py',
    'posthog/tasks/test/test_usage_report.py',
    'products/batch_exports/backend/tests/test_hogql_source.py',
    'products/web_analytics/backend/hogql_queries',
]

const jsonTargets = (overrides) =>
    decideJsonTargets({
        targets: JSON_TARGETS,
        mode: 'selected',
        runLegacy: true,
        selectedTests: [],
        products: [],
        ...overrides,
    })

test('the events_json leg runs the whole list, a narrowed list, or nothing', () => {
    const cases = [
        [{ mode: '' }, null],
        [{ mode: 'full' }, null],
        [{ mode: 'skip' }, []],
        [
            { mode: '', skippedProducts: ['batch-exports'] },
            [
                'posthog/hogql',
                'posthog/dags/tests/test_deletes.py',
                'posthog/tasks/test/test_usage_report.py',
                'products/web_analytics/backend/hogql_queries',
            ],
        ],
        [
            {
                selectedTests: [
                    'posthog/hogql/test/test_query.py',
                    'posthog/hogql_queries/test/test_query_runner.py',
                    'posthog/api/test/test_team.py',
                    'products/web_analytics/backend/hogql_queries/test/test_stats_table.py',
                ],
                products: ['batch-exports'],
            },
            ['posthog/hogql/test/test_query.py', 'products/batch_exports/backend/tests/test_hogql_source.py'],
        ],
        [
            { selectedTests: ['posthog/hogql/test/test_query.py'], products: ['batch-exports'], draft: true },
            ['posthog/hogql/test/test_query.py'],
        ],
        [{ selectedTests: ['posthog/api/test/test_team.py'], products: ['logs'] }, []],
        [{ mode: '', runLegacy: false, products: ['surveys', 'web-analytics'] }, ['products/web_analytics/backend/hogql_queries']],
        [{ mode: '', runLegacy: false, products: ['surveys'] }, []],
        [
            { mode: 'full', skipReason: 'untrusted', runLegacyReason: 'non_isolated_product', diffProducts: ['web-analytics'] },
            ['products/web_analytics/backend/hogql_queries'],
        ],
        [{ mode: 'full', skipReason: 'untrusted', runLegacyReason: 'contract_cascade', diffProducts: ['tasks'] }, []],
        [{ mode: 'full', skipReason: 'untrusted', runLegacyReason: 'schema', diffProducts: ['tasks'] }, null],
        [{ mode: 'full', skipReason: 'disabled', runLegacyReason: 'non_isolated_product', diffProducts: ['tasks'] }, null],
        [{ mode: 'full', skipReason: 'untrusted', runLegacyReason: 'non_isolated_product', diffProducts: null }, null],
        [{ mode: 'full', doubled: true, products: ['batch-exports', 'web-analytics'] }, ['posthog/dags/tests/test_deletes.py']],
        [
            {
                mode: 'full',
                doubled: true,
                skipReason: 'untrusted',
                runLegacyReason: 'non_isolated_product',
                diffProducts: ['tasks'],
                products: ['batch-exports', 'web-analytics'],
            },
            ['posthog/dags/tests/test_deletes.py'],
        ],
        [{ mode: 'skip', doubled: true }, []],
        [{ mode: '', runLegacy: false, products: ['web-analytics'], doubled: true }, []],
        [{ doubled: true, selectedTests: ['posthog/hogql/test/test_query.py'], products: ['web-analytics'] }, []],
        [
            { doubled: true, selectedTests: ['posthog/dags/tests/test_deletes.py', 'posthog/hogql/test/test_query.py'] },
            ['posthog/dags/tests/test_deletes.py'],
        ],
    ]
    for (const [overrides, expected] of cases) {
        assert.deepEqual(jsonTargets(overrides), expected, JSON.stringify(overrides))
    }
})

// --- Isolation from Hoglint's watched answer ---

// One answer in `hoglint watched`'s format 2: canvas passes the level, and its closure adds a
// logic file its models import to its watched files. tasks fails the level, and error_tracking
// imports canvas.
const watchedAnswer = (extra) =>
    JSON.stringify({
        format: 2,
        hoglint: '0.3.0',
        engine: 'native-0',
        policy: '0',
        level: 'isolated',
        complete: true,
        problems: [],
        limits: [],
        groups: {
            canvas: {
                claimed: null,
                passes: true,
                reasons: [],
                watched: {
                    'products/canvas/backend/facade/api.py': 'structural: zone facade',
                    'products/canvas/backend/models.py': 'wiring-watched: ...',
                },
                closure: [
                    'products/canvas/backend/facade/api.py',
                    'products/canvas/backend/logic/sizing.py',
                    'products/canvas/backend/models.py',
                ],
            },
            tasks: { claimed: null, passes: false, reasons: ['has-facade: ...'], watched: {}, closure: [] },
        },
        graph: { canvas: [], error_tracking: ['canvas'], tasks: [] },
        ...extra,
    })

const readWatched = (text) => parseWatchedAnswer(text).watched

// The answer of a canvas that passes the level with this closure.
const canvasWithClosure = (closure) =>
    readWatched(watchedAnswer({ groups: { canvas: { claimed: null, passes: true, reasons: [], watched: {}, closure } } }))

// No product claims the level: Hoglint judges every one, and only a product that passes isolates.
// A product's set is Hoglint's closure, wider than its watched files.
test('only a product that passes the Isolated level is isolated, with its closure as its set', () => {
    const { graph, watched } = parseWatchedAnswer(watchedAnswer())
    assert.equal(watched.status, 'ok')
    assert.deepEqual([...watched.isolated], ['canvas'])
    assert.deepEqual([...watched.watched.get('canvas')].sort(), [
        'products/canvas/backend/facade/api.py',
        'products/canvas/backend/logic/sizing.py',
        'products/canvas/backend/models.py',
    ])
    assert.match(watched.digest, /^[0-9a-f]{16}$/)
    assert.deepEqual(graph, new Map([['canvas', []], ['error_tracking', ['canvas']], ['tasks', []]]))
})

// Each of these would otherwise read as "no watched file changed" and skip Django.
test('an answer hoglint could not complete, or one this script cannot read, isolates nothing', () => {
    const cases = [
        ['not json', 'unavailable'],
        [watchedAnswer({ format: 1 }), 'unavailable'],
        [JSON.stringify({ format: 2 }), 'unavailable'],
        [watchedAnswer({ groups: { canvas: { passes: true, closure: 'products/canvas/backend/facade/api.py' } } }), 'unavailable'],
        [watchedAnswer({ groups: { canvas: { passes: true, closure: [null] } } }), 'unavailable'],
        [watchedAnswer({ groups: { canvas: { passes: true, watched: { 'products/canvas/backend/facade/api.py': 'x' } } } }), 'unavailable'],
        [watchedAnswer({ complete: false, problems: ['wiring-watched: cannot read every item of ...'] }), 'incomplete'],
    ]
    for (const [text, status] of cases) {
        const read = readWatched(text)
        assert.equal(read.status, status, text.slice(0, 60))
        assert.equal(read.isolated.size, 0, text.slice(0, 60))
    }
})

// The graph answers who depends on a product whether or not the watched sets are complete; one
// this script cannot read is null, which callers widen on.
test('the product graph is read on its own, and an unreadable one is null', () => {
    const cases = [
        [watchedAnswer({ complete: false }), new Map([['canvas', []], ['error_tracking', ['canvas']], ['tasks', []]])],
        [watchedAnswer({ graph: undefined }), null],
        [watchedAnswer({ graph: { canvas: 'error_tracking' } }), null],
        [watchedAnswer({ format: 1 }), null],
        ['not json', null],
    ]
    for (const [text, graph] of cases) {
        assert.deepEqual(parseWatchedAnswer(text).graph, graph, text.slice(0, 60))
    }
})

const ALL_PRODUCTS = ['canvas', 'error-tracking', 'tasks']

// A products-only diff reaching canvas, the one isolated product of the answer above.
const decideCanvas = (overrides) =>
    decideProductChange({
        affectedProducts: ['canvas'],
        allProducts: ALL_PRODUCTS,
        watched: readWatched(watchedAnswer()),
        changedFiles: ['products/canvas/backend/logic/layout.py'],
        deletedFiles: new Set(),
        direct: false,
        dependentsOf: () => ['error-tracking'],
        ...overrides,
    })

test('an isolated product skips Django only when the diff leaves its watched set alone', () => {
    const cases = [
        // An unwatched file: the product's own suite is enough.
        [{}, { products: ['canvas'], runLegacy: false, runLegacyReason: '' }],
        // A watched file: Django runs, with the products that depend on it.
        [
            { changedFiles: ['products/canvas/backend/facade/api.py'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // A deleted file is in no set of the head tree, so the deletion itself counts.
        [
            {
                changedFiles: ['products/canvas/backend/logic/old_layout.py'],
                deletedFiles: new Set(['products/canvas/backend/logic/old_layout.py']),
            },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // A backend data file can change what a core test sees, and Turbo's Python-only inputs
        // report no product for it.
        [
            { affectedProducts: [], changedFiles: ['products/canvas/backend/logic/seed.json'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // So can a data file outside backend/ that backend code reads, and a product package.json
        // or turbo.json changes what Turbo selects.
        [
            { affectedProducts: [], changedFiles: ['products/canvas/packages/canvas_builder/manifest.json'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        [
            { affectedProducts: [], changedFiles: ['products/canvas/package.json'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        [
            { affectedProducts: [], changedFiles: ['products/canvas/turbo.json'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // A fixture under the product's tests is no data file: the product's own suite reads it.
        [
            { affectedProducts: [], changedFiles: ['products/canvas/backend/tests/fixture.json'] },
            { products: ['canvas'], runLegacy: false, runLegacyReason: '' },
        ],
        // No base to diff against: nothing says the watched set was left alone.
        [
            { changedFiles: null },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // A selecting PR run takes direct dependents only; the queue walks them all.
        [
            {
                changedFiles: ['products/canvas/backend/facade/api.py'],
                direct: true,
                dependentsOf: (seeds, { direct }) => (direct ? ['error-tracking'] : ['error-tracking', 'tasks']),
            },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // Without the cascade the dependents are unknown.
        [
            { changedFiles: ['products/canvas/backend/facade/api.py'], dependentsOf: () => null },
            { products: ALL_PRODUCTS, runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
    ]
    for (const [overrides, expected] of cases) {
        const { products, runLegacy, runLegacyReason } = decideCanvas(overrides)
        assert.deepEqual({ products, runLegacy, runLegacyReason }, expected, JSON.stringify(overrides))
    }
})

// Core imports canvas's models, and the models import a logic file. A core test runs that logic
// file too, so Hoglint puts it in the closure, and a change to it must run Django.
test('a product file in the closure runs Django, and a missing answer isolates nothing', () => {
    const cases = [
        ['products/canvas/backend/logic/sizing.py', true],
        ['products/canvas/backend/logic/layout.py', false],
    ]
    for (const [file, runLegacy] of cases) {
        assert.equal(decideCanvas({ changedFiles: [file] }).runLegacy, runLegacy, file)
    }
    const unread = readWatched('not json')
    assert.equal(unread.status, 'unavailable')
    assert.equal(decideCanvas({ watched: unread }).runLegacyReason, 'watched_unavailable')
})

// Turbo's affected query sees only a product's declared backend:test inputs, and a product's own
// turbo.json can narrow those, so a product file it reports no product for still reaches its product.
test('a changed product file reaches its product whatever Turbo reports, and frontend or test files skip Django', () => {
    const closed = canvasWithClosure(['products/canvas/__init__.py', 'products/canvas/backend/facade/api.py'])
    const cases = [
        // The product's root package runs before any of its modules.
        [
            { watched: closed, changedFiles: ['products/canvas/__init__.py'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        // A product turbo.json narrowed to its tests, with a watched edit Turbo no longer sees.
        [
            { changedFiles: ['products/canvas/turbo.json', 'products/canvas/backend/facade/api.py'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        [{ changedFiles: ['products/canvas/frontend/Canvas.tsx'] }, { products: [], runLegacy: false, runLegacyReason: '' }],
        [{ changedFiles: ['products/canvas/backend/AGENTS.md'] }, { products: [], runLegacy: false, runLegacyReason: '' }],
        // Markdown in a prompts/ directory is read at runtime, so it counts like any other product data file.
        [
            { changedFiles: ['products/canvas/backend/reviewer/prompts/core.md'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        [
            { changedFiles: ['products/canvas/mcp/prompts/query-canvas.md'] },
            { products: ['canvas', 'error-tracking'], runLegacy: true, runLegacyReason: 'contract_cascade' },
        ],
        [
            { changedFiles: ['products/canvas/backend/tests/test_layout.py'] },
            { products: ['canvas'], runLegacy: false, runLegacyReason: '' },
        ],
        [
            { changedFiles: ['products/canvas/backend/tests/__snapshots__/test_layout.ambr'] },
            { products: ['canvas'], runLegacy: false, runLegacyReason: '' },
        ],
    ]
    for (const [overrides, expected] of cases) {
        const { products, runLegacy, runLegacyReason } = decideCanvas({ affectedProducts: [], ...overrides })
        assert.deepEqual({ products, runLegacy, runLegacyReason }, expected, JSON.stringify(overrides.changedFiles))
    }
})

// The script adds productsWithUndeclaredInputChanges to the products decideProductChange picks,
// without setting runLegacy, so together they are the matrix.
test('a skills file other than Python runs the suites of the products that read it, and no Django', () => {
    const allProducts = new Set([...ALL_PRODUCTS, 'skills'])
    const cases = [
        [
            'products/tasks/skills/building-loops/SKILL.md',
            { products: [], runLegacy: false, runLegacyReason: '', readers: ['skills', 'tasks'] },
        ],
        // A skills script is Python that Turbo sees, and tasks is not isolated.
        [
            'products/tasks/skills/analyzing-task-runs/scripts/summarize.py',
            { products: ALL_PRODUCTS, runLegacy: true, runLegacyReason: 'non_isolated_product', readers: ['tasks'] },
        ],
    ]
    for (const [file, expected] of cases) {
        const { products, runLegacy, runLegacyReason } = decideCanvas({ affectedProducts: [], changedFiles: [file] })
        const readers = productsWithUndeclaredInputChanges([file], allProducts)
        assert.deepEqual({ products, runLegacy, runLegacyReason, readers }, expected, file)
    }
})

// Files directly under products/ run for every product, and settings read db_routing.yaml.
test('a change to a shared file directly under products/ runs every product and Django', () => {
    for (const file of ['products/__init__.py', 'products/conftest.py', 'products/db_routing.yaml']) {
        const { products, runLegacy, runLegacyReason } = decideCanvas({ affectedProducts: [], changedFiles: [file] })
        assert.deepEqual(
            { products, runLegacy, runLegacyReason },
            { products: ALL_PRODUCTS, runLegacy: true, runLegacyReason: 'products_root' },
            file
        )
    }
})

// A watched module runs every path it resolves through, wherever that lives, and Hoglint's closure
// names each one. The paths sit outside products/, where no other rule reaches the product, so the
// diff reaches canvas only through the symlink listing here.
// Each case: the files and symlinks the tree holds, the closure Hoglint gives the watched module,
// the changed path, and whether the diff deletes it.
const LINKED = 'products/canvas/backend/linked.py'
for (const { label, files = ['shared/impl.py'], links, closure, changed, deleted = false } of [
    {
        label: 'a changed target',
        links: [[LINKED, '../../../shared/impl.py']],
        closure: [LINKED, 'shared/impl.py'],
        changed: 'shared/impl.py',
    },
    // A deleted target leaves the link dangling, so the link must still name it.
    {
        label: 'a deleted target',
        links: [[LINKED, '../../../shared/impl.py']],
        closure: [LINKED, 'shared/impl.py'],
        changed: 'shared/impl.py',
        deleted: true,
    },
    {
        label: 'the deleted end of a two-hop chain',
        links: [[LINKED, '../../../shared/alias.py'], ['shared/alias.py', 'impl.py']],
        closure: [LINKED, 'shared/alias.py', 'shared/impl.py'],
        changed: 'shared/impl.py',
        deleted: true,
    },
    // Retargeting the middle link changes what the chain runs, while realpath names only the end.
    {
        label: 'a changed middle link',
        links: [[LINKED, '../../../shared/alias.py'], ['shared/alias.py', 'impl.py']],
        closure: [LINKED, 'shared/alias.py', 'shared/impl.py'],
        changed: 'shared/alias.py',
    },
    // The changed path is the directory symlink above the hop, not the hop itself.
    {
        label: 'a retargeted directory link on the way',
        links: [[LINKED, '../../../alias_dir/impl.py'], ['alias_dir', 'shared']],
        closure: [LINKED, 'alias_dir/impl.py', 'shared/impl.py'],
        changed: 'alias_dir',
    },
    {
        label: 'a changed file behind a directory link on the way',
        links: [[LINKED, '../../../alias_dir/impl.py'], ['alias_dir', 'shared']],
        closure: [LINKED, 'alias_dir/impl.py', 'shared/impl.py'],
        changed: 'shared/impl.py',
    },
    // The watched module is a regular file; only a directory on its path is a symlink.
    {
        label: 'a changed file under a symlinked product directory',
        links: [['products/canvas/backend/sub', '../../../shared']],
        closure: ['products/canvas/backend/sub/impl.py', 'shared/impl.py'],
        changed: 'shared/impl.py',
    },
]) {
    test(`${label} of a watched module runs Django`, () => {
        const root = fs.mkdtempSync(path.join(os.tmpdir(), 'links-'))
        for (const file of files) {
            fs.mkdirSync(path.join(root, path.dirname(file)), { recursive: true })
            fs.writeFileSync(path.join(root, file), '')
        }
        for (const [link, text] of links) {
            fs.mkdirSync(path.join(root, path.dirname(link)), { recursive: true })
            fs.symlinkSync(text, path.join(root, link))
        }
        execFileSync('git', ['init', '-q'], { cwd: root })
        execFileSync('git', ['add', '.'], { cwd: root })
        if (deleted) {
            fs.rmSync(path.join(root, changed))
        }
        const closed = canvasWithClosure(closure)
        // The selector loads Hoglint's answer only for a diff that reaches a product, so the change must reach it.
        assert.deepEqual(productsReachedByFiles([changed], ALL_PRODUCTS, root), ['canvas'])
        const previous = process.cwd()
        process.chdir(root)
        try {
            const deletedFiles = new Set(deleted ? [changed] : [])
            assert.equal(decideCanvas({ affectedProducts: [], watched: closed, changedFiles: [changed], deletedFiles }).runLegacy, true)
        } finally {
            process.chdir(previous)
            fs.rmSync(root, { recursive: true, force: true })
        }
    })
}

test('a symlink directly under products/ whose target changed runs every product and Django', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'loose-link-'))
    fs.mkdirSync(path.join(root, 'products'), { recursive: true })
    fs.mkdirSync(path.join(root, 'shared'), { recursive: true })
    fs.writeFileSync(path.join(root, 'shared/conftest.py'), '')
    fs.symlinkSync('../shared/conftest.py', path.join(root, 'products/conftest.py'))
    execFileSync('git', ['init', '-q'], { cwd: root })
    execFileSync('git', ['add', '.'], { cwd: root })
    const previous = process.cwd()
    process.chdir(root)
    try {
        const { products, runLegacy, runLegacyReason } = decideCanvas({ affectedProducts: [], changedFiles: ['shared/conftest.py'] })
        assert.deepEqual({ products, runLegacy, runLegacyReason }, { products: ALL_PRODUCTS, runLegacy: true, runLegacyReason: 'products_root' })
    } finally {
        process.chdir(previous)
        fs.rmSync(root, { recursive: true, force: true })
    }
})

// Without the listing a changed file may be any link's target, so every product is reached.
test('a failed listing of symlinks reaches every product', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'no-git-'))
    try {
        assert.deepEqual(productsReachedByFiles(['shared/whatever.py'], ALL_PRODUCTS, root), [...ALL_PRODUCTS].sort())
    } finally {
        fs.rmSync(root, { recursive: true, force: true })
    }
})

// Each case is an answer the diff cannot be judged by, so every product and Django run.
test('a missing answer, a failed level or a change to hoglint itself widens to every product', () => {
    const cases = [
        [{ watched: readWatched('not json') }, 'watched_unavailable'],
        [{ watched: readWatched(watchedAnswer({ complete: false })) }, 'watched_unavailable'],
        [{ affectedProducts: ['canvas', 'tasks'] }, 'non_isolated_product'],
        [{ changedFiles: ['products/canvas/backend/logic/layout.py', 'tools/hoglint/presets/posthog.toml'] }, 'watched_policy'],
        [{ changedFiles: ['products/canvas/backend/logic/layout.py', 'hoglint.toml'] }, 'watched_policy'],
        // A policy-only diff reaches no product, and still changes every watched set.
        [{ affectedProducts: [], watched: null, changedFiles: ['hoglint.toml'] }, 'watched_policy'],
        [{ affectedProducts: [], watched: null, changedFiles: ['tools/hoglint/presets/posthog.toml'] }, 'watched_policy'],
    ]
    for (const [overrides, reason] of cases) {
        const { products, runLegacy, runLegacyReason } = decideCanvas(overrides)
        assert.deepEqual({ products, runLegacy, runLegacyReason }, { products: ALL_PRODUCTS, runLegacy: true, runLegacyReason: reason }, reason)
    }
})

// git quotes a non-ASCII path in plain output ("products/canvas/backend/facade/pol\303\255cy.py").
// That string matches no watched file, so a change there would skip Django.
test('the diff lists a non-ASCII path as written, so it can match a watched file', () => {
    const changed = 'products/canvas/backend/facade/polícy.py'
    const deleted = 'products/canvas/backend/logic/cafés.py'
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'non-ascii-diff-'))
    const origCwd = process.cwd()
    const origBase = process.env.TURBO_SCM_BASE
    try {
        process.chdir(root)
        const git = (...args) => execFileSync('git', args, { encoding: 'utf-8' }).trim()
        git('init', '-q')
        git('config', 'user.email', 'test@example.com')
        git('config', 'user.name', 'test')
        git('config', 'commit.gpgsign', 'false')
        for (const file of [changed, deleted]) {
            fs.mkdirSync(path.dirname(file), { recursive: true })
            fs.writeFileSync(file, 'x = 1\n')
        }
        git('add', '.')
        git('commit', '-q', '-m', 'base')
        const base = git('rev-parse', 'HEAD')
        fs.writeFileSync(changed, 'x = 2\n')
        fs.rmSync(deleted)
        git('commit', '-q', '-am', 'head')

        assert.deepEqual(listChangedFiles(base, 'HEAD'), [changed, deleted])
        process.env.TURBO_SCM_BASE = base
        assert.deepEqual(deletedProductPythonFiles(), [deleted])
    } finally {
        process.chdir(origCwd)
        if (origBase === undefined) {
            delete process.env.TURBO_SCM_BASE
        } else {
            process.env.TURBO_SCM_BASE = origBase
        }
        fs.rmSync(root, { recursive: true, force: true })
    }
})
