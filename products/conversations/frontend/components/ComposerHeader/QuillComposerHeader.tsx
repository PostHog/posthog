import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import type { TicketChannel } from '../../types'
import { getReplyDestination } from '../Channels/ChannelsTag'
import { ReplyIcon } from '../ReplyIcon/ReplyIcon'
import type { SimplifiedRepliesProps } from './ComposerHeader'

export function QuillComposerHeader({
    isPrivate,
    channel,
    recipient,
    statusLabel,
}: SimplifiedRepliesProps & { isPrivate: boolean; channel?: TicketChannel }): JSX.Element {
    const detail = isPrivate ? 'Only your team will see this' : recipient
    return (
        <div className="flex w-full min-w-0 items-center gap-2" data-attr="composer-header">
            <span className="flex text-sm">
                <ReplyIcon isPrivate={isPrivate} channel={channel} />
            </span>
            <span className="shrink-0 font-semibold text-foreground">
                {isPrivate ? 'Private note' : getReplyDestination(channel)}
            </span>
            {detail ? (
                <Tooltip>
                    <TooltipTrigger render={<span className="ph-no-capture min-w-0 truncate text-muted-foreground" />}>
                        {detail}
                    </TooltipTrigger>
                    <TooltipContent className="ph-no-capture">{detail}</TooltipContent>
                </Tooltip>
            ) : null}
            {statusLabel ? (
                <span className="ms-auto shrink-0 text-muted-foreground">{`Ticket status: ${statusLabel}`}</span>
            ) : null}
        </div>
    )
}
