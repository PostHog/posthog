import { WorkflowRun } from './lifecycle'
import { pushRoundOf } from './pushRounds'

const run = (
    workflow: string,
    conclusion: string | null,
    startedAt: string,
    finishedAt: string | null,
    durationSeconds: number | null
): WorkflowRun => ({ workflow, conclusion, startedAt, finishedAt, durationSeconds, runId: null, runAttempt: 1 })

describe('pushRounds', () => {
    it.each([
        [
            'a no-op run days later does not extend the wall time',
            [
                run('CI', 'success', '2026-06-01T10:00:00Z', '2026-06-01T10:10:00Z', 600),
                run('CI', 'skipped', '2026-06-03T10:00:00Z', '2026-06-03T10:00:03Z', 3),
            ],
            600,
        ],
        [
            'a no-op run days earlier does not start the wall time',
            [
                run('E2E', 'skipped', '2026-06-01T10:00:00Z', '2026-06-01T10:00:03Z', 3),
                run('CI', 'success', '2026-06-04T10:00:00Z', '2026-06-04T10:10:00Z', 600),
            ],
            600,
        ],
        [
            'a push of only no-op runs has no wall time',
            [run('CI', 'skipped', '2026-06-01T10:00:00Z', '2026-06-01T10:00:02Z', 2)],
            null,
        ],
    ])('%s', (_name, runs, wallSeconds) => {
        const round = pushRoundOf('sha1', runs)
        expect(round).toMatchObject({ startedAt: '2026-06-01T10:00:00Z', wallSeconds })
    })
})
