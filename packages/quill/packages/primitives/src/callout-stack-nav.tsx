import { ChevronLeftIcon, ChevronRightIcon } from 'lucide-react'
import * as React from 'react'

import { Button } from './button'

type CalloutStackNavDirection = 'previous' | 'next'

/**
 * Set by CalloutStack on its front callout only, so that callout renders the
 * previous and next buttons beside its close button. Callouts outside a stack,
 * and the ones behind the front, get null and render no navigation.
 */
type CalloutStackNavContextValue = {
    position: number
    count: number
    previousLabel: string
    nextLabel: string
    positionLabel: (position: number, count: number) => string
    onNavigate: (direction: CalloutStackNavDirection) => void
}

const CalloutStackNavContext = React.createContext<CalloutStackNavContextValue | null>(null)

/** The `< 2/5 >` group. Callout renders it when CalloutStack provides the context. */
function CalloutStackNav({ nav }: { nav: CalloutStackNavContextValue }): React.ReactElement {
    return (
        <div
            role="group"
            aria-label={nav.positionLabel(nav.position, nav.count)}
            data-slot="callout-stack-nav"
            className="quill-callout__stack-nav"
        >
            <Button
                size="icon-sm"
                data-direction="previous"
                aria-label={nav.previousLabel}
                onClick={() => nav.onNavigate('previous')}
            >
                <ChevronLeftIcon />
            </Button>
            <span aria-hidden className="quill-callout__stack-position">
                {nav.position}/{nav.count}
            </span>
            <Button
                size="icon-sm"
                data-direction="next"
                aria-label={nav.nextLabel}
                onClick={() => nav.onNavigate('next')}
            >
                <ChevronRightIcon />
            </Button>
        </div>
    )
}

export { CalloutStackNav, CalloutStackNavContext, type CalloutStackNavContextValue, type CalloutStackNavDirection }
