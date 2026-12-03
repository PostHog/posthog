import { IconLock } from '@posthog/icons'
import { Badge, Text, ThreadItemAuthor, ThreadItemHeader, ThreadItemTimestamp } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import type { ChatMessage } from '../../types'

/** Who wrote a ticket message and when, with badges for a customer, the assistant, and a private note. */
export function QuillTicketMessageHeader({
    message,
    isCustomer,
}: {
    message: ChatMessage
    isCustomer: boolean
}): JSX.Element {
    const isAgent = message.authorType === 'AI'
    const isPrivate = !!message.isPrivate

    return (
        <ThreadItemHeader className="flex-wrap">
            <ThreadItemAuthor className="ph-no-capture truncate">{message.authorName}</ThreadItemAuthor>
            {isCustomer && <Badge>Customer</Badge>}
            {isAgent && <Badge variant="completed">AI</Badge>}
            {isPrivate && (
                <Badge variant={isAgent ? 'completed' : 'warning'}>
                    <IconLock />
                    Private note
                </Badge>
            )}
            {isAgent && message.confidence != null && (
                <Badge>{`${(message.confidence * 100).toFixed(0)}% confidence`}</Badge>
            )}
            <ThreadItemTimestamp dateTime={message.createdAt}>
                <TZLabel time={message.createdAt} />
            </ThreadItemTimestamp>
            {(message.version ?? 0) > 0 && (
                <Text size="xs" variant="muted" render={<span />}>
                    Edited
                </Text>
            )}
        </ThreadItemHeader>
    )
}
