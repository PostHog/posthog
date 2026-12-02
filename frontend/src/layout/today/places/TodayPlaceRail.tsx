import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { IconCopy, IconPencil, IconPlus, IconTrash } from '@posthog/icons'
import {
    ContextMenu,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuLabel,
    ContextMenuSeparator,
    ContextMenuTrigger,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
    cn,
} from '@posthog/quill'

import { TodayRailTile } from '../TodayRailTile'
import { TodayPlaceEditPopover } from './TodayPlaceEditPopover'
import {
    TODAY_PLACE_MIME,
    TodayPlaceIcon,
    isPlaceDrag,
    isPlaceReorder,
    readPlaceDrop,
} from './todayPlaces'
import { todayPlacesLogic } from './todayPlacesLogic'

const SPRING_OPEN_MS = 650

function releaseTileFocus(): void {
    const active = document.activeElement
    if (active instanceof HTMLElement && active.closest('[data-place-tile]')) {
        active.blur()
    }
}
const TILE_HEIGHT = 56
const TILE_GAP = 12
const LIST_PADDING = 32

function useRailHeight(): number | null {
    const [height, setHeight] = useState<number | null>(null)
    useEffect(() => {
        const element = document.querySelector<HTMLElement>('.TodayPlaceRail')
        if (!element) {
            return
        }
        const observer = new ResizeObserver(() => setHeight(element.clientHeight))
        observer.observe(element)
        setHeight(element.clientHeight)
        return () => observer.disconnect()
    }, [])
    return height
}

function overNewTile(event: React.DragEvent): boolean {
    return !!(event.target as HTMLElement).closest('[data-attr="today-rail-new-place"]')
}

function ToggleRow({ label, on, onClick }: { label: string; on: boolean; onClick: () => void }): JSX.Element {
    return (
        <ContextMenuItem onClick={onClick} className="[&>span]:w-full">
            <span className="flex w-full items-center gap-3 text-left">
                <span className="flex-1">{label}</span>
                <span className={cn('text-xs', on ? 'text-foreground' : 'text-muted-foreground')}>{on ? 'On' : 'Off'}</span>
            </span>
        </ContextMenuItem>
    )
}

interface RailDropSlot {
    index: number
    top: number
}

export function TodayPlaceRail(): JSX.Element {
    const { places, activePlace, legacyPane, sidebarVisible, dropTargetPlaceId } = useValues(todayPlacesLogic)
    const {
        openPlace,
        createPlace,
        updatePlace,
        removePlace,
        duplicatePlace,
        movePlace,
        addItem,
        moveItem,
        resetPlaces,
        setEditTarget,
        setDropTargetPlaceId,
        setActivePlaceId,
    } = useActions(todayPlacesLogic)
    const [menuPlaceId, setMenuPlaceId] = useState<string | null>(null)
    const [menuOpen, setMenuOpen] = useState(false)
    const [draggingId, setDraggingId] = useState<string | null>(null)
    const [slot, setSlot] = useState<RailDropSlot | null>(null)
    const [newTileHover, setNewTileHover] = useState(false)
    const [railDragActive, setRailDragActive] = useState(false)
    const springRef = useRef<{ placeId: string; timer: number } | null>(null)
    const railHeight = useRailHeight()
    const compact =
        railHeight !== null && places.length * (TILE_HEIGHT + TILE_GAP) - TILE_GAP + LIST_PADDING > railHeight

    const clearSpring = (): void => {
        if (springRef.current) {
            window.clearTimeout(springRef.current.timer)
            springRef.current = null
        }
    }
    const resetDrag = (): void => {
        clearSpring()
        setSlot(null)
        setDraggingId(null)
        setNewTileHover(false)
        setRailDragActive(false)
        setDropTargetPlaceId(null)
        window.setTimeout(releaseTileFocus, 0)
    }

    const tiles = (): HTMLElement[] =>
        Array.from(document.querySelector<HTMLElement>('.TodayPlaceRail')?.querySelectorAll<HTMLElement>('[data-place-tile]') ?? [])

    const slotFor = (clientY: number): RailDropSlot => {
        const list = document.querySelector<HTMLElement>('.TodayPlaceRail')?.getBoundingClientRect()
        const elements = tiles()
        for (let index = 0; index < elements.length; index++) {
            const rect = elements[index].getBoundingClientRect()
            if (clientY < rect.top + rect.height / 2) {
                return { index, top: rect.top - (list?.top ?? 0) - 6 }
            }
        }
        const last = elements.at(-1)?.getBoundingClientRect()
        return { index: elements.length, top: (last?.bottom ?? 0) - (list?.top ?? 0) + 4 }
    }

    const tileUnder = (clientY: number): string | null => {
        for (const element of tiles()) {
            const rect = element.getBoundingClientRect()
            if (clientY >= rect.top && clientY <= rect.bottom) {
                return element.dataset.placeTile ?? null
            }
        }
        return null
    }

    const onListDragOver = (event: React.DragEvent): void => {
        if (!isPlaceDrag(event)) {
            return
        }
        event.preventDefault()
        if (!railDragActive && !isPlaceReorder(event)) {
            setRailDragActive(true)
        }
        if (isPlaceReorder(event)) {
            event.dataTransfer.dropEffect = 'move'
            setSlot(slotFor(event.clientY))
            return
        }
        if (overNewTile(event)) {
            event.dataTransfer.dropEffect = 'copy'
            clearSpring()
            setDropTargetPlaceId(null)
            setNewTileHover(true)
            return
        }
        setNewTileHover(false)
        const placeId = tileUnder(event.clientY)
        event.dataTransfer.dropEffect = event.altKey ? 'copy' : 'move'
        setDropTargetPlaceId(placeId)
        if (!placeId) {
            clearSpring()
            return
        }
        if (springRef.current?.placeId !== placeId) {
            clearSpring()
            springRef.current = {
                placeId,
                timer: window.setTimeout(() => {
                    setActivePlaceId(placeId)
                }, SPRING_OPEN_MS),
            }
        }
    }

    const onListDrop = (event: React.DragEvent): void => {
        if (!isPlaceReorder(event) && overNewTile(event)) {
            onNewTileDrop(event)
            return
        }
        event.preventDefault()
        if (isPlaceReorder(event)) {
            const placeId = event.dataTransfer.getData(TODAY_PLACE_MIME)
            movePlace(placeId, slotFor(event.clientY).index)
            resetDrag()
            return
        }
        const placeId = tileUnder(event.clientY)
        const drop = readPlaceDrop(event)
        resetDrag()
        if (!placeId || !drop) {
            return
        }
        if (drop.fromPlaceId && drop.itemId) {
            if (drop.fromPlaceId !== placeId) {
                moveItem(drop.fromPlaceId, drop.itemId, placeId, undefined, event.altKey)
            }
            return
        }
        addItem(placeId, drop.item)
    }

    const onNewTileDrop = (event: React.DragEvent): void => {
        event.preventDefault()
        event.stopPropagation()
        if (isPlaceReorder(event)) {
            resetDrag()
            return
        }
        const drop = readPlaceDrop(event)
        resetDrag()
        if (!drop) {
            return
        }
        createPlace(drop.item)
        if (drop.fromPlaceId && drop.itemId && !event.altKey) {
            window.setTimeout(() => {
                todayPlacesLogic.actions.removeItem(drop.fromPlaceId as string, drop.itemId as string)
            }, 0)
        }
    }

    const menuPlace = places.find((place) => place.id === menuPlaceId) ?? null

    return (
        <>
        <ContextMenu
            onOpenChange={(open) => {
                setMenuOpen(open)
                if (!open) {
                    window.setTimeout(releaseTileFocus, 0)
                    window.setTimeout(() => setMenuPlaceId(null), 150)
                }
            }}
        >
            <ContextMenuTrigger
                render={
                    <div
                        className={cn('TodayPlaceRail relative -my-4 flex min-h-0 w-full flex-1 flex-col items-center overflow-y-auto overflow-x-hidden py-4 [scrollbar-width:none] [mask-image:linear-gradient(to_bottom,transparent,black_16px,black_calc(100%-16px),transparent)]', compact ? 'gap-1' : 'gap-3')}
                        onContextMenuCapture={(event) => {
                            const tile = (event.target as HTMLElement).closest<HTMLElement>('[data-place-tile]')
                            setMenuPlaceId(tile?.dataset.placeTile ?? null)
                        }}
                        onDragOver={onListDragOver}
                        onDragLeave={(event) => {
                            if (!event.currentTarget.contains(event.relatedTarget as Node)) {
                                clearSpring()
                                setSlot(null)
                                setRailDragActive(false)
                                setDropTargetPlaceId(null)
                            }
                        }}
                        onDrop={onListDrop}
                    />
                }
            >
                {places.map((place) => {
                    const active = !legacyPane && activePlace?.id === place.id && sidebarVisible
                    const dropping = dropTargetPlaceId === place.id
                    return (
                        <div
                            key={place.id}
                            data-place-tile={place.id}
                            draggable
                            onMouseDownCapture={(event) => {
                                if (event.button === 2) {
                                    event.preventDefault()
                                }
                            }}
                            onDragStart={(event) => {
                                event.dataTransfer.effectAllowed = 'move'
                                event.dataTransfer.setData(TODAY_PLACE_MIME, place.id)
                                setDraggingId(place.id)
                            }}
                            onDragEnd={resetDrag}
                            className={cn(
                                'relative flex w-full justify-center transition-opacity duration-150',
                                compact && '[&_[data-today-rail-hover]>span:last-child]:hidden',
                                draggingId === place.id && 'opacity-30',
                                menuOpen &&
                                    menuPlaceId === place.id &&
                                    '[&_[data-today-rail-hover]>span:first-child]:bg-[var(--fill-hover)] [&_[data-today-rail-hover]]:text-foreground',
                                dropping &&
                                    '[&_[data-today-rail-hover]>span:first-child]:bg-[var(--fill-selected)] [&_[data-today-rail-hover]>span:first-child]:ring-2 [&_[data-today-rail-hover]>span:first-child]:ring-[var(--primary)]'
                            )}
                        >
                            <Tooltip disabled={!compact}>
                                <TooltipTrigger
                                    delay={150}
                                    render={
                                        <TodayRailTile
                                            label={place.name}
                                            icon={<TodayPlaceIcon icon={place.icon} />}
                                            active={active}
                                            draggable={false}
                                            onClick={() => {
                                                openPlace(place.id)
                                                window.setTimeout(releaseTileFocus, 0)
                                            }}
                                            dataAttr={`today-rail-place-${place.builtin ?? 'custom'}`}
                                        />
                                    }
                                />
                                <TooltipContent side="right">{place.name}</TooltipContent>
                            </Tooltip>
                            <TodayPlaceEditPopover placeId={place.id} />
                        </div>
                    )
                })}
                {slot && (
                    <div
                        aria-hidden
                        className="pointer-events-none absolute inset-x-2.5 z-10 h-0.5 rounded-full bg-[var(--primary)]"
                        style={{ top: slot.top }}
                    />
                )}
            </ContextMenuTrigger>
            <ContextMenuContent className="min-w-52">
                {menuPlace ? (
                    <>
                        <ContextMenuGroup>
                            <ContextMenuLabel>{menuPlace.name}</ContextMenuLabel>
                        </ContextMenuGroup>
                        <ContextMenuItem onClick={() => setEditTarget({ placeId: menuPlace.id })}>
                            <IconPencil />
                            Rename and change icon
                        </ContextMenuItem>
                        <ContextMenuItem onClick={() => duplicatePlace(menuPlace.id)}>
                            <IconCopy />
                            Duplicate
                        </ContextMenuItem>
                        <ContextMenuSeparator />
                        <ContextMenuGroup>
                            <ContextMenuLabel>Automatic sections</ContextMenuLabel>
                            <ToggleRow
                                label="Pinned"
                                on={menuPlace.showPinned}
                                onClick={() => updatePlace(menuPlace.id, { showPinned: !menuPlace.showPinned })}
                            />
                            <ToggleRow
                                label="Recents"
                                on={menuPlace.showRecents}
                                onClick={() => updatePlace(menuPlace.id, { showRecents: !menuPlace.showRecents })}
                            />
                            <ToggleRow
                                label="From all products"
                                on={!!menuPlace.allProducts}
                                onClick={() => updatePlace(menuPlace.id, { allProducts: !menuPlace.allProducts })}
                            />
                        </ContextMenuGroup>
                        <ContextMenuSeparator />
                        <ContextMenuItem variant="destructive" onClick={() => removePlace(menuPlace.id)}>
                            <IconTrash />
                            Remove from rail
                        </ContextMenuItem>
                    </>
                ) : (
                    <>
                        <ContextMenuItem onClick={() => createPlace(null)}>
                            <IconPlus />
                            New place
                        </ContextMenuItem>
                        <ContextMenuSeparator />
                        <ContextMenuItem variant="destructive" onClick={() => resetPlaces()}>
                            Reset rail to defaults
                        </ContextMenuItem>
                    </>
                )}
            </ContextMenuContent>
        </ContextMenu>
            <button
                type="button"
                aria-label="New place"
                title="New place. Drop anything here to make a place from it."
                data-attr="today-rail-new-place"
                onClick={() => createPlace(null)}
                onDragOver={(event) => {
                    if (isPlaceDrag(event) && !isPlaceReorder(event)) {
                        event.preventDefault()
                        event.dataTransfer.dropEffect = 'copy'
                        clearSpring()
                        setDropTargetPlaceId(null)
                        setNewTileHover(true)
                    }
                }}
                onDragLeave={(event) => {
                    if (!event.currentTarget.contains(event.relatedTarget as Node)) {
                        setNewTileHover(false)
                    }
                }}
                onDrop={onNewTileDrop}
                className="group/new -mt-1 flex w-full shrink-0 cursor-pointer flex-col items-center gap-1 outline-none"
            >
                <span
                    className={cn(
                        'flex size-10 items-center justify-center rounded-md border border-dashed text-muted-foreground transition-colors duration-150 [&_svg]:size-4',
                        'border-transparent group-hover/new:border-[var(--border)] group-hover/new:text-foreground group-hover/rail:border-[var(--border)]',
                        'group-focus-visible/new:ring-2 group-focus-visible/new:ring-[var(--ring)]',
                        railDragActive && 'border-[var(--border)] text-foreground',
                        newTileHover && 'border-[var(--primary)] bg-[var(--fill-selected)] text-foreground'
                    )}
                >
                    <IconPlus />
                </span>
                <span
                    className={cn(
                        'text-[10px] leading-3 font-medium transition-opacity duration-150',
                        railDragActive || newTileHover ? 'text-foreground opacity-100' : 'opacity-0'
                    )}
                >
                    New place
                </span>
            </button>
        </>
    )
}
