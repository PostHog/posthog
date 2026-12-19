import { IconExternal } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { Ticket } from '../../types'
import { channelIcon, channelLabel, getChannelThreadUrl } from '../Channels/ChannelsTag'

/** Where a ticket came in, on one line. A Slack ticket links out to its thread. */
export function QuillTicketChannel({ ticket }: { ticket: Ticket }): JSX.Element {
    const label = channelLabel(ticket.channel_source, ticket.channel_detail, ticket.email_to)
    const threadUrl = getChannelThreadUrl(ticket)

    if (threadUrl) {
        return (
            <Button
                variant="link-muted"
                size="sm"
                nativeButton={false}
                render={<LinkPrimitive to={threadUrl} target="_blank" />}
                tooltip="Open in Slack"
                className="max-w-full"
            >
                {channelIcon[ticket.channel_source]}
                <span className="truncate">{label}</span>
                <IconExternal />
            </Button>
        )
    }

    return (
        <Text size="xs" variant="muted" render={<span />} className="flex min-w-0 items-center gap-1.5" title={label}>
            <span className="flex shrink-0">{channelIcon[ticket.channel_source]}</span>
            <span className="truncate">{label}</span>
        </Text>
    )
}
