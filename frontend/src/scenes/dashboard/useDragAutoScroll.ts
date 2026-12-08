import { useCallback, useEffect, useRef } from 'react'

export interface DragAutoScrollOptions {
    edgeDistancePx: number
    pixelsPerSecond: number
}

const DRAG_AUTO_SCROLL: DragAutoScrollOptions = { edgeDistancePx: 100, pixelsPerSecond: 3000 }
const FIRST_FRAME_MS = 1000 / 60
const MAX_FRAME_MS = 100

export interface DragAutoScroll {
    startAutoScroll: (options?: DragAutoScrollOptions) => void
    autoScrollOnDrag: (event: Event) => void
    stopAutoScroll: () => void
}

/**
 * Scrolls a container while a dragged tile is near its top or bottom edge. `findContainer` runs when a drag starts and
 * defaults to the app's `#main-content`.
 */
export function useDragAutoScroll(
    findContainer: () => HTMLElement | null = () => document.getElementById('main-content')
): DragAutoScroll {
    const scrollContainerRef = useRef<HTMLElement | null>(null)
    const scrollContainerRectRef = useRef<DOMRect | null>(null)
    const scrollAnimationRef = useRef<number | null>(null)
    // Outlives a restart of the loop, because a carried tile replays a pointer move on every scroll.
    const lastFrameTimeRef = useRef<number | null>(null)
    const pendingPixelsRef = useRef(0)
    const optionsRef = useRef(DRAG_AUTO_SCROLL)

    const cancelScroll = useCallback((): void => {
        if (scrollAnimationRef.current) {
            cancelAnimationFrame(scrollAnimationRef.current)
            scrollAnimationRef.current = null
        }
    }, [])

    const stopAutoScroll = useCallback((): void => {
        cancelScroll()
        lastFrameTimeRef.current = null
        pendingPixelsRef.current = 0
        scrollContainerRef.current = null
        scrollContainerRectRef.current = null
    }, [cancelScroll])

    useEffect(() => stopAutoScroll, [stopAutoScroll])

    const findContainerRef = useRef(findContainer)
    findContainerRef.current = findContainer
    const startAutoScroll = useCallback((options: DragAutoScrollOptions = DRAG_AUTO_SCROLL): void => {
        optionsRef.current = options
        scrollContainerRef.current = findContainerRef.current()
        scrollContainerRectRef.current = scrollContainerRef.current?.getBoundingClientRect() ?? null
    }, [])

    const autoScrollOnDrag = useCallback(
        (event: Event): void => {
            cancelScroll()

            const scrollContainer = scrollContainerRef.current
            const containerRect = scrollContainerRectRef.current
            if (!scrollContainer || !containerRect) {
                return
            }

            const { edgeDistancePx, pixelsPerSecond } = optionsRef.current
            const mouseY = (event as MouseEvent).clientY

            let direction = 0
            if (mouseY < containerRect.top + edgeDistancePx) {
                direction = -1
            } else if (mouseY > containerRect.bottom - edgeDistancePx) {
                direction = 1
            }

            if (direction === 0) {
                lastFrameTimeRef.current = null
                pendingPixelsRef.current = 0
                return
            }
            const scroll = (now: number): void => {
                const atTop = direction < 0 && scrollContainer.scrollTop === 0
                const atBottom =
                    direction > 0 &&
                    scrollContainer.scrollTop + scrollContainer.clientHeight >= scrollContainer.scrollHeight
                if (atTop || atBottom) {
                    lastFrameTimeRef.current = null
                    return
                }
                const last = lastFrameTimeRef.current
                const elapsed = last === null ? FIRST_FRAME_MS : Math.min(Math.max(now - last, 0), MAX_FRAME_MS)
                lastFrameTimeRef.current = now
                const exact = pendingPixelsRef.current + (pixelsPerSecond * elapsed) / 1000
                const distance = Math.trunc(exact)
                pendingPixelsRef.current = exact - distance
                if (distance > 0) {
                    scrollContainer.scrollBy(0, direction * distance)
                }
                scrollAnimationRef.current = requestAnimationFrame(scroll)
            }
            scrollAnimationRef.current = requestAnimationFrame(scroll)
        },
        [cancelScroll]
    )

    return { startAutoScroll, autoScrollOnDrag, stopAutoScroll }
}
