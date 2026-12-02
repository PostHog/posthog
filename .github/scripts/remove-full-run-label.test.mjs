import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, it } from 'node:test'
import { fileURLToPath } from 'node:url'

const EVENT_UPDATED_AT = '2026-12-02T10:00:00Z'

function fakeGh(directory, { historyFails, deleteDenied }) {
    const history = historyFails
        ? `echo 'gh: Server Error (HTTP 502)' >&2; exit 1`
        : `[ "$url" = 'repos/PostHog/posthog/issues/7/events?per_page=100' ] && [ "$paginate" = 1 ] && [ "$query" = '.[] | select(.event == "labeled" and .label.name == "run-ci-frontend") | .created_at' ] || { echo 'gh: Not Found (HTTP 404)' >&2; exit 1; }; cat '${directory}/history'`
    const removal = deleteDenied
        ? `echo 'gh: Resource not accessible by integration (HTTP 403)' >&2; exit 1`
        : `case "$url" in repos/PostHog/posthog/issues/7/labels/*) ;; *) echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;; esac
name="\${url##*/}"
grep -qx "$name" '${directory}/labels' || { echo 'gh: Label does not exist (HTTP 404)' >&2; exit 1; }
grep -vx "$name" '${directory}/labels' > '${directory}/labels.next'; mv '${directory}/labels.next' '${directory}/labels'`
    return `#!/bin/sh
method=GET url= query= paginate=0
while [ $# -gt 0 ]; do
    case "$1" in
    api) ;;
    --method) method="$2"; shift ;;
    --jq) query="$2"; shift ;;
    --paginate) paginate=1 ;;
    --silent) ;;
    *) url="$1" ;;
    esac
    shift
done
if [ "$method" = DELETE ]; then
${removal}
else
${history}
fi
`
}

function runWithFakeGh(t, { labels, labeledAt, historyFails = false, deleteDenied = false }) {
    const directory = mkdtempSync(join(tmpdir(), 'full-run-label-'))
    t.after(() => rmSync(directory, { recursive: true, force: true }))
    writeFileSync(join(directory, 'labels'), labels.map((label) => `${label}\n`).join(''))
    writeFileSync(join(directory, 'history'), labeledAt.map((time) => `${time}\n`).join(''))
    writeFileSync(join(directory, 'gh'), fakeGh(directory, { historyFails, deleteDenied }), { mode: 0o755 })
    const result = spawnSync(process.execPath, [fileURLToPath(new URL('./remove-full-run-label.mjs', import.meta.url))], {
        env: {
            PATH: `${directory}:/usr/bin:/bin`,
            GITHUB_REPOSITORY: 'PostHog/posthog',
            PR_NUMBER: '7',
            LABEL: 'run-ci-frontend',
            EVENT_UPDATED_AT,
        },
        encoding: 'utf-8',
        timeout: 5000,
    })
    const labelsAfter = readFileSync(join(directory, 'labels'), 'utf-8').split('\n').filter(Boolean)
    return { ...result, labelsAfter }
}

describe('remove-full-run-label', () => {
    for (const { name, scenario, labelsAfter, output } of [
        {
            name: 'removes a label added before the event this run reads',
            scenario: {
                labels: ['run-ci-frontend', 'team-devex'],
                labeledAt: ['2026-12-01T09:00:00Z', '2026-12-02T09:59:00Z'],
            },
            labelsAfter: ['team-devex'],
            output: 'Removed run-ci-frontend.',
        },
        {
            name: 'keeps a label added again after the event, such as after the other suite removed it',
            scenario: { labels: ['run-ci-frontend'], labeledAt: ['2026-12-02T09:59:00Z', '2026-12-02T10:01:00Z'] },
            labelsAfter: ['run-ci-frontend'],
            output: 'Kept run-ci-frontend',
        },
        {
            name: 'keeps a label added in the same second as the event',
            scenario: { labels: ['run-ci-frontend'], labeledAt: [EVENT_UPDATED_AT] },
            labelsAfter: ['run-ci-frontend'],
            output: 'Kept run-ci-frontend',
        },
        {
            name: 'removes the label when the label history cannot be read',
            scenario: { labels: ['run-ci-frontend'], labeledAt: [], historyFails: true },
            labelsAfter: [],
            output: 'Removed run-ci-frontend.',
        },
        {
            name: 'reports a label that an earlier run already removed',
            scenario: { labels: ['team-devex'], labeledAt: ['2026-12-02T09:59:00Z'] },
            labelsAfter: ['team-devex'],
            output: 'run-ci-frontend is already gone.',
        },
        {
            name: 'warns when the removal fails',
            scenario: { labels: ['run-ci-frontend'], labeledAt: ['2026-12-02T09:59:00Z'], deleteDenied: true },
            labelsAfter: ['run-ci-frontend'],
            output: '::warning::Could not remove the run-ci-frontend label.',
        },
    ]) {
        it(name, (t) => {
            const result = runWithFakeGh(t, scenario)
            assert.equal(result.status, 0, result.stderr)
            assert.deepEqual(result.labelsAfter, labelsAfter)
            assert.ok(result.stdout.includes(output), result.stdout)
        })
    }
})
