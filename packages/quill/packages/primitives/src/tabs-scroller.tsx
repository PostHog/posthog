import './tabs.css'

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
    // The list fades out under an arrow, so an edge that gains an arrow can hide the selected tab, and so can a list
    // that narrows or gains tabs. The scroller keeps the selected tab in view until the person scrolls, and starts
    // again when the selection changes.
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

    // `scrollIntoView` would also scroll the page to bring the tab on screen, so this scrolls only the list. The
    // list's scroll padding covers each faded end, so the tab lands where it is fully visible.
    const revealSelected = React.useCallback((): void => {
        const viewport = viewportRef.current
        const tab = viewport?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
        if (!viewport || !tab) {
            return
        }
        const style = getComputedStyle(viewport)
        const rect = viewport.getBoundingClientRect()
        const left = rect.left + (parseFloat(style.scrollPaddingLeft) || 0)
        const right = rect.right - (parseFloat(style.scrollPaddingRight) || 0)
        const box = tab.getBoundingClientRect()
        if (box.left < left) {
            viewport.scrollLeft -= left - box.left
        } else if (box.right > right) {
            viewport.scrollLeft += box.right - right
        }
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
        const resizeObserver = new ResizeObserver(() => {
            measure()
            if (followSelected.current) {
                revealSelected()
            }
        })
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

    // The arrows are for a pointer. The keyboard moves through the tabs with the arrow keys, which scroll the list
    // too, so the arrows stay out of the tab order. A press does not focus an arrow either, so focus is never lost
    // to the page when an arrow disappears at an edge.
    return (
        <div
            ref={ref}
            data-slot="tabs-scroller"
            data-overflow-start={edges.start ? '' : undefined}
            data-overflow-end={edges.end ? '' : undefined}
            className={cn('quill-tabs-scroller relative flex min-w-0 items-center', className)}
            {...props}
        >
            {/* A keyboard user moving focus scrolls the list too, so a key press also ends following the selection. */}
            <div
                ref={viewportRef}
                onScroll={measure}
                onWheel={release}
                onPointerDown={release}
                onKeyDown={release}
                className="quill-tabs-scroller__viewport min-w-0 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
            >
                {children}
            </div>
            {edges.start && (
                <Button
                    size="icon-sm"
                    tabIndex={-1}
                    aria-label="Scroll tabs back"
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => scrollBy(false)}
                    className="quill-tabs-scroller__arrow quill-tabs-scroller__arrow--start"
                >
                    <ChevronLeftIcon className="rtl:rotate-180" />
                </Button>
            )}
            {edges.end && (
                <Button
                    size="icon-sm"
                    tabIndex={-1}
                    aria-label="Scroll tabs forward"
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => scrollBy(true)}
                    className="quill-tabs-scroller__arrow quill-tabs-scroller__arrow--end"
                >
                    <ChevronRightIcon className="rtl:rotate-180" />
                </Button>
            )}
        </div>
    )
})

export { TabsScroller }
