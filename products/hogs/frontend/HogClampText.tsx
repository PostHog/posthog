import './hogChatEvent.scss'

import { useLayoutEffect, useRef, useState } from 'react'

import { cn } from 'lib/utils/css-classes'

import { leaveEnd } from './chatEnd'
import { keepInPlace } from './keepInPlace'

export function HogClampText({
    text,
    lines,
    id,
    className,
    attr,
}: {
    text: string
    lines: number
    id?: string
    className?: string
    attr: string
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const [cut, setCut] = useState(false)
    const body = useRef<HTMLParagraphElement>(null)
    const held = useRef<number>()
    useLayoutEffect(() => {
        const element = body.current
        if (!element || open) {
            return
        }
        const measure = (): void => setCut(element.scrollHeight > element.clientHeight + 1)
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(element)
        return () => observer.disconnect()
    }, [text, open])
    useLayoutEffect(() => {
        keepInPlace(body.current, held.current)
        held.current = undefined
    }, [open])
    return (
        <div className="HogsClamp">
            <p
                ref={body}
                id={id}
                className={cn('HogsClamp__text', className)}
                data-open={open || undefined}
                data-lines={lines}
            >
                {text}
            </p>
            {(cut || open) && (
                <button
                    type="button"
                    className="HogsClamp__toggle"
                    aria-expanded={open}
                    aria-controls={id}
                    data-attr={attr}
                    onClick={() => {
                        leaveEnd()
                        held.current = body.current?.getBoundingClientRect().top
                        setOpen(!open)
                    }}
                >
                    {open ? 'Show less' : 'Show more'}
                </button>
            )}
        </div>
    )
}
