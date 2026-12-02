import { useActions, useValues } from 'kea'
import { useRef, useState } from 'react'

import { IconCopy, IconPencil, IconPlus, IconTrash } from '@posthog/icons'
import {
    ContextMenu,
    ContextMenuCheckboxItem,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuLabel,
    ContextMenuSeparator,
    ContextMenuTrigger,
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
    const [draggingId, setDraggingId] = useState<string | null>(null)
    const [slot, setSlot] = useState<RailDropSlot | null>(null)
    const [newTileHover, setNewTileHover] = useState(false)
    const springRef = useRef<{ placeId: string; timer: number } | null>(null)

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
        setDropTargetPlaceId(null)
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
        if (isPlaceReorder(event)) {
            event.dataTransfer.dropEffect = 'move'
            setSlot(slotFor(event.clientY))
            return
        }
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
        <ContextMenu
            onOpenChange={(open) => {
                if (!open) {
                    window.setTimeout(() => setMenuPlaceId(null), 150)
                }
            }}
        >
            <ContextMenuTrigger
                render={
                    <div
                        className="TodayPlaceRail relative flex min-h-0 w-full flex-1 flex-col items-center gap-3 overflow-y-auto overflow-x-hidden pb-4 [scrollbar-width:none]"
                        onContextMenuCapture={(event) => {
                            const tile = (event.target as HTMLElement).closest<HTMLElement>('[data-place-tile]')
                            setMenuPlaceId(tile?.dataset.placeTile ?? null)
                        }}
                        onDragOver={onListDragOver}
                        onDragLeave={(event) => {
                            if (!event.currentTarget.contains(event.relatedTarget as Node)) {
                                clearSpring()
                                setSlot(null)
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
                            onDragStart={(event) => {
                                event.dataTransfer.effectAllowed = 'move'
                                event.dataTransfer.setData(TODAY_PLACE_MIME, place.id)
                                setDraggingId(place.id)
                            }}
                            onDragEnd={resetDrag}
                            className={cn(
                                'relative flex w-full justify-center transition-opacity duration-150',
                                draggingId === place.id && 'opacity-30',
                                dropping &&
                                    '[&_[data-today-rail-hover]>span:first-child]:bg-[var(--fill-selected)] [&_[data-today-rail-hover]>span:first-child]:ring-2 [&_[data-today-rail-hover]>span:first-child]:ring-[var(--ring)]'
                            )}
                        >
                            <TodayRailTile
                                label={place.name}
                                icon={<TodayPlaceIcon icon={place.icon} />}
                                active={active}
                                draggable={false}
                                onClick={() => openPlace(place.id)}
                                dataAttr={`today-rail-place-${place.builtin ?? 'custom'}`}
                            />
                            <TodayPlaceEditPopover placeId={place.id} />
                        </div>
                    )
                })}
                <button
                    type="button"
                    aria-label="New place"
                    title="New place. Drop anything here to make a place from it."
                    data-attr="today-rail-new-place"
                    onClick={() => createPlace(null)}
                    onDragOver={(event) => {
                        if (isPlaceDrag(event) && !isPlaceReorder(event)) {
                            event.preventDefault()
                            event.stopPropagation()
                            event.dataTransfer.dropEffect = 'copy'
                            clearSpring()
                            setDropTargetPlaceId(null)
                            setNewTileHover(true)
                        }
                    }}
                    onDragLeave={() => setNewTileHover(false)}
                    onDrop={onNewTileDrop}
                    className={cn(
                        'flex size-10 shrink-0 cursor-pointer items-center justify-center rounded-md border border-dashed text-muted-foreground transition-colors [&_svg]:size-4',
                        'border-transparent hover:border-[var(--border)] hover:text-foreground',
                        'group-hover/rail:border-[var(--border)]',
                        newTileHover && 'border-[var(--ring)] bg-[var(--fill-selected)] text-foreground'
                    )}
                >
                    <IconPlus />
                </button>
                {slot && (
                    <div
                        aria-hidden
                        className="pointer-events-none absolute inset-x-3 h-0.5 rounded-full bg-[var(--ring)]"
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
                        <ContextMenuCheckboxItem
                            checked={menuPlace.showPinned}
                            onCheckedChange={(checked) => updatePlace(menuPlace.id, { showPinned: !!checked })}
                        >
                            Show Pinned
                        </ContextMenuCheckboxItem>
                        <ContextMenuCheckboxItem
                            checked={menuPlace.showRecents}
                            onCheckedChange={(checked) => updatePlace(menuPlace.id, { showRecents: !!checked })}
                        >
                            Show Recents
                        </ContextMenuCheckboxItem>
                        <ContextMenuCheckboxItem
                            checked={!!menuPlace.allProducts}
                            onCheckedChange={(checked) => updatePlace(menuPlace.id, { allProducts: !!checked })}
                        >
                            Include all products
                        </ContextMenuCheckboxItem>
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
    )
}
