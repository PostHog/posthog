import type { Ticket } from '../../types'

/**
 * Names who wrote a ticket's latest message, as a chat inbox does, so a teammate can see at a glance whether
 * they replied. A customer's message has no byline: the ticket is waiting on the team.
 */
export function lastMessageByline(
    ticket: Pick<Ticket, 'last_message_from' | 'last_message_author_id'>,
    currentUserId: number | null,
    teammateName: (userId: number) => string | null
): string | null {
    switch (ticket.last_message_from) {
        case 'teammate': {
            const authorId = ticket.last_message_author_id
            if (authorId == null) {
                return 'Teammate'
            }
            return authorId === currentUserId ? 'You' : (teammateName(authorId) ?? 'Teammate')
        }
        case 'ai':
            return 'AI'
        case 'workflow':
            return 'Workflow'
        default:
            return null
    }
}
