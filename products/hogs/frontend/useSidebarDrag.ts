import { PointerEvent, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { Arrangement, Drop, dropForTarget, unchanged } from './sidebarArrangement'

interface SidebarDrag {
    kind: Drop['kind']
    id: string
    pointerId: number
    captureTarget: Element
    startX: number
    startY: number
    bounds: DOMRect
    x: number
    y: number
}

function dropHint(
    list: HTMLDivElement,
    arrangement: Arrangement,
    { kind, id, x, y }: SidebarDrag
): { drop: Drop; top: number } | undefined {
    const target = document.elementFromPoint(x, y)?.closest<HTMLElement>('[data-sidebar-hog], [data-sidebar-section]')
    if (!target || !list.contains(target)) {
        return undefined
    }

    const bounds = target.getBoundingClientRect()
    const fraction = (y - bounds.top) / bounds.height
    const section = target.dataset.sidebarSection
    const details = target.closest('details')
    const drop = dropForTarget(
        arrangement,
        kind,
        section === undefined
            ? { kind: 'item', id: target.dataset.sidebarHog ?? '', fraction }
            : { kind: 'section', id: section, fraction, folded: details?.open === false }
    )
    if (!drop || unchanged(arrangement, id, drop)) {
        return undefined
    }

    const below = section !== undefined && drop.kind === 'item' ? drop.section !== null : fraction > 0.5
    const bottom = drop.kind === 'section' ? (details ?? target).getBoundingClientRect().bottom : bounds.bottom
    const edge = below ? bottom : bounds.top
    return { drop, top: Math.max(1, edge - list.getBoundingClientRect().top + list.scrollTop) }
}

export function useSidebarDrag(
    arrangement: Arrangement,
    onDrop: (id: string, drop: Drop) => void
): {
    listRef: React.RefObject<HTMLDivElement>
    cardRef: React.RefObject<HTMLDivElement>
    lineRef: React.RefObject<HTMLDivElement>
    lifted: Pick<SidebarDrag, 'kind' | 'id'> | undefined
    listHandlers: React.HTMLAttributes<HTMLDivElement>
} {
    const listRef = useRef<HTMLDivElement>(null)
    const cardRef = useRef<HTMLDivElement>(null)
    const lineRef = useRef<HTMLDivElement>(null)
    const gesture = useRef<SidebarDrag | null>(null)
    const suppressClick = useRef(false)
    const [lifted, setLifted] = useState<Pick<SidebarDrag, 'kind' | 'id'>>()

    const cancel = useCallback((): void => {
        gesture.current = null
        setLifted(undefined)
    }, [])

    useEffect(() => {
        const onKeyDown = (event: globalThis.KeyboardEvent): void => {
            if (event.key === 'Escape' && gesture.current) {
                event.preventDefault()
                event.stopPropagation()
                cancel()
            }
        }
        window.addEventListener('keydown', onKeyDown, true)
        window.addEventListener('blur', cancel)
        return () => {
            window.removeEventListener('keydown', onKeyDown, true)
            window.removeEventListener('blur', cancel)
        }
    }, [cancel])

    const updateLifted = useCallback(
        (pointer: SidebarDrag, list: HTMLDivElement): void => {
            const card = cardRef.current
            const line = lineRef.current
            if (!card || !line) {
                return
            }
            const { bounds, x, y } = pointer
            card.style.width = `${Math.min(bounds.width, 240)}px`
            card.style.transform = `translate3d(${x + 12}px, ${y + 10}px, 0)`

            const hint = dropHint(list, arrangement, pointer)
            line.hidden = !hint
            if (hint) {
                line.style.top = `${hint.top}px`
            }
        },
        [arrangement]
    )

    useLayoutEffect(() => {
        if (lifted && gesture.current && listRef.current) {
            updateLifted(gesture.current, listRef.current)
        }
    }, [lifted, updateLifted])

    const dragging = !!lifted
    useEffect(() => {
        if (!dragging) {
            return
        }
        let frame: number
        const scroll = (): void => {
            const list = listRef.current
            const pointer = gesture.current
            if (!list || !pointer) {
                return
            }
            if (!pointer.captureTarget.hasPointerCapture(pointer.pointerId)) {
                cancel()
                return
            }
            const { top, bottom, left, right } = list.getBoundingClientRect()
            const { x, y } = pointer
            if (x >= left && x <= right && y >= top && y <= bottom) {
                const edge = 36
                const up = Math.max(0, edge - (y - top)) / edge
                const down = Math.max(0, edge - (bottom - y)) / edge
                const step = Math.round((down - up) * 16)
                if (step) {
                    const before = list.scrollTop
                    list.scrollTop += step
                    if (list.scrollTop !== before) {
                        updateLifted(pointer, list)
                    }
                }
            }
            frame = requestAnimationFrame(scroll)
        }
        frame = requestAnimationFrame(scroll)
        return () => cancelAnimationFrame(frame)
    }, [cancel, dragging, updateLifted])

    const onPointerDown = (event: PointerEvent<HTMLDivElement>): void => {
        const previous = gesture.current
        if (!event.isPrimary || event.button !== 0 || previous?.captureTarget.hasPointerCapture(previous.pointerId)) {
            return
        }
        if (previous) {
            cancel()
        }
        suppressClick.current = false
        const target = event.target
        if (
            !(target instanceof Element) ||
            target.closest('button') ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey
        ) {
            return
        }
        const row = target.closest<HTMLElement>('[data-sidebar-hog], [data-sidebar-section]')
        const id = row?.dataset.sidebarHog ?? row?.dataset.sidebarSection
        if (!row || id === undefined || !event.currentTarget.contains(row)) {
            return
        }
        target.setPointerCapture(event.pointerId)
        gesture.current = {
            kind: row.dataset.sidebarHog === undefined ? 'section' : 'item',
            id,
            pointerId: event.pointerId,
            captureTarget: target,
            startX: event.clientX,
            startY: event.clientY,
            bounds: row.getBoundingClientRect(),
            x: event.clientX,
            y: event.clientY,
        }
    }

    return {
        listRef,
        cardRef,
        lineRef,
        lifted,
        listHandlers: {
            onPointerDownCapture: onPointerDown,
            onPointerMove: (event) => {
                const pointer = gesture.current
                if (!pointer || pointer.pointerId !== event.pointerId) {
                    return
                }
                pointer.x = event.clientX
                pointer.y = event.clientY
                if (suppressClick.current) {
                    updateLifted(pointer, event.currentTarget)
                } else if (Math.hypot(pointer.x - pointer.startX, pointer.y - pointer.startY) >= 4) {
                    suppressClick.current = true
                    setLifted({ kind: pointer.kind, id: pointer.id })
                }
            },
            onPointerUp: (event) => {
                const pointer = gesture.current
                if (!pointer || pointer.pointerId !== event.pointerId) {
                    return
                }
                const hint =
                    suppressClick.current &&
                    dropHint(event.currentTarget, arrangement, { ...pointer, x: event.clientX, y: event.clientY })
                cancel()
                if (hint) {
                    onDrop(pointer.id, hint.drop)
                }
            },
            onPointerCancel: (event) => {
                if (event.pointerId === gesture.current?.pointerId) {
                    cancel()
                }
            },
            onLostPointerCapture: (event) => {
                if (event.pointerId === gesture.current?.pointerId) {
                    cancel()
                }
            },
            onClickCapture: (event) => {
                if (suppressClick.current && event.detail > 0) {
                    event.preventDefault()
                    event.stopPropagation()
                }
            },
            onDragStartCapture: (event) => {
                if (gesture.current) {
                    event.preventDefault()
                }
            },
            onScroll: (event) => {
                if (gesture.current && suppressClick.current) {
                    updateLifted(gesture.current, event.currentTarget)
                }
            },
        },
    }
}
