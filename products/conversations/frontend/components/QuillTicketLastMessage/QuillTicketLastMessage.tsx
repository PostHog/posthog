import { useValues } from 'kea'

import { Badge, Text, cn } from '@posthog/quill'

import { stripMarkdown } from 'lib/utils/markdown'
import { userLogic } from 'scenes/userLogic'

import type { Ticket } from '../../types'
import { assigneeSelectLogic } from '../Assignee/assigneeSelectLogic'
import { lastMessageByline } from './lastMessageByline'

function useLastMessageByline(ticket: Ticket): string | null {
    const { user } = useValues(userLogic)
    const { resolveAssignee } = useValues(assigneeSelectLogic)
    return lastMessageByline(ticket, user?.id ?? null, (userId) => {
        const author = resolveAssignee({ type: 'user', id: userId })
        return author?.type === 'user' ? author.user.first_name || author.user.email : null
    })
}

/** The latest message of a ticket row, held to two lines so every row is the same height. */
export function QuillTicketLastMessage({ ticket }: { ticket: Ticket }): JSX.Element {
    const byline = useLastMessageByline(ticket)
    const unread = ticket.unread_team_count > 0

    if (!ticket.last_message_text) {
        return (
            <Text size="xs" variant="muted" render={<span />}>
                –
            </Text>
        )
    }

    return (
        // h-10 holds two lines of text-sm, so a one-line message takes the same height as a long one.
        <div className="flex h-10 min-w-0 items-start gap-2">
            <Text
                size="sm"
                variant={unread ? 'default' : 'muted'}
                weight={unread ? 'medium' : 'normal'}
                render={<p />}
                className="m-0 line-clamp-2 min-w-0 flex-1 whitespace-normal break-words leading-5"
            >
                {byline && (
                    <span className={cn('font-medium text-foreground', byline === 'You' && 'text-success-foreground')}>
                        {`${byline}: `}
                    </span>
                )}
                {stripMarkdown(ticket.last_message_text)}
            </Text>
            {unread && (
                <Badge variant="info" aria-label={`${ticket.unread_team_count} unread`} className="mt-0.5 shrink-0">
                    {ticket.unread_team_count}
                </Badge>
            )}
        </div>
    )
}
