// PROTOTYPE (throwaway): the small tags that say what a message is and where it came from.
import { IconBell, IconLetter, IconWarning } from '@posthog/icons'
import { LemonTag } from '@posthog/lemon-ui'

import { CREATED_VIA_LABEL, Message } from '../prototypeData'
import { SourceTag } from './SourceTag'

export function ChannelIcon({ message, className }: { message: Message; className?: string }): JSX.Element {
    return message.channel === 'push' ? (
        <IconBell className={className} aria-label="Push notification" />
    ) : (
        <IconLetter className={className} aria-label="Email" />
    )
}

export function MessageTags({ message, showAnomaly = true }: { message: Message; showAnomaly?: boolean }): JSX.Element {
    const via = CREATED_VIA_LABEL[message.createdVia]
    return (
        <span className="inline-flex flex-wrap items-center gap-1">
            <LemonTag size="small" type="default" icon={<ChannelIcon message={message} />}>
                {message.channel === 'push' ? 'Push' : 'Email'}
            </LemonTag>
            <SourceTag source={message.source} />
            {via && (
                <LemonTag size="small" type="muted" title={`Created with the PostHog ${via}`}>
                    {via}
                </LemonTag>
            )}
            {showAnomaly && message.anomaly && (
                <LemonTag size="small" type="danger" icon={<IconWarning />}>
                    {message.anomaly.title}
                </LemonTag>
            )}
        </span>
    )
}
