import { RefObject, useEffect, useState } from 'react'

// A heading counts as the one being read once its top is within this distance of the scroll area's top.
const READ_LINE_OFFSET_PX = 96

function scrollParentTop(element: HTMLElement): number {
    let parent = element.parentElement
    while (parent) {
        const { overflowY } = getComputedStyle(parent)
        if ((overflowY === 'auto' || overflowY === 'scroll') && parent.scrollHeight > parent.clientHeight) {
            return parent.getBoundingClientRect().top
        }
        parent = parent.parentElement
    }
    return 0
}

/**
 * The slug of the last heading in `containerRef` that has scrolled to the top of its scroll area, so a
 * contents list can mark where the reader is. The scout page scrolls an inner pane, not the window,
 * so scroll events are listened for on the document in the capture phase, where every scroll reaches.
 */
export function useActiveHeadingSlug(containerRef: RefObject<HTMLElement | null>, slugs: string[]): string | null {
    const [activeSlug, setActiveSlug] = useState<string | null>(null)

    useEffect(() => {
        const container = containerRef.current
        if (!container || slugs.length === 0) {
            setActiveSlug(null)
            return
        }
        let frame: number | null = null
        const update = (): void => {
            frame = null
            const readLine = scrollParentTop(container) + READ_LINE_OFFSET_PX
            let current: string | null = null
            for (const slug of slugs) {
                const heading = container.querySelector(`#${CSS.escape(slug)}`)
                if (heading && heading.getBoundingClientRect().top <= readLine) {
                    current = slug
                }
            }
            setActiveSlug(current ?? slugs[0])
        }
        const scheduleUpdate = (): void => {
            if (frame === null) {
                frame = requestAnimationFrame(update)
            }
        }
        update()
        document.addEventListener('scroll', scheduleUpdate, { capture: true, passive: true })
        return () => {
            document.removeEventListener('scroll', scheduleUpdate, { capture: true })
            if (frame !== null) {
                cancelAnimationFrame(frame)
            }
        }
    }, [containerRef, slugs])

    return activeSlug
}
