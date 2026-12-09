import { Tooltip } from 'lib/lemon-ui/Tooltip'

/**
 * A person's name in an activity log line, with their email on hover. Organizations often have
 * several members who share a first name, and many accounts carry no last name, so the name alone
 * can be ambiguous. Callers pass no email when the row must not disclose one. A hint replaces the
 * email on hover, for an actor that an email does not identify.
 */
export function UserNameWithEmail({
    name,
    email,
    hint,
}: {
    name: string
    email?: string | null
    hint?: string
}): JSX.Element {
    const title = hint ?? (email && email !== name ? email : null)
    if (!title) {
        return <strong className="ph-no-capture">{name}</strong>
    }
    return (
        <Tooltip title={<span className="ph-no-capture">{title}</span>}>
            <strong className="ph-no-capture cursor-help">{name}</strong>
        </Tooltip>
    )
}
