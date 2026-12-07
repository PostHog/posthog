import type { ChatMessage } from '../../types'
import { type TimelineEntry, isContinuation } from './messageTimeline'

function message(overrides: Partial<ChatMessage> = {}): ChatMessage {
    return {
        id: 'm',
        content: 'Hi',
        authorType: 'human',
        authorName: 'Ana',
        createdBy: { id: 2 },
        createdAt: '2026-01-01T10:00:00Z',
        ...overrides,
    }
}

const previous: TimelineEntry = { kind: 'message', at: '2026-01-01T10:00:00Z', message: message() }

describe('isContinuation', () => {
    test.each([
        ['same author a minute later', previous, message({ createdAt: '2026-01-01T10:01:00Z' }), true],
        ['a different teammate', previous, message({ createdBy: { id: 3 }, authorName: 'Bo' }), false],
        ['the customer answering', previous, message({ authorType: 'customer', createdBy: null }), false],
        ['a private note after a public reply', previous, message({ isPrivate: true }), false],
        ['ten minutes later', previous, message({ createdAt: '2026-01-01T10:10:00Z' }), false],
        [
            'after an agent report',
            { kind: 'extra', at: '2026-01-01T10:00:00Z', extra: { at: '2026-01-01T10:00:00Z', element: <span /> } },
            message({ createdAt: '2026-01-01T10:01:00Z' }),
            false,
        ],
        ['the first entry', undefined, message(), false],
    ] as [string, TimelineEntry | undefined, ChatMessage, boolean][])('%s', (_name, before, next, expected) => {
        expect(isContinuation(before, next)).toBe(expected)
    })
})
