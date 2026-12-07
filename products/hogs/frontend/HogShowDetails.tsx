import './hogChatEvent.scss'

import { type ReactNode, useId, useLayoutEffect, useRef, useState } from 'react'

import { IconChevronRight } from '@posthog/icons'

import { leaveEnd } from './chatEnd'
import { HogWorkCollapse } from './HogWorkCollapse'
import { keepInPlace } from './keepInPlace'

export function HogShowDetails({ attr, children }: { attr: string; children: ReactNode }): JSX.Element {
    const [open, setOpen] = useState(false)
    const line = useRef<HTMLButtonElement>(null)
    const held = useRef<number>()
    const id = useId()
    useLayoutEffect(() => {
        keepInPlace(line.current, held.current)
        held.current = undefined
    }, [open])
    return (
        <div className="HogsDetails">
            <button
                ref={line}
                type="button"
                className="HogsDetails__toggle"
                aria-expanded={open}
                aria-controls={id}
                data-attr={attr}
                onClick={() => {
                    leaveEnd()
                    held.current = line.current?.getBoundingClientRect().top
                    setOpen(!open)
                }}
            >
                {open ? 'Hide details' : 'Show details'}
                <IconChevronRight className="HogsDetails__chevron" aria-hidden />
            </button>
            <HogWorkCollapse open={open} id={id}>
                <div className="HogsDetails__body">{children}</div>
            </HogWorkCollapse>
        </div>
    )
}
