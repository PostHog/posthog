// PROTOTYPE (throwaway): what a message is at a glance. Each type has its own icon, and code sends say so.
import { IconBolt, IconDecisionTree, IconLetter, IconMegaphone, IconPhone, IconWarning } from '@posthog/icons'
import { LemonTag } from '@posthog/lemon-ui'

import { Message, SOURCE_LABEL } from '../prototypeData'

const TYPE_STYLE = {
    workflow: { icon: IconDecisionTree, tag: 'primary', tint: 'bg-[#2563eb]/10 text-[#2563eb]' },
    broadcast: { icon: IconMegaphone, tag: 'caution', tint: 'bg-[#f59e0b]/15 text-[#b45309]' },
    transactional: { icon: IconBolt, tag: 'option', tint: 'bg-[#8b5cf6]/12 text-[#7c3aed]' },
} as const

/** A square icon per type. Push messages show a phone so they never look like an email. */
export function TypeIcon({ message, size = 'md' }: { message: Message; size?: 'md' | 'lg' }): JSX.Element {
    const style = TYPE_STYLE[message.source]
    const Icon = message.channel === 'push' ? IconPhone : style.icon
    return (
        <span
            className={`flex shrink-0 items-center justify-center rounded-md ${message.channel === 'push' ? 'bg-[#10b981]/12 text-[#047857]' : style.tint} ${size === 'lg' ? 'size-10 text-2xl' : 'size-8 text-lg'}`}
            aria-label={`${SOURCE_LABEL[message.source]} ${message.channel === 'push' ? 'push notification' : 'email'}`}
        >
            <Icon />
        </span>
    )
}

export function MessageBadges({
    message,
    showAnomaly = true,
}: {
    message: Message
    showAnomaly?: boolean
}): JSX.Element {
    const style = TYPE_STYLE[message.source]
    const TypeGlyph = style.icon
    return (
        <span className="inline-flex flex-wrap items-center gap-1">
            <LemonTag size="small" type={style.tag} icon={<TypeGlyph />}>
                {SOURCE_LABEL[message.source]}
            </LemonTag>
            <LemonTag size="small" type="default" icon={message.channel === 'push' ? <IconPhone /> : <IconLetter />}>
                {message.channel === 'push' ? 'Push' : 'Email'}
            </LemonTag>
            {message.createdVia === 'api' && (
                <LemonTag size="small" type="highlight" title="Sent from your backend with the PostHog SDK or API">
                    Code send
                </LemonTag>
            )}
            {message.createdVia === 'mcp' && (
                <LemonTag size="small" type="muted" title="Created by an agent with the PostHog MCP">
                    MCP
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
