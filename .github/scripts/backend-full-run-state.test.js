// Run with: node --test .github/scripts/backend-full-run-state.test.js

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { fullRunState, latestQueueEntry, queueTargetBranches, FULL_RUN_EXTERNAL_ID, GATE_APP_ID } = require('./backend-full-run-state')

const gateCheck = (conclusion, completedAt, externalId = FULL_RUN_EXTERNAL_ID) => ({
    conclusion,
    externalId,
    completedAt,
})
const commitWith = (...checks) => commitFromApp(GATE_APP_ID, ...checks)
const commitFromApp = (appId, ...checks) => ({
    checkSuites: { nodes: [{ app: { databaseId: appId }, checkRuns: { nodes: checks } }] },
})
const queueEntry = (state, stateChangedAt) => ({ state, stateChangedAt })

const pullRequest = ({ commits = [], replacedHeads = [] }) => ({
    commits: { nodes: commits.map((commit) => ({ commit })) },
    timelineItems: { nodes: replacedHeads.map((beforeCommit) => ({ beforeCommit })) },
})

test('a full run counts as passed only when its gate check succeeded and no queue kick came after it', () => {
    const passed = gateCheck('SUCCESS', '2026-11-10T10:00:00Z')
    const cases = [
        ['no gate check yet', {}, false, false],
        ['a passed full run', { commits: [commitWith(passed)] }, true, false],
        [
            'a passed full run on a head a force-push replaced',
            { replacedHeads: [commitWith(passed), null] },
            true,
            false,
        ],
        [
            'a passed full run whose suite app an app token reads as null',
            { commits: [{ checkSuites: { nodes: [{ app: null, checkRuns: { nodes: [passed] } }] } }] },
            true,
            false,
        ],
        [
            'a passed full run posted by an app other than the gate',
            { commits: [commitFromApp(15368, passed)] },
            false,
            false,
        ],
        [
            'a cancelled full run',
            { commits: [commitWith(gateCheck('CANCELLED', '2026-11-10T10:00:00Z'))] },
            false,
            false,
        ],
        ['a failed full run', { commits: [commitWith(gateCheck('FAILURE', '2026-11-10T10:00:00Z'))] }, false, false],
        [
            'a passed selected run',
            { commits: [commitWith(gateCheck('SUCCESS', '2026-11-10T10:00:00Z', 'backend-matrix=partial'))] },
            false,
            false,
        ],
        [
            'a failed queue attempt after the pass',
            { commits: [commitWith(passed)], queue: queueEntry('FAILED', '2026-11-10T11:00:00Z') },
            false,
            true,
        ],
        [
            'a failed queue attempt after the pass, timed in epoch milliseconds',
            { commits: [commitWith(passed)], queue: queueEntry('FAILED', Date.parse('2026-11-10T11:00:00Z')) },
            false,
            true,
        ],
        ['a failed queue attempt with no pass', { queue: queueEntry('FAILED', '2026-11-10T11:00:00Z') }, false, true],
        ['a failed queue attempt with no pass and no failure time', { queue: queueEntry('FAILED', null) }, false, true],
        [
            'a failed queue attempt before a later pass',
            {
                commits: [commitWith(passed), commitWith(gateCheck('SUCCESS', '2026-11-10T12:00:00Z'))],
                queue: queueEntry('FAILED', '2026-11-10T11:00:00Z'),
            },
            true,
            false,
        ],
        [
            'a queue attempt still testing after the pass',
            { commits: [commitWith(passed)], queue: queueEntry('TESTING', '2026-11-10T11:00:00Z') },
            true,
            false,
        ],
        [
            'a cancelled queue attempt after the pass',
            { commits: [commitWith(passed)], queue: queueEntry('CANCELLED', '2026-11-10T11:00:00Z') },
            true,
            false,
        ],
    ]
    for (const [label, { queue = null, ...shape }, passedExpected, rearmedExpected] of cases) {
        assert.deepEqual(
            fullRunState(pullRequest(shape), queue),
            { passed: passedExpected, rearmedByQueueKick: rearmedExpected },
            label
        )
    }
})

test('a failed queue attempt after a pass with an unreadable failure time fails the lookup', () => {
    const passedPullRequest = pullRequest({ commits: [commitWith(gateCheck('SUCCESS', '2026-11-10T10:00:00Z'))] })
    for (const stateChangedAt of [null, '', 'not a time']) {
        assert.throws(() => fullRunState(passedPullRequest, queueEntry('FAILED', stateChangedAt)), /Unreadable/)
    }
})

test('a stacked layer reads its queue entry under its parent branch and master, and the latest change wins', () => {
    assert.deepEqual(queueTargetBranches('master'), ['master'])
    assert.deepEqual(queueTargetBranches(''), ['master'])
    assert.deepEqual(queueTargetBranches('feat/parent'), ['feat/parent', 'master'])

    const failed = queueEntry('FAILED', '2026-11-10T12:00:00Z')
    const queued = queueEntry('PENDING', '2026-11-10T11:00:00Z')
    const cases = [
        [[null, null], null],
        [[null, failed], failed],
        [[failed, null], failed],
        [[queued, failed], failed],
        [[failed, queued], failed],
    ]
    for (const [entries, expected] of cases) {
        assert.equal(latestQueueEntry(entries), expected, JSON.stringify(entries))
    }
})

test('the stage follows the order postmono.toml assumes and reads the history only for a ready run', async () => {
    const { resolveStage } = require('./backend-full-run-state')
    const pr = { event: 'pull_request', labels: [], headRef: 'feat/x', draft: false, killSwitch: false }
    const passed = async () => ({ passed: true, rearmedByQueueKick: false })
    const cases = [
        ['schedule', { ...pr, event: 'schedule' }, 'master', false],
        ['label beats queue and switch', { ...pr, labels: ['run-ci-backend'], headRef: 'trunk-merge/1', killSwitch: true }, 'forced', false],
        ['queue beats switch', { ...pr, headRef: 'trunk-merge/1', killSwitch: true }, 'queue', false],
        ['switch beats draft', { ...pr, killSwitch: true, draft: true }, 'unnarrowed', false],
        ['draft', { ...pr, draft: true }, 'draft', false],
        ['queue-gate switch', { ...pr, queueGateDisabled: true }, 'recovery', false],
        ['ready after a full pass', pr, 'ready', true],
    ]
    for (const [name, input, stage, fullPass] of cases) {
        let reads = 0
        const readHistory = async () => {
            reads += 1
            return passed()
        }
        const resolved = await resolveStage({ ...input, readHistory })
        assert.deepEqual([resolved.stage, resolved.fullPass], [stage, fullPass], name)
        assert.equal(reads, stage === 'ready' ? 1 : 0, `${name}: history reads`)
    }
    const failed = await resolveStage({ ...pr, readHistory: async () => null })
    const rearmed = await resolveStage({ ...pr, readHistory: async () => ({ passed: false, rearmedByQueueKick: true }) })
    assert.deepEqual([failed.stage, rearmed.stage], ['recovery', 'recovery'])
})

test('operator skips match a product only by its dashed name', () => {
    const { operatorSkips } = require('./backend-full-run-state')
    const skips = operatorSkips(['batch_exports', 'error_tracking'], 'batch-exports, error_tracking, nope', new Set(['error-tracking']))
    assert.deepEqual(skips, { batch_exports: 'SKIP_PRODUCT_TESTS', error_tracking: 'quarantined' })
})

test('every stage the resolver names is a stage in postmono.toml', () => {
    const fs = require('fs')
    const path = require('path')
    const policy = fs.readFileSync(path.join(__dirname, '../../postmono.toml'), 'utf-8')
    const stages = new Set([...policy.matchAll(/^name = "([a-z_]+)"$/gm)].map((match) => match[1]))
    const source = fs.readFileSync(path.join(__dirname, 'backend-full-run-state.js'), 'utf-8')
    const named = [...source.matchAll(/stage: '([a-z_]+)'/g)].map((match) => match[1])
    assert.ok(named.length >= 7)
    for (const stage of named) {
        assert.ok(stages.has(stage), `${stage} is no stage in postmono.toml`)
    }
})
