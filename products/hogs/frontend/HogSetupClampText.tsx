import { useLayoutEffect, useRef, useState } from 'react'

import { Button, Label } from '@posthog/quill'

function scrollParent(element: HTMLElement): HTMLElement | null {
    for (let parent = element.parentElement; parent; parent = parent.parentElement) {
        const { overflowY } = getComputedStyle(parent)
        if ((overflowY === 'auto' || overflowY === 'scroll') && parent.scrollHeight > parent.clientHeight) {
            return parent
        }
    }
    return null
}

export function HogSetupClampText({
    id,
    lines,
    labelFor,
    children,
}: {
    id: string
    lines: 2 | 3
    labelFor?: string
    children: string
}): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const [open, setOpen] = useState(false)
    const [clamped, setClamped] = useState(false)
    const keptTop = useRef<number | null>(null)
    useLayoutEffect(() => {
        const element = ref.current
        if (!element || open) {
            return
        }
        const measure = (): void => setClamped(element.scrollHeight > element.clientHeight + 1)
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(element)
        return () => observer.disconnect()
    }, [open, children])
    useLayoutEffect(() => {
        const top = keptTop.current
        const element = ref.current
        keptTop.current = null
        if (top === null || !element) {
            return
        }
        const keepInPlace = (): void => {
            const shift = element.getBoundingClientRect().top - top
            const scroller = scrollParent(element)
            if (shift !== 0 && scroller) {
                scroller.scrollTop += shift
            }
        }
        keepInPlace()
        let frame = 0
        const observer = new ResizeObserver(() => {
            keepInPlace()
            cancelAnimationFrame(frame)
            frame = requestAnimationFrame(keepInPlace)
        })
        observer.observe(element)
        const stop = window.setTimeout(() => observer.disconnect(), 300)
        return () => {
            observer.disconnect()
            cancelAnimationFrame(frame)
            window.clearTimeout(stop)
        }
    }, [open])
    const toggle = (): void => {
        keptTop.current = ref.current?.getBoundingClientRect().top ?? null
        setOpen(!open)
    }
    const text = (
        <span id={id} ref={ref} className="HogsSetup__clamp" data-lines={lines} data-open={open ? '' : undefined}>
            {children}
        </span>
    )
    return (
        <>
            {labelFor ? (
                <Label htmlFor={labelFor} className="HogsSetup__label">
                    {text}
                </Label>
            ) : (
                text
            )}
            {(clamped || open) && (
                <Button
                    variant="link-muted"
                    size="inline"
                    className="HogsSetup__more"
                    aria-expanded={open}
                    aria-controls={id}
                    data-attr="hogs-setup-show-more"
                    onClick={toggle}
                >
                    {open ? 'Show less' : 'Show more'}
                </Button>
            )}
        </>
    )
}
