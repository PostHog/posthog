import { useActions, useValues } from 'kea'
import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconTrash } from '@posthog/icons'
import { cn } from '@posthog/quill'

import { TodayPlace, placeItemIcon, placeItemLabel, placeRailIcon } from './todayPlaces'
import { TodayPlaceDragSource, todayPlacesLogic } from './todayPlacesLogic'

const RAIL = '.TodayShell__rail'
const RAIL_AND_SIDEBAR = '.TodayShell__rail, .TodayShell__sidebar'
const HIDDEN = { opacity: 0 }

const BLANK_DRAG_IMAGE = new Image()
BLANK_DRAG_IMAGE.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'

export function hideNativeDragImage(event: React.DragEvent): void {
    event.dataTransfer.setDragImage(BLANK_DRAG_IMAGE, 0, 0)
}

interface Dragged {
    label: string
    icon: JSX.Element | null
}

function dragged(places: TodayPlace[], source: TodayPlaceDragSource): Dragged {
    const place = places.find((candidate) => candidate.id === source.placeId)
    const item = place?.items.find((candidate) => candidate.id === source.itemId)
    if (!item) {
        return { label: place?.name ?? '', icon: place ? placeRailIcon(place) : null }
    }
    return { label: placeItemLabel(item) || 'Section', icon: item.kind === 'link' ? placeItemIcon(item) : null }
}

function inside(event: DragEvent, keep: string): boolean {
    return event.target instanceof Element && !!event.target.closest(keep)
}

function at(x: number, y: number): string {
    return `translate(${x + 14}px, ${y - 14}px)`
}

function poofAway(element: HTMLElement, done: () => void): void {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        done()
        return
    }
    element
        .animate(
            [
                { opacity: 1, scale: 1 },
                { opacity: 0, scale: 0.75 },
            ],
            { duration: 200, easing: 'ease-in', fill: 'forwards' }
        )
        .finished.then(done, done)
}

function Chip({ label, icon, removing }: Dragged & { removing: boolean }): JSX.Element {
    return (
        <div
            data-quill
            className={cn(
                'group/colorful-product-icons colorful-product-icons-true flex h-7 max-w-64 items-center gap-1.5 rounded-md border px-2 text-xs font-medium shadow-lg transition-[color,background-color,border-color,rotate] duration-150 motion-reduce:transition-none [&_svg]:size-3.5 [&_svg]:shrink-0',
                removing
                    ? 'rotate-[-2deg] border-[color-mix(in_oklab,var(--destructive-foreground)_35%,transparent)] bg-[color-mix(in_oklab,var(--destructive)_70%,var(--background))] text-destructive-foreground'
                    : 'border-border bg-background text-foreground'
            )}
        >
            {removing ? <IconTrash /> : icon}
            <span className="truncate">{removing ? `Remove ${label}` : label}</span>
        </div>
    )
}

export function TodayPlaceDragGhost(): JSX.Element {
    const { removableDrag, places } = useValues(todayPlacesLogic)
    const { endRemovableDrag, removeItem, removePlace } = useActions(todayPlacesLogic)
    const ghostRef = useRef<HTMLDivElement>(null)
    const [outside, setOutside] = useState(false)
    const [poof, setPoof] = useState<(Dragged & { x: number; y: number }) | null>(null)
    const shown = removableDrag ? dragged(places, removableDrag) : null
    const poofRef = useCallback((element: HTMLDivElement | null) => {
        if (element) {
            poofAway(element, () => setPoof(null))
        }
    }, [])

    useEffect(() => {
        setOutside(false)
        if (!removableDrag) {
            return
        }
        const keep = removableDrag.itemId ? RAIL_AND_SIDEBAR : RAIL
        const outsideNavigation = (event: DragEvent): boolean => !inside(event, keep) && !event.defaultPrevented
        const follow = (event: DragEvent): void => {
            if (ghostRef.current) {
                ghostRef.current.style.transform = at(event.clientX, event.clientY)
                ghostRef.current.style.opacity = '1'
            }
            if (inside(event, keep)) {
                setOutside(false)
            }
        }
        const onDragOver = (event: DragEvent): void => {
            const isOutside = outsideNavigation(event)
            if (isOutside) {
                event.preventDefault()
                if (event.dataTransfer) {
                    event.dataTransfer.dropEffect = 'move'
                }
            }
            setOutside(isOutside)
        }
        const onDragLeave = (event: DragEvent): void => {
            if (!event.relatedTarget) {
                setOutside(false)
                if (ghostRef.current) {
                    ghostRef.current.style.opacity = '0'
                }
            }
        }
        const onDrop = (event: DragEvent): void => {
            if (!outsideNavigation(event)) {
                return
            }
            event.preventDefault()
            setPoof({ x: event.clientX, y: event.clientY, ...dragged(places, removableDrag) })
            endRemovableDrag()
            if (removableDrag.itemId) {
                removeItem(removableDrag.placeId, removableDrag.itemId)
            } else {
                removePlace(removableDrag.placeId)
            }
        }
        document.addEventListener('dragover', follow, true)
        document.addEventListener('dragover', onDragOver)
        document.addEventListener('dragleave', onDragLeave)
        document.addEventListener('drop', onDrop)
        return () => {
            document.removeEventListener('dragover', follow, true)
            document.removeEventListener('dragover', onDragOver)
            document.removeEventListener('dragleave', onDragLeave)
            document.removeEventListener('drop', onDrop)
        }
    }, [removableDrag, places, endRemovableDrag, removeItem, removePlace])

    return createPortal(
        <>
            {shown && (
                <div
                    ref={ghostRef}
                    role="status"
                    aria-live="polite"
                    className="pointer-events-none fixed top-0 left-0 z-[var(--z-popover)]"
                    // eslint-disable-next-line react/forbid-dom-props
                    style={HIDDEN}
                >
                    <Chip {...shown} removing={outside} />
                </div>
            )}
            {poof && (
                <div
                    key={`${poof.x}:${poof.y}`}
                    aria-hidden
                    ref={poofRef}
                    className="pointer-events-none fixed top-0 left-0 z-[var(--z-popover)] origin-left"
                    // eslint-disable-next-line react/forbid-dom-props
                    style={{ transform: at(poof.x, poof.y) }}
                >
                    <Chip {...poof} removing />
                </div>
            )}
        </>,
        document.body
    )
}
