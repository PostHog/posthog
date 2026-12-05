import { lastMessageByline } from './lastMessageByline'

describe('lastMessageByline', () => {
    const teammateName = (userId: number): string | null => (userId === 2 ? 'Ana' : null)

    test.each([
        ['the customer wrote last', { last_message_from: 'customer' as const, last_message_author_id: null }, null],
        ['no public message yet', { last_message_from: null, last_message_author_id: null }, null],
        ['the viewer replied', { last_message_from: 'teammate' as const, last_message_author_id: 1 }, 'You'],
        ['a teammate replied', { last_message_from: 'teammate' as const, last_message_author_id: 2 }, 'Ana'],
        ['a former member replied', { last_message_from: 'teammate' as const, last_message_author_id: 9 }, 'Teammate'],
        ['the AI replied', { last_message_from: 'ai' as const, last_message_author_id: null }, 'AI'],
    ])('%s', (_name, ticket, expected) => {
        expect(lastMessageByline(ticket, 1, teammateName)).toBe(expected)
    })
})
