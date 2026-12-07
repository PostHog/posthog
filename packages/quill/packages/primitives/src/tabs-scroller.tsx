import { ChevronLeftIcon, ChevronRightIcon } from 'lucide-react'
import * as React from 'react'

import { Button } from './button'
import { cn } from './lib/utils'

const TabsScroller = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function TabsScroller(
    { className, children, ...props },
    ref
) {
    const viewportRef = React.useRef<HTMLDivElement>(null)
    const [edges, setEdges] = React.useState({ start: false, end: false })
    // An arrow takes room from the tabs when it appears, which can push the selected tab out of view again. So the
    // scroller keeps the selected tab in view until the person scrolls, and starts again when the selection changes.
    const followSelected = React.useRef(true)

    // CSS cannot tell whether a scroll container has more content past an edge, so this measures it. In a
    // right-to-left page `scrollLeft` counts down from 0, so the distance from the start is its absolute value.
    const measure = React.useCallback((): void => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const fromStart = Math.abs(viewport.scrollLeft)
        const next = { start: fromStart > 0, end: fromStart + viewport.clientWidth < viewport.scrollWidth - 1 }
        setEdges((current) => (current.start === next.start && current.end === next.end ? current : next))
    }, [])

    const revealSelected = React.useCallback((): void => {
        viewportRef.current
            ?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
            ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    }, [])

    const release = (): void => {
        followSelected.current = false
    }

    React.useLayoutEffect(() => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        measure()
        const resizeObserver = new ResizeObserver(measure)
        resizeObserver.observe(viewport)
        if (viewport.firstElementChild) {
            resizeObserver.observe(viewport.firstElementChild)
        }
        const selectionObserver = new MutationObserver(() => {
            followSelected.current = true
            revealSelected()
        })
        selectionObserver.observe(viewport, { subtree: true, attributeFilter: ['aria-selected'] })
        return () => {
            resizeObserver.disconnect()
            selectionObserver.disconnect()
        }
    }, [measure, revealSelected])

    React.useLayoutEffect(() => {
        if (followSelected.current) {
            revealSelected()
        }
    }, [edges.start, edges.end, revealSelected])

    const scrollBy = (towardEnd: boolean): void => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        release()
        const rtl = getComputedStyle(viewport).direction === 'rtl'
        const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches
        const distance = viewport.clientWidth * 0.6 * (towardEnd ? 1 : -1) * (rtl ? -1 : 1)
        viewport.scrollBy({ left: distance, behavior: reduceMotion ? 'auto' : 'smooth' })
    }

    return (
        <div ref={ref} data-slot="tabs-scroller" className={cn('flex min-w-0 items-center', className)} {...props}>
            {edges.start && (
                <Button size="icon-sm" aria-label="Scroll tabs back" onClick={() => scrollBy(false)}>
                    <ChevronLeftIcon className="rtl:rotate-180" />
                </Button>
            )}
            {/* A keyboard user moving focus scrolls the list too, so a key press also ends following the selection. */}
            <div
                ref={viewportRef}
                onScroll={measure}
                onWheel={release}
                onPointerDown={release}
                onKeyDown={release}
                className="min-w-0 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
            >
                {children}
            </div>
            {edges.end && (
                <Button size="icon-sm" aria-label="Scroll tabs forward" onClick={() => scrollBy(true)}>
                    <ChevronRightIcon className="rtl:rotate-180" />
                </Button>
            )}
        </div>
    )
})

export { TabsScroller }
