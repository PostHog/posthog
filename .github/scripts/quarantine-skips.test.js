// Run with: node --test .github/scripts/quarantine-skips.test.js

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { quarantinedSkipNames } = require('./quarantine-skips')
const { liftReach } = require('./quarantine-lifts')

const TODAY = '2026-12-03'
const entry = (fields) => ({ id: 'product:batch-exports', mode: 'skip', expires: '2026-12-31', ...fields })
const file = (entries, version = 1) => JSON.stringify({ version, entries })

test('only an active pytest skip-mode product entry skips its product', () => {
    const cases = [
        ['active skip', [entry({})], ['batch-exports']],
        ['expires today', [entry({ expires: TODAY })], ['batch-exports']],
        ['expired', [entry({ expires: '2026-12-02' })], []],
        ['no expiry', [entry({ expires: undefined })], []],
        ['run mode', [entry({ mode: 'run' })], []],
        ['another runner', [entry({ runner: 'jest' })], []],
        ['a test, not a product', [entry({ id: 'posthog/test_x.py::test_y' })], []],
    ]
    for (const [name, entries, expected] of cases) {
        assert.deepEqual([...quarantinedSkipNames(file(entries), TODAY)], expected, name)
    }
    assert.deepEqual([...quarantinedSkipNames(file([entry({})], 2), TODAY)], [], 'unknown version')
})

test('a lift names the unit whose skip the head dropped, and an unreadable base widens', () => {
    const units = ['batch_exports', 'error_tracking']
    const base = new Set(['batch-exports', 'error-tracking'])
    assert.deepEqual(liftReach(units, base, new Set(['error-tracking'])), {
        format: 1,
        complete: true,
        targets: ['batch_exports'],
    })
    assert.deepEqual(liftReach(units, null, new Set()), { format: 1, complete: false, targets: [] })
})

test('the evidence writer stamps full commit ids and leaves no file when it refuses', () => {
    const fs = require('fs')
    const os = require('os')
    const path = require('path')
    const { writeStampedEvidence } = require('./postmono-evidence')
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'postmono-evidence-'))
    const out = path.join(dir, 'lifts.json')
    const sha = 'a'.repeat(40)
    assert.throws(() => writeStampedEvidence(out, { targets: [] }, { base: sha, head: 'abc123' }))
    assert.deepEqual(fs.readdirSync(dir), [])
    writeStampedEvidence(out, { targets: [] }, { base: sha, head: sha })
    assert.deepEqual(JSON.parse(fs.readFileSync(out, 'utf-8')), { targets: [], base: sha, head: sha })
    assert.deepEqual(fs.readdirSync(dir), ['lifts.json'])
})
