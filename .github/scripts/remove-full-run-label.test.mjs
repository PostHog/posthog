import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, it } from 'node:test'
import { fileURLToPath } from 'node:url'

const EVENT_UPDATED_AT = '2026-12-02T10:00:00Z'
const LABEL_URL = 'repos/PostHog/posthog/issues/7/labels/run-ci-frontend'

function runWithFakeGh(t, { labeledAt, eventsFail = false, deleteResult = 'ok' }) {
    const directory = mkdtempSync(join(tmpdir(), 'full-run-label-'))
    t.after(() => rmSync(directory, { recursive: true, force: true }))
    const calls = join(directory, 'calls')
    writeFileSync(calls, '')
    const events = eventsFail ? `echo 'HTTP 502' >&2; exit 1` : `printf '%s\\n' ${labeledAt.map((time) => `'${time}'`).join(' ')}`
    const removal = {
        ok: 'exit 0',
        gone: `echo 'gh: Label does not exist (HTTP 404)' >&2; exit 1`,
        denied: `echo 'gh: Resource not accessible by integration (HTTP 403)' >&2; exit 1`,
    }[deleteResult]
    writeFileSync(
        join(directory, 'gh'),
        `#!/bin/sh\ncase "$*" in\n*DELETE*) echo "$*" >> '${calls}'; ${removal} ;;\n*) ${events} ;;\nesac\n`,
        { mode: 0o755 }
    )
    const result = spawnSync(process.execPath, [fileURLToPath(new URL('./remove-full-run-label.mjs', import.meta.url))], {
        env: {
            PATH: directory,
            GITHUB_REPOSITORY: 'PostHog/posthog',
            PR_NUMBER: '7',
            LABEL: 'run-ci-frontend',
            EVENT_UPDATED_AT,
        },
        encoding: 'utf-8',
        timeout: 5000,
    })
    return { ...result, deletes: readFileSync(calls, 'utf-8').split('\n').filter(Boolean) }
}

describe('remove-full-run-label', () => {
    for (const { name, scenario, deleted, output } of [
        {
            name: 'removes a label added before the event this run reads',
            scenario: { labeledAt: ['2026-12-01T09:00:00Z', '2026-12-02T09:59:00Z'] },
            deleted: true,
            output: 'Removed run-ci-frontend.',
        },
        {
            name: 'keeps a label added again after the event, such as after the other suite removed it',
            scenario: { labeledAt: ['2026-12-02T09:59:00Z', '2026-12-02T10:01:00Z'] },
            deleted: false,
            output: 'Kept run-ci-frontend',
        },
        {
            name: 'removes the label when the label history cannot be read',
            scenario: { labeledAt: [], eventsFail: true },
            deleted: true,
            output: 'Removed run-ci-frontend.',
        },
        {
            name: 'reports a label that an earlier run already removed',
            scenario: { labeledAt: ['2026-12-02T09:59:00Z'], deleteResult: 'gone' },
            deleted: true,
            output: 'run-ci-frontend is already gone.',
        },
        {
            name: 'warns when the removal fails',
            scenario: { labeledAt: ['2026-12-02T09:59:00Z'], deleteResult: 'denied' },
            deleted: true,
            output: '::warning::Could not remove the run-ci-frontend label.',
        },
    ]) {
        it(name, (t) => {
            const result = runWithFakeGh(t, scenario)
            assert.equal(result.status, 0, result.stderr)
            assert.deepEqual(result.deletes, deleted ? [`api --method DELETE ${LABEL_URL} --silent`] : [])
            assert.match(result.stdout, new RegExp(output.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
        })
    }
})
