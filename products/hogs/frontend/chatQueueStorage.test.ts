import { getCurrentTeamId, getCurrentTeamIdOrNone, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'

import { chatQueueKey, type QueuedChat, restoreChatQueue, saveChatQueue } from './chatQueueStorage'

jest.mock('lib/utils/getAppContext', () => ({
    getCurrentTeamId: jest.fn(),
    getCurrentTeamIdOrNone: jest.fn(),
    getCurrentUserIdOrNone: jest.fn(),
}))

it('recovers an interrupted send under its original user and project with the same command identity', () => {
    jest.mocked(getCurrentUserIdOrNone).mockReturnValue('user-one')
    jest.mocked(getCurrentTeamIdOrNone).mockReturnValue(7)
    jest.mocked(getCurrentTeamId).mockReturnValue(7)
    const key = chatQueueKey(7)!
    const chat: QueuedChat = {
        status: 'sending',
        envelope: {
            id: 'command',
            topic: 'hog',
            command: { kind: 'Chat', message_id: 'message', task_id: 'task', text: 'Send this once' },
        },
    }
    const legacyKey = key.replace('hogs.queued-chat', 'meep.queued-chat')
    sessionStorage.setItem(legacyKey, JSON.stringify({ hog: chat }))
    expect(chatQueueKey(8)).toBeNull()
    jest.mocked(getCurrentUserIdOrNone).mockReturnValue('user-two')
    expect(restoreChatQueue(chatQueueKey(7))).toEqual({})
    jest.mocked(getCurrentUserIdOrNone).mockReturnValue(null)
    expect(chatQueueKey(7)).toBeNull()
    jest.mocked(getCurrentUserIdOrNone).mockReturnValue('user-one')
    expect(restoreChatQueue(chatQueueKey(7))).toEqual({ hog: { ...chat, status: 'queued' } })
    expect(sessionStorage.getItem(legacyKey)).toBeNull()
    saveChatQueue(key, {})
    expect(restoreChatQueue(key)).toEqual({})
})
