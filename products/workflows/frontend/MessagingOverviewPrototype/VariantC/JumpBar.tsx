// PROTOTYPE (throwaway): a compact row of links to the sibling pages.
import { LemonButton } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'

const JUMPS = [
    { label: 'Workflows', to: LINKS.workflows },
    { label: 'Broadcasts', to: LINKS.broadcasts },
    { label: 'Transactional', to: LINKS.transactional },
    { label: 'Templates', to: LINKS.templates },
    { label: 'Channels', to: LINKS.channels },
]

export function JumpBar(): JSX.Element {
    return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Messaging pages">
            <span className="mr-1 text-xs text-secondary">Go to</span>
            {JUMPS.map((jump) => (
                <LemonButton key={jump.label} size="xsmall" type="secondary" to={jump.to}>
                    {jump.label}
                </LemonButton>
            ))}
        </nav>
    )
}
