import { useSyncExternalStore } from 'react'

const END_SLACK = 4
const HOLD_MS = 400

interface EndWatch {
    viewport: HTMLElement
    pinned: boolean
    heldUntil: number
    gap: number
}

let current: EndWatch | null = null
const listeners = new Set<() => void>()

function gapOf(viewport: HTMLElement): number {
    return Math.max(0, Math.round(viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop))
}

function publish(watch: EndWatch): void {
    const gap = gapOf(watch.viewport)
    if (gap !== watch.gap) {
        watch.gap = gap
        listeners.forEach((listener) => listener())
    }
}

export function watchEnd(viewport: HTMLElement, pinned: boolean): () => void {
    const watch: EndWatch = { viewport, pinned, heldUntil: 0, gap: gapOf(viewport) }
    current = watch
    let last = viewport.scrollTop
    const onScroll = (): void => {
        if (gapOf(viewport) <= END_SLACK) {
            watch.pinned = true
        } else if (viewport.scrollTop < last - 0.5) {
            watch.pinned = false
        }
        last = viewport.scrollTop
        publish(watch)
    }
    const onResize = (): void => {
        if (performance.now() < watch.heldUntil) {
            watch.pinned = gapOf(viewport) <= END_SLACK
        } else if (watch.pinned) {
            viewport.scrollTop = viewport.scrollHeight
        }
        last = viewport.scrollTop
        publish(watch)
    }
    const hold = (): void => {
        watch.heldUntil = performance.now() + HOLD_MS
    }
    const observer = new ResizeObserver(onResize)
    observer.observe(viewport)
    if (viewport.firstElementChild) {
        observer.observe(viewport.firstElementChild)
    }
    viewport.addEventListener('scroll', onScroll, { passive: true })
    viewport.addEventListener('pointerdown', hold, true)
    viewport.addEventListener('keydown', hold, true)
    return () => {
        observer.disconnect()
        viewport.removeEventListener('scroll', onScroll)
        viewport.removeEventListener('pointerdown', hold, true)
        viewport.removeEventListener('keydown', hold, true)
        if (current === watch) {
            current = null
            listeners.forEach((listener) => listener())
        }
    }
}

export function followEnd(): void {
    if (current) {
        current.pinned = true
    }
}

export function leaveEnd(): void {
    if (current) {
        current.pinned = false
    }
}

export function endPinned(): boolean {
    return current?.pinned ?? false
}

export function endViewport(): HTMLElement | null {
    return current?.viewport ?? null
}

function subscribe(listener: () => void): () => void {
    listeners.add(listener)
    return () => listeners.delete(listener)
}

export function useEndGap(): number {
    return useSyncExternalStore(subscribe, () => current?.gap ?? 0)
}
