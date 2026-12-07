import { LinkPrimitive } from 'lib/lemon-ui/Link'

export function HogChatEventLabel({
    icon,
    kind,
    subject,
    to,
}: {
    icon: JSX.Element
    kind?: string
    subject?: string
    to?: string
}): JSX.Element {
    return (
        <p className="HogsChatEvent__label">
            {icon}
            {kind && <span className="HogsChatEvent__kind">{kind}</span>}
            {kind && subject && <span aria-hidden>·</span>}
            {subject &&
                (to ? (
                    <LinkPrimitive className="HogsChatEvent__subject" to={to}>
                        {subject}
                    </LinkPrimitive>
                ) : (
                    <span className="HogsChatEvent__subject">{subject}</span>
                ))}
        </p>
    )
}
