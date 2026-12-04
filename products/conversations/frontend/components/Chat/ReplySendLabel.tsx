import type { TicketChannel } from '../../types'
import { channelIcon } from '../Channels/ChannelsTag'

/** What the send button says: Save while editing a note, Attach for a private note, else the send text and the channel's logo. */
export function ReplySendLabel({
    buttonText,
    isEditing,
    isPrivate,
    showChannelLogo,
    channel,
}: {
    buttonText: string
    isEditing: boolean
    isPrivate: boolean
    showChannelLogo: boolean
    channel?: TicketChannel
}): JSX.Element {
    if (isEditing) {
        return <>Save</>
    }
    if (isPrivate) {
        return <>Attach</>
    }
    if (showChannelLogo && channel) {
        return (
            <span className="inline-flex items-center gap-1.5">
                {buttonText}
                <span className="text-sm dark:grayscale">{channelIcon[channel]}</span>
            </span>
        )
    }
    return <>{buttonText}</>
}
