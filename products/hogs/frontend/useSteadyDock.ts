import { useCallback, useRef } from 'react'

export function useSteadyDock(): (dock: HTMLElement | null) => void {
    const stop = useRef<() => void>()
    return useCallback((dock: HTMLElement | null) => {
        stop.current?.()
        stop.current = undefined
        const viewport = dock?.closest('.HogsChat')?.querySelector<HTMLElement>('.HogsChat__transcript')
        if (!dock || !viewport) {
            return
        }
        let top = viewport.scrollTop
        let slack = 0
        const applySlack = (next: number): void => {
            slack = next
            viewport.style.paddingBottom = slack ? `${slack}px` : ''
        }
        const room = (): number => viewport.scrollHeight - viewport.clientHeight
        const dockHeight = (): number => dock.getBoundingClientRect().height
        let seenDock = dockHeight()
        const onScroll = (): void => {
            if (dockHeight() !== seenDock) {
                return
            }
            top = viewport.scrollTop
            const spare = Math.min(slack, room() - top)
            if (spare > 0) {
                applySlack(slack - spare)
            }
        }
        const content = viewport.firstElementChild
        let contentHeight = content?.getBoundingClientRect().height ?? 0
        const observer = new ResizeObserver(() => {
            const nextHeight = content?.getBoundingClientRect().height ?? 0
            const grown = nextHeight - contentHeight
            contentHeight = nextHeight
            if (grown > 0 && slack) {
                applySlack(slack - Math.min(slack, grown))
            }
            const dockNow = dockHeight()
            const dockChanged = dockNow !== seenDock
            seenDock = dockNow
            if (!dockChanged) {
                top = viewport.scrollTop
                return
            }
            const kept = top
            const max = room()
            if (kept > max) {
                applySlack(slack + kept - max)
                applySlack(slack + Math.max(0, kept - room()))
            } else if (slack) {
                applySlack(slack - Math.min(slack, max - kept))
            }
            viewport.scrollTop = kept
            top = kept
        })
        observer.observe(dock)
        if (content) {
            observer.observe(content)
        }
        viewport.addEventListener('scroll', onScroll, { passive: true })
        stop.current = () => {
            observer.disconnect()
            viewport.removeEventListener('scroll', onScroll)
            applySlack(0)
        }
    }, [])
}
