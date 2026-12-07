import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import { chatQueueKey, type QueuedChat, restoreChatQueue } from './chatQueueStorage'
import { hogsV1Changes, hogsV1Commands, hogsV1Topic } from './generated/api'
import type { HogCommandReceiptApi, HogSnapshotApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { hogLogic } from './hogLogic'
import { hogsLogic } from './hogsLogic'
import { hogMessage, hogSnapshot, hogState, hogThread } from './hogTestFixtures'

jest.mock('./generated/api', () => ({
    ...jest.requireActual('./generated/api'),
    hogsV1Changes: jest.fn(),
    hogsV1Commands: jest.fn(),
    hogsV1Topic: jest.fn(),
}))

const project = MOCK_DEFAULT_TEAM.id

function snapshot(revision: number, mission: string, running: boolean): HogSnapshotApi {
    return hogSnapshot(
        hogState({ topic: { mission }, threads: [hogThread('ask', { messages: [hogMessage('ask')] })] }),
        { revision, live: { threads: running ? ['ask'] : [], tasks: [] } }
    )
}

function queued(text: string): QueuedChat {
    return {
        status: 'queued',
        envelope: {
            id: `${text}-command`,
            topic: 'hog',
            command: { kind: 'Chat', text, message_id: text, task_id: text },
        },
    }
}

describe('hogsLogic', () => {
    let changes: HogSnapshotApi[]
    let receipts: (id: string) => HogCommandReceiptApi

    beforeEach(() => {
        initKeaTests()
        sessionStorage.clear()
        let ids = 0
        Object.defineProperty(window.crypto, 'randomUUID', { value: () => `id-${++ids}`, configurable: true })
        changes = []
        receipts = (id) => ({ id, status: 'applied', topic: 'hog' })
        jest.mocked(hogsV1Changes).mockImplementation(async () => {
            const topics = changes
            changes = []
            return { topics, cursor: 1, more: false }
        })
        jest.mocked(hogsV1Commands).mockImplementation(async (_, { commands }) => ({
            results: commands.map((command) => receipts(command.id)),
        }))
    })

    afterEach(() => {
        jest.resetAllMocks()
    })

    it('holds a message sent during a reply, steers it on request, and sends the next one once the reply ends', async () => {
        changes = [snapshot(1, 'Study reports', true)]
        const logic = hogsLogic({ project })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setQueuedChat('hog', queued('first'))
        logic.actions.refresh()
        await expectLogic(logic).toFinishAllListeners()
        expect(hogsV1Commands).not.toHaveBeenCalled()
        expect(restoreChatQueue(chatQueueKey(project))).toEqual({ hog: queued('first') })

        logic.actions.steerQueuedChat('hog')
        await expectLogic(logic).toFinishAllListeners()
        expect(jest.mocked(hogsV1Commands).mock.calls.map(([, body]) => body.commands)).toEqual([
            [{ ...queued('first').envelope, steer: true }],
        ])
        expect(logic.values.queuedChats).toEqual({})

        logic.actions.setQueuedChat('hog', queued('second'))
        changes = [snapshot(2, 'Study reports', false)]
        logic.actions.refresh()
        await expectLogic(logic).toFinishAllListeners()
        expect(jest.mocked(hogsV1Commands).mock.calls.at(-1)?.[1].commands).toEqual([queued('second').envelope])
        expect(logic.values.queuedChats).toEqual({})
        expect(restoreChatQueue(chatQueueKey(project))).toEqual({})
        logic.unmount()
    })

    it('shows an accepted command from the refetched Hog and ignores an older poll afterwards', async () => {
        changes = [snapshot(1, 'Study reports', false)]
        jest.mocked(hogsV1Topic).mockResolvedValue(snapshot(2, 'Study invoices', false))
        const hog = hogLogic({ project, hog: 'hog' })
        hog.mount()
        const command = hogCommandLogic({ project, hog: 'hog', intent: 'mission' })
        command.mount()
        await expectLogic(hogsLogic({ project })).toFinishAllListeners()

        command.actions.runCommand({ kind: 'SetMission', mission: 'Study invoices', expected: 'Study reports' })
        await expectLogic(hogsLogic({ project })).toDispatchActions(['applied'])
        expect(hog.values.state?.topic.mission).toBe('Study invoices')
        expect(command.values).toMatchObject({ busy: false, error: null })

        hogsLogic({ project }).actions.received([snapshot(1, 'Study reports', false)])
        expect(hog.values.state?.topic.mission).toBe('Study invoices')
        command.unmount()
        hog.unmount()
    })

    it('keeps archive and deletion revisions when an older response arrives', async () => {
        changes = [snapshot(1, 'Study reports', false)]
        const logic = hogsLogic({ project })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        const archived = snapshot(2, 'Study reports', false)
        archived.state.archived = true
        logic.actions.applied(archived)
        logic.actions.received([snapshot(1, 'Older response', false)])
        expect(logic.values.hogs).toEqual({})
        expect(logic.values.archivedHogs.hog.revision).toBe(2)

        const deleted = snapshot(3, 'Study reports', false)
        deleted.state.deleted = true
        logic.actions.received([deleted])
        logic.actions.applied(archived)
        expect(logic.values.hogs).toEqual({})
        expect(logic.values.archivedHogs).toEqual({})
        logic.unmount()
    })

    it('shows the reason for a rejected command and retries it under the same command ID', async () => {
        changes = [snapshot(1, 'Study reports', false)]
        receipts = (id) => ({ id, status: 'rejected', reason: 'The mission changed. Reload and try again.' })
        const hog = hogLogic({ project, hog: 'hog' })
        hog.mount()
        const command = hogCommandLogic({ project, hog: 'hog', intent: 'mission' })
        command.mount()
        await expectLogic(hogsLogic({ project })).toFinishAllListeners()

        command.actions.runCommand({ kind: 'SetMission', mission: 'Study invoices', expected: 'Study reports' })
        await expectLogic(command).toFinishAllListeners()
        expect(command.values).toMatchObject({ busy: false, error: 'The mission changed. Reload and try again.' })
        expect(hog.values.state?.topic.mission).toBe('Study reports')

        command.actions.runCommand({ kind: 'SetMission', mission: 'Study invoices', expected: 'Study reports' })
        await expectLogic(command).toFinishAllListeners()
        const [first, retry] = jest.mocked(hogsV1Commands).mock.calls.map(([, body]) => body.commands[0].id)
        expect(retry).toBe(first)
        command.unmount()
        hog.unmount()
    })
})
