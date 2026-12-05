import { ChevronLeftIcon, ChevronRightIcon } from 'lucide-react'
import * as React from 'react'

import { Button } from './button'
import { defaultToneIcons, type CalloutTone } from './callout'

type CalloutStackNavDirection = 'previous' | 'next'

type CalloutStackIndicator = 'count' | 'icons'

type CalloutStackNavProps = {
    indicator: CalloutStackIndicator
    position: number
    count: number
    tones: CalloutTone[]
    previousLabel: string
    nextLabel: string
    positionLabel: (position: number, count: number) => string
    onNavigate: (direction: CalloutStackNavDirection) => void
    onSelect: (index: number) => void
}

function CalloutStackNav(nav: CalloutStackNavProps): React.ReactElement {
    if (nav.indicator === 'icons') {
        return (
            <div
                role="group"
                aria-label={nav.positionLabel(nav.position, nav.count)}
                data-slot="callout-stack-nav"
                data-indicator="icons"
                className="quill-callout__stack-nav"
            >
                {nav.tones.map((tone, i) => {
                    const Icon = defaultToneIcons[tone]
                    return (
                        <Button
                            key={i}
                            size="icon-sm"
                            data-index={i}
                            data-tone={tone}
                            aria-label={nav.positionLabel(i + 1, nav.count)}
                            aria-current={i + 1 === nav.position ? 'true' : undefined}
                            className="quill-callout__stack-tone"
                            onClick={() => nav.onSelect(i)}
                        >
                            <Icon />
                        </Button>
                    )
                })}
            </div>
        )
    }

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

export { CalloutStackNav, type CalloutStackIndicator, type CalloutStackNavDirection }
