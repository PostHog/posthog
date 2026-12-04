import { expectLogic } from 'kea-test-utils'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { ActiveCreation, runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { DebugChatSummary, debugReplayChatLogic } from './debugReplayChatLogic'

describe('debugReplayChatLogic', () => {
    let logic: ReturnType<typeof debugReplayChatLogic.build>
    let panel: ReturnType<typeof runnerPanelLogic.build>

    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
        logic = debugReplayChatLogic()
        logic.mount()
        panel = runnerPanelLogic({ panelId: MAX_SIDE_PANEL_ID })
    })

    afterEach(() => {
        logic?.unmount()
    })

    test.each<[string, ActiveCreation[], Record<string, string>, string | undefined]>([
        [
            'the task the panel creates for the debug prompt',
            [
                { streamKey: 'draft-1', handoffRequestId: 'request-2' },
                { streamKey: 'draft-1', taskId: 'task-1', runId: 'run-1' },
            ],
            { 'session-1': 'task-1' },
            undefined,
        ],
        [
            'no task when the user opens another chat from history',
            [{ streamKey: 'run-9', taskId: 'task-9' }],
            {},
            undefined,
        ],
        [
            'no task when the handoff fails before a later unrelated send',
            [{ streamKey: 'draft-2' }, { streamKey: 'draft-2', taskId: 'task-2', runId: 'run-2' }],
            {},
            'request-2',
        ],
        [
            'the task of a retry when an older request for the recording fails',
            [
                { streamKey: 'draft-2', handoffRequestId: 'request-2' },
                { streamKey: 'draft-2', taskId: 'task-2', runId: 'run-2' },
            ],
            { 'session-1': 'task-2' },
            'request-1',
        ],
        [
            'the handed-off task when the user sends another message while the handoff loads',
            [
                { streamKey: 'draft-3' },
                { streamKey: 'draft-3', taskId: 'task-3', runId: 'run-3' },
                { streamKey: 'draft-2', handoffRequestId: 'request-2' },
                { streamKey: 'draft-2', taskId: 'task-2', runId: 'run-2' },
            ],
            { 'session-1': 'task-2' },
            undefined,
        ],
        [
            'no task when the user leaves the pending run for another chat',
            [
                { streamKey: 'draft-1', handoffRequestId: 'request-2' },
                { streamKey: 'run-9', taskId: 'task-9', runId: 'run-9' },
            ],
            {},
            undefined,
        ],
    ])('remembers %s', (_, creations, expected, failedRequestId) => {
        logic.actions.debugChatRequested('session-1', 'request-2')
        if (failedRequestId) {
            logic.actions.debugChatRequestFailed(failedRequestId)
        }
        for (const creation of creations) {
            panel.actions.setActiveCreation(creation)
        }
        expect(logic.values.taskIdBySessionRecordingId).toEqual(expected)
    })

    test.each<[string, [number, Record<string, unknown>], DebugChatSummary | undefined, Record<string, string>]>([
        [
            'stores the summary of the latest run',
            [200, { id: 'task-1', latest_run: { id: 'run-1', status: 'completed', task_summary: ' Found it. ' } }],
            { summary: 'Found it.', runStatus: 'completed' },
            { 'session-1': 'task-1' },
        ],
        ['forgets a chat whose task was deleted', [404, { detail: 'Not found.' }], undefined, {}],
    ])('loading the summary %s', async (_, response, expectedSummary, expectedTasks) => {
        useMocks({ get: { '/api/projects/:team_id/tasks/:id/': () => response } })
        logic.actions.rememberDebugChat('session-1', 'task-1')

        await expectLogic(logic, () => {
            logic.actions.loadDebugChatSummary('session-1')
        }).toFinishAllListeners()

        expect(logic.values.debugChatSummaryBySessionRecordingId['session-1']).toEqual(expectedSummary)
        expect(logic.values.taskIdBySessionRecordingId).toEqual(expectedTasks)
    })
})
