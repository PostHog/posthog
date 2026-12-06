import { IconWarning } from '@posthog/icons'
import { Text } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'

import { asDisplay } from 'products/persons/frontend/person-utils'

import type { Ticket } from '../../types'

/** The customer behind a ticket row, on one line. Anonymous traits fill in what the person lacks. */
export function QuillTicketPerson({ ticket }: { ticket: Ticket }): JSX.Element {
    const properties = { ...ticket.anonymous_traits, ...ticket.person?.properties }
    const name = asDisplay({ distinct_id: ticket.distinct_id, properties })
    const email = typeof properties.email === 'string' ? properties.email : undefined

    return (
        <div className="flex min-w-0 items-center gap-2">
            <QuillPersonAvatar name={name} email={email} size="xs" />
            <Text size="xs" render={<span />} className="ph-no-capture truncate">
                {name}
            </Text>
            {ticket.identity_verified === false && (
                <IconWarning
                    className="size-3.5 shrink-0 text-warning-foreground"
                    aria-label="Identity not verified"
                    role="img"
                />
            )}
        </div>
    )
}
