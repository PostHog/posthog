import { useCallback, useRef } from 'react'

import { endHeld } from './chatEnd'

export function useChatEndAnchor(): (footer: HTMLElement | null) => void {
    const stop = useRef<() => void>()
    return useCallback((footer: HTMLElement | null) => {
        stop.current?.()
        stop.current = undefined
        const viewport = footer?.parentElement?.querySelector<HTMLElement>('.HogsChat__transcript')
        if (!viewport) {
            return
        }
        let height = viewport.clientHeight
        const observer = new ResizeObserver(() => {
            const shrink = height - viewport.clientHeight
            const atEnd = viewport.scrollHeight - viewport.scrollTop - height <= 8
            if (shrink > 0 && atEnd && !endHeld()) {
                viewport.scrollTop += shrink
            }
            height = viewport.clientHeight
        })
        observer.observe(viewport)
        stop.current = () => observer.disconnect()
    }, [])
}
