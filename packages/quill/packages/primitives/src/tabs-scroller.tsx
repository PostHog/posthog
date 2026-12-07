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

    React.useLayoutEffect(() => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const revealSelected = (): void => {
            viewport
                .querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
                ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
        }
        measure()
        revealSelected()
        const resizeObserver = new ResizeObserver(measure)
        resizeObserver.observe(viewport)
        if (viewport.firstElementChild) {
            resizeObserver.observe(viewport.firstElementChild)
        }
        const selectionObserver = new MutationObserver(revealSelected)
        selectionObserver.observe(viewport, { subtree: true, attributeFilter: ['aria-selected'] })
        return () => {
            resizeObserver.disconnect()
            selectionObserver.disconnect()
        }
    }, [measure])

    const scrollBy = (towardEnd: boolean): void => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const rtl = getComputedStyle(viewport).direction === 'rtl'
        const distance = viewport.clientWidth * 0.6 * (towardEnd ? 1 : -1) * (rtl ? -1 : 1)
        viewport.scrollBy({ left: distance, behavior: 'smooth' })
    }

    return (
        <div ref={ref} data-slot="tabs-scroller" className={cn('flex min-w-0 items-center', className)} {...props}>
            {edges.start && (
                <Button size="icon-sm" aria-label="Scroll tabs back" onClick={() => scrollBy(false)}>
                    <ChevronLeftIcon className="rtl:rotate-180" />
                </Button>
            )}
            <div
                ref={viewportRef}
                onScroll={measure}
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
