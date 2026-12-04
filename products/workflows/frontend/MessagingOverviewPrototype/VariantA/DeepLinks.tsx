// PROTOTYPE (throwaway): where to go next, with one line of state each.
import { IconArrowRight } from '@posthog/icons'
import { Link } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'

const DESTINATIONS = [
    { title: 'Workflows', to: LINKS.workflows, state: '3 live, 1 paused' },
    { title: 'Broadcasts', to: LINKS.broadcasts, state: '1 scheduled for Monday, 1 draft' },
    { title: 'Transactional', to: LINKS.transactional, state: '3 emails sent from your code' },
    { title: 'Templates', to: LINKS.templates, state: '12 reusable emails' },
    { title: 'Channels', to: LINKS.channels, state: '2 verified domains, 1 waiting for DNS' },
    { title: 'Reputation', to: LINKS.reputation, state: 'Healthy: bounces and complaints are low' },
]

export function DeepLinks(): JSX.Element {
    return (
        <section className="grid grid-cols-1 gap-px overflow-hidden rounded border bg-border @min-[40rem]/main-content:grid-cols-2 @min-[72rem]/main-content:grid-cols-3">
            {DESTINATIONS.map((destination) => (
                <Link
                    key={destination.title}
                    to={destination.to}
                    subtle
                    className="group flex items-center justify-between gap-2 bg-surface-primary px-3 py-2.5 hover:bg-surface-secondary"
                >
                    <div className="min-w-0">
                        <div className="text-sm font-semibold text-primary">{destination.title}</div>
                        <div className="truncate text-xs text-secondary">{destination.state}</div>
                    </div>
                    <IconArrowRight className="shrink-0 text-secondary group-hover:text-primary" />
                </Link>
            ))}
        </section>
    )
}
