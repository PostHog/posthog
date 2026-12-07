import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useRef, useState } from 'react'

import { IconCopy, IconPencil, IconPlus, IconSidebarOpen, IconTrash } from '@posthog/icons'
import {
    ContextMenu,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuLabel,
    ContextMenuRadioGroup,
    ContextMenuRadioItem,
    ContextMenuSeparator,
    ContextMenuTrigger,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
    cn,
} from '@posthog/quill'

import { TodayRailTile } from '../TodayRailTile'
import { todayShellLogic } from '../todayShellLogic'
import { TodayRailDisplay } from '../todayShellSizes'
import { TodayPlaceAutoSectionsMenuGroup } from './TodayPlaceAutoSectionsMenuGroup'
import { TodayPlaceDragGhost, hideNativeDragImage } from './TodayPlaceDragGhost'
import { TodayPlaceEditPopover } from './TodayPlaceEditPopover'
import {
    TODAY_PLACE_MIME,
    TodayPlace,
    isPlaceDrag,
    isPlaceReorder,
    placeCanDuplicate,
    placeHoldsItems,
    placeMatchStrength,
    placeRailIcon,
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
const TILE_EDGE_RATIO = 0.25

interface RailDropSlot {
    index: number
    top: number
}

export function TodayPlaceRail(): JSX.Element {
    const { places, activePlace, legacyPane, sidebarVisible, removableDrag, linkAvailable } =
        useValues(todayPlacesLogic)
    const { railDisplay, railIconOnly: iconOnly } = useValues(todayShellLogic)
    const { setRailDisplay } = useActions(todayShellLogic)
    const { location } = useValues(router)
    const {
        openPlace,
        createPlace,
        createLinkPlace,
        convertLinkToPlace,
        removePlace,
        duplicatePlace,
        movePlace,
        addItem,
        moveItem,
        resetPlaces,
        setEditTarget,
        setActivePlaceId,
        startRemovableDrag,
        endRemovableDrag,
    } = useActions(todayPlacesLogic)
    const [menuPlaceId, setMenuPlaceId] = useState<string | null>(null)
    const [menuOpen, setMenuOpen] = useState(false)
    const [slot, setSlotState] = useState<RailDropSlot | null>(null)
    const [dropTargetPlaceId, setDropTargetPlaceId] = useState<string | null>(null)
    const setSlot = (next: RailDropSlot | null): void =>
        setSlotState((prev) => (prev?.index === next?.index && prev?.top === next?.top ? prev : next))
    const springRef = useRef<{ placeId: string; timer: number } | null>(null)
    const lastMenuPlace = useRef<TodayPlace | null>(null)

    const clearSpring = (): void => {
        if (springRef.current) {
            window.clearTimeout(springRef.current.timer)
            springRef.current = null
        }
    }
    const resetDrag = (): void => {
        clearSpring()
        setSlot(null)
        setDropTargetPlaceId(null)
        endRemovableDrag()
        window.setTimeout(releaseTileFocus, 0)
    }

    const tiles = (): HTMLElement[] =>
        Array.from(
            document
                .querySelector<HTMLElement>('.TodayPlaceRail')
                ?.querySelectorAll<HTMLElement>('[data-place-tile]') ?? []
        )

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
            if (clientY < rect.top || clientY > rect.bottom) {
                continue
            }
            const placeId = element.dataset.placeTile ?? null
            const edge = rect.height * TILE_EDGE_RATIO
            const nearEdge = clientY < rect.top + edge || clientY > rect.bottom - edge
            // oxlint-disable-next-line react-doctor/js-index-maps
            const place = places.find((candidate) => candidate.id === placeId)
            return nearEdge || !place || !placeHoldsItems(place) ? null : placeId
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
        setDropTargetPlaceId(placeId)
        if (!placeId) {
            event.dataTransfer.dropEffect = 'copy'
            clearSpring()
            setSlot(slotFor(event.clientY))
            return
        }
        event.dataTransfer.dropEffect = event.altKey ? 'copy' : 'move'
        setSlot(null)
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
        const linkIndex = slotFor(event.clientY).index
        const drop = readPlaceDrop(event)
        resetDrag()
        if (!drop) {
            return
        }
        if (!placeId) {
            createLinkPlace(drop.item, linkIndex)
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

    const foundMenuPlace = places.find((place) => place.id === menuPlaceId) ?? null
    if (foundMenuPlace) {
        lastMenuPlace.current = foundMenuPlace
    }
    const menuPlace = foundMenuPlace ?? (menuPlaceId ? lastMenuPlace.current : null)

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
                            className={cn(
                                'TodayPlaceRail relative -my-4 flex min-h-0 w-full flex-1 flex-col items-center overflow-y-auto overflow-x-hidden py-4 [scrollbar-width:none] [mask-image:linear-gradient(to_bottom,transparent,black_16px,black_calc(100%-16px),transparent)]',
                                iconOnly ? 'gap-1.5' : 'gap-3'
                            )}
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
                    {places
                        .filter((place) => !place.link || linkAvailable(place.link.href))
                        .map((place) => {
                            const shown = place.link
                                ? placeMatchStrength(place, location.pathname) >= 0
                                : sidebarVisible
                            const active = !legacyPane && activePlace?.id === place.id && shown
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
                                        hideNativeDragImage(event)
                                        startRemovableDrag({ placeId: place.id })
                                    }}
                                    onDragEnd={resetDrag}
                                    className={cn(
                                        'relative flex w-full justify-center transition-opacity duration-150',
                                        removableDrag?.placeId === place.id && !removableDrag.itemId && 'opacity-30',
                                        menuOpen &&
                                            menuPlaceId === place.id &&
                                            '[&_[data-today-rail-hover]>span:first-child]:bg-[var(--fill-hover)] [&_[data-today-rail-hover]]:text-foreground',
                                        dropping &&
                                            '[&_[data-today-rail-hover]>span:first-child]:bg-[var(--fill-selected)] [&_[data-today-rail-hover]>span:first-child]:ring-2 [&_[data-today-rail-hover]>span:first-child]:ring-[var(--primary)]'
                                    )}
                                >
                                    <Tooltip disabled={!iconOnly}>
                                        <TooltipTrigger
                                            delay={150}
                                            render={
                                                <TodayRailTile
                                                    label={place.name}
                                                    icon={placeRailIcon(place)}
                                                    active={active}
                                                    to={place.link?.href}
                                                    draggable={false}
                                                    iconOnly={iconOnly}
                                                    onClick={() => {
                                                        openPlace(place.id)
                                                        window.setTimeout(releaseTileFocus, 0)
                                                    }}
                                                    dataAttr={`today-rail-place-${place.builtin ?? (place.link ? 'link' : 'custom')}`}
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
                                Rename and change icon…
                            </ContextMenuItem>
                            {menuPlace.link ? (
                                <ContextMenuItem onClick={() => convertLinkToPlace(menuPlace.id)}>
                                    <IconSidebarOpen />
                                    Turn into a place with a sidebar
                                </ContextMenuItem>
                            ) : (
                                placeCanDuplicate(menuPlace) && (
                                    <ContextMenuItem onClick={() => duplicatePlace(menuPlace.id)}>
                                        <IconCopy />
                                        Duplicate
                                    </ContextMenuItem>
                                )
                            )}
                            <ContextMenuSeparator />
                            {placeHoldsItems(menuPlace) && (
                                <>
                                    <TodayPlaceAutoSectionsMenuGroup place={menuPlace} />
                                    <ContextMenuSeparator />
                                </>
                            )}
                            <ContextMenuItem variant="destructive" onClick={() => removePlace(menuPlace.id)}>
                                <IconTrash />
                                Remove from rail
                            </ContextMenuItem>
                            <ContextMenuSeparator />
                            <ContextMenuItem onClick={() => createPlace(null)}>
                                <IconPlus />
                                New place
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
                    <ContextMenuSeparator />
                    <ContextMenuGroup>
                        <ContextMenuLabel>Show</ContextMenuLabel>
                        <ContextMenuRadioGroup
                            value={railDisplay}
                            onValueChange={(value) => setRailDisplay(value as TodayRailDisplay)}
                        >
                            <ContextMenuRadioItem value="icons-labels" closeOnClick>
                                Icons and labels
                            </ContextMenuRadioItem>
                            <ContextMenuRadioItem value="icons" closeOnClick>
                                Icons only
                            </ContextMenuRadioItem>
                        </ContextMenuRadioGroup>
                    </ContextMenuGroup>
                </ContextMenuContent>
            </ContextMenu>
            <TodayPlaceDragGhost />
        </>
    )
}
