import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useMemo, useState } from 'react'

import { IconCopy, IconPencil, IconPlus, IconTrash, IconX } from '@posthog/icons'
import {
    Button,
    ContextMenu,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuLabel,
    ContextMenuSeparator,
    ContextMenuSub,
    ContextMenuSubContent,
    ContextMenuSubTrigger,
    ContextMenuTrigger,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    cn,
} from '@posthog/quill'

import { SidebarRow } from '~/layout/today/sidebar/SidebarRow'
import { SidebarSearchList } from '~/layout/today/sidebar/SidebarSearchList'
import { SidebarSection } from '~/layout/today/sidebar/SidebarSection'
import { TodayPlaceEditPopover } from '~/layout/today/places/TodayPlaceEditPopover'
import {
    TodayPlace,
    TodayPlaceItem,
    TodayPlaceItemDraft,
    TodayPlaceLink,
    TodayPlaceIcon,
    isPlaceDrag,
    isPlaceReorder,
    placeContains,
    placeItemIcon,
    placeItemLabel,
    placeItemMeta,
    placePath,
    readPlaceDrop,
    setPlaceItemDrag,
} from '~/layout/today/places/todayPlaces'
import { todayPlacesLogic } from '~/layout/today/places/todayPlacesLogic'
import { TodayPinnedRecentSections } from '~/layout/today/TodayPinnedRecentSections'
import { TodayRecentRow } from '~/layout/today/TodayRecentRow'

import { todayHomeLogic } from '../home/todayHomeLogic'
import { HomeObjectRow } from '../home/todayHomeObjects'

const RECENTS_SHOWN = 8

function stopRowMouseDown(event: React.MouseEvent | React.PointerEvent): void {
    if (event.button === 0) {
        event.stopPropagation()
    }
}

interface PlaceGroup {
    section: (TodayPlaceItem & { kind: 'section' }) | null
    sectionIndex: number
    rows: { item: TodayPlaceLink; index: number }[]
}

function groupItems(items: TodayPlaceItem[]): PlaceGroup[] {
    const groups: PlaceGroup[] = [{ section: null, sectionIndex: -1, rows: [] }]
    items.forEach((item, index) => {
        if (item.kind === 'section') {
            groups.push({ section: item, sectionIndex: index, rows: [] })
        } else {
            groups[groups.length - 1].rows.push({ item, index })
        }
    })
    return groups
}

function recordDraft(row: HomeObjectRow): TodayPlaceItemDraft {
    return { kind: 'link', href: row.href, label: row.name, type: row.type }
}

type MenuTarget = { kind: 'item'; itemId: string } | { kind: 'record'; row: HomeObjectRow } | { kind: 'empty' }

function PlaceTargetsSub({
    label,
    places,
    exclude,
    onPick,
}: {
    label: string
    places: TodayPlace[]
    exclude?: string
    onPick: (placeId: string) => void
}): JSX.Element {
    return (
        <ContextMenuSub>
            <ContextMenuSubTrigger>{label}</ContextMenuSubTrigger>
            <ContextMenuSubContent>
                {places
                    .filter((place) => place.id !== exclude)
                    .map((place) => (
                        <ContextMenuItem key={place.id} onClick={() => onPick(place.id)}>
                            <TodayPlaceIcon icon={place.icon} />
                            {place.name}
                        </ContextMenuItem>
                    ))}
            </ContextMenuSubContent>
        </ContextMenuSub>
    )
}

export function TodayPlaceSidebar(): JSX.Element | null {
    const { activePlace: place, places, editMode, isCollapsed } = useValues(todayPlacesLogic)
    const {
        addItem,
        moveItem,
        removeItem,
        setEditTarget,
        setEditMode,
        toggleCollapsed,
        createPlace,
        updatePlace,
    } = useActions(todayPlacesLogic)
    const { pinnedRows, matchingRecentRows } = useValues(todayHomeLogic)
    const { loadRecents } = useActions(todayHomeLogic)
    const { location } = useValues(router)
    useEffect(() => {
        const timer = window.setTimeout(loadRecents, 1500)
        return () => window.clearTimeout(timer)
    }, [location.pathname, loadRecents])
    const [query, setQuery] = useState('')
    const [dropTop, setDropTop] = useState<{ index: number; top: number } | null>(null)
    const [draggingId, setDraggingId] = useState<string | null>(null)
    const [menuTarget, setMenuTarget] = useState<MenuTarget>({ kind: 'empty' })

    const search = query.trim().toLowerCase()
    const matches = (label: string): boolean => !search || label.toLowerCase().includes(search)

    const { pins, recents } = useMemo(() => {
        if (!place) {
            return { pins: [], recents: [] }
        }
        const listed = new Set(
            place.items.flatMap((item) => (item.kind === 'link' && item.type ? [placePath(item.href)] : []))
        )
        const belongs = (row: HomeObjectRow): boolean =>
            !listed.has(placePath(row.href)) && (!!place.allProducts || placeContains(place, row.href, row.type))
        return {
            pins: place.showPinned ? pinnedRows.filter(belongs) : [],
            recents: place.showRecents ? matchingRecentRows.filter(belongs) : [],
        }
    }, [place, pinnedRows, matchingRecentRows])

    if (!place) {
        return null
    }

    const groups = groupItems(place.items)
    const activePath = placePath(location.pathname)
    const activeItemId = (() => {
        let best: { id: string; length: number } | null = null
        for (const item of place.items) {
            if (item.kind !== 'link') {
                continue
            }
            const linkPath = placePath(item.href)
            const length =
                linkPath === activePath
                    ? linkPath.length + 1000
                    : linkPath !== '/' && activePath.startsWith(`${linkPath}/`)
                      ? linkPath.length
                      : -1
            if (length >= 0 && (!best || length > best.length)) {
                best = { id: item.id, length }
            }
        }
        return best?.id
    })()

    const indexAt = (clientY: number): { index: number; top: number } => {
        const container = document.querySelector<HTMLElement>('.TodayPlaceList')
        const containerTop = container?.getBoundingClientRect().top ?? 0
        const rows = Array.from(container?.querySelectorAll<HTMLElement>('[data-place-row-index]') ?? [])
        for (const row of rows) {
            const rect = row.getBoundingClientRect()
            if (clientY < rect.top + rect.height / 2) {
                return { index: Number(row.dataset.placeRowIndex), top: rect.top - containerTop - 1 }
            }
        }
        const last = rows.at(-1)?.getBoundingClientRect()
        return { index: place.items.length, top: (last ? last.bottom : containerTop + 4) - containerTop }
    }

    const onDragOver = (event: React.DragEvent): void => {
        if (!isPlaceDrag(event) || isPlaceReorder(event)) {
            return
        }
        event.preventDefault()
        event.dataTransfer.dropEffect = event.altKey ? 'copy' : 'move'
        setDropTop(indexAt(event.clientY))
    }

    const onDrop = (event: React.DragEvent): void => {
        if (isPlaceReorder(event)) {
            return
        }
        event.preventDefault()
        const { index } = indexAt(event.clientY)
        const drop = readPlaceDrop(event)
        setDropTop(null)
        setDraggingId(null)
        if (!drop) {
            return
        }
        if (drop.fromPlaceId && drop.itemId) {
            moveItem(drop.fromPlaceId, drop.itemId, place.id, index, drop.fromPlaceId !== place.id && event.altKey)
            return
        }
        addItem(place.id, drop.item, index)
    }

    const startItemDrag = (event: React.DragEvent, item: TodayPlaceItem): void => {
        event.stopPropagation()
        const { id: _, ...draft } = item
        setPlaceItemDrag(event, { item: draft as TodayPlaceItemDraft, fromPlaceId: place.id, itemId: item.id })
        setDraggingId(item.id)
    }

    const renderLink = ({ item, index }: { item: TodayPlaceLink; index: number }): JSX.Element | null => {
        const label = placeItemLabel(item)
        if (!matches(label)) {
            return null
        }
        return (
            <div
                key={item.id}
                data-place-row-index={index}
                data-place-item={item.id}
                draggable
                onMouseDownCapture={stopRowMouseDown}
                onPointerDownCapture={stopRowMouseDown}
                onDragStart={(event) => startItemDrag(event, item)}
                onDragEnd={() => setDraggingId(null)}
                className={cn('relative', draggingId === item.id && 'opacity-30')}
            >
                <SidebarRow
                    value={`place:${item.id}`}
                    label={label}
                    icon={placeItemIcon(item)}
                    meta={placeItemMeta(item)}
                    to={item.href}
                    active={activeItemId === item.id}
                    dataAttr={`place-sidebar-${item.type ? 'record' : 'product'}`}
                    action={
                        editMode ? (
                            <Button
                                size="icon"
                                variant="default"
                                aria-label={`Remove ${label}`}
                                className="size-6 [&_svg]:size-3.5"
                                onClick={() => removeItem(place.id, item.id)}
                            >
                                <IconX />
                            </Button>
                        ) : null
                    }
                    actionVisible={editMode}
                />
                <TodayPlaceEditPopover placeId={place.id} itemId={item.id} />
            </div>
        )
    }

    const renderRecord = (row: HomeObjectRow, dataAttr: string): JSX.Element => (
        <div
            key={row.href}
            data-place-record={row.href}
            draggable
            onMouseDownCapture={stopRowMouseDown}
            onPointerDownCapture={stopRowMouseDown}
            onDragStart={(event) => {
                event.stopPropagation()
                setPlaceItemDrag(event, { item: recordDraft(row) })
            }}
        >
            <TodayRecentRow
                recent={row}
                icon={row.icon}
                typeCopy={row.typeCopy}
                active={placePath(row.href) === activePath}
                dataAttr={dataAttr}
            />
        </div>
    )

    const shownPins = pins.filter((row) => matches(row.name))
    const shownRecents = recents.filter((row) => matches(row.name)).slice(0, search ? undefined : RECENTS_SHOWN)
    const menuItem = menuTarget.kind === 'item' ? place.items.find((item) => item.id === menuTarget.itemId) : undefined

    return (
        <div className="TodayPane group/colorful-product-icons colorful-product-icons-true flex min-h-0 flex-1 flex-col" data-quill>
            <SidebarSearchList
                query={query}
                onQueryChange={setQuery}
                searchLabel={`Search ${place.name}`}
                dataAttr="place-sidebar-search"
            >
                <ContextMenu>
                    <ContextMenuTrigger
                        render={
                            <div
                                className="TodayPlaceList relative flex min-h-full flex-col pb-6"
                                onContextMenuCapture={(event) => {
                                    const target = event.target as HTMLElement
                                    const itemId = target.closest<HTMLElement>('[data-place-item]')?.dataset.placeItem
                                    const href = target.closest<HTMLElement>('[data-place-record]')?.dataset.placeRecord
                                    const row = href
                                        ? [...pins, ...recents].find((candidate) => candidate.href === href)
                                        : undefined
                                    setMenuTarget(
                                        itemId
                                            ? { kind: 'item', itemId }
                                            : row
                                              ? { kind: 'record', row }
                                              : { kind: 'empty' }
                                    )
                                }}
                                onDragOver={onDragOver}
                                onDragLeave={(event) => {
                                    if (!event.currentTarget.contains(event.relatedTarget as Node)) {
                                        setDropTop(null)
                                    }
                                }}
                                onDrop={onDrop}
                            />
                        }
                    >
                        {place.items.length === 0 && !search && (
                            <Empty className="mx-1 my-2 rounded-md border border-dashed border-[var(--border)] py-6">
                                <EmptyHeader>
                                    <EmptyTitle>{place.name} is empty</EmptyTitle>
                                    <EmptyDescription>
                                        Drag products, flags, tickets or any link here, or click + to add them.
                                    </EmptyDescription>
                                </EmptyHeader>
                            </Empty>
                        )}
                        {groups.map((group) =>
                            group.section ? (
                                <div
                                    key={group.section.id}
                                    data-place-row-index={group.sectionIndex}
                                    data-place-item={group.section.id}
                                    draggable
                onMouseDownCapture={stopRowMouseDown}
                onPointerDownCapture={stopRowMouseDown}
                                    onDragStart={(event) => group.section && startItemDrag(event, group.section)}
                                    onDragEnd={() => setDraggingId(null)}
                                    onDoubleClick={() =>
                                        group.section && setEditTarget({ placeId: place.id, itemId: group.section.id })
                                    }
                                    className={cn('relative', draggingId === group.section.id && 'opacity-30')}
                                >
                                    <SidebarSection
                                        label={group.section.label}
                                        open={search !== '' || !isCollapsed(`${place.id}:${group.section.id}`)}
                                        onToggle={() => group.section && toggleCollapsed(`${place.id}:${group.section.id}`)}
                                        divider
                                        dataAttr="place-sidebar-section"
                                        actions={
                                            editMode ? (
                                                <Button
                                                    size="icon"
                                                    aria-label="Remove section"
                                                    className="size-6 [&_svg]:size-3.5"
                                                    onClick={() => group.section && removeItem(place.id, group.section.id)}
                                                >
                                                    <IconX />
                                                </Button>
                                            ) : null
                                        }
                                    >
                                        {group.rows.map(renderLink)}
                                        {group.rows.length === 0 && editMode && (
                                            <div className="px-2 py-1 text-xs text-muted-foreground">
                                                Drop items here
                                            </div>
                                        )}
                                    </SidebarSection>
                                    <TodayPlaceEditPopover placeId={place.id} itemId={group.section.id} />
                                </div>
                            ) : (
                                group.rows.length > 0 && (
                                    <div key="lead" className="flex flex-col gap-px pb-2">
                                        {group.rows.map(renderLink)}
                                    </div>
                                )
                            )
                        )}
                        <TodayPinnedRecentSections
                            pins={shownPins}
                            recents={shownRecents}
                            renderPin={(row) => renderRecord(row, 'place-sidebar-pinned')}
                            renderRecent={(row) => renderRecord(row, 'place-sidebar-recent')}
                            isSectionOpen={(section) => search !== '' || !isCollapsed(`${place.id}:${section}`)}
                            onToggleSection={(section) => toggleCollapsed(`${place.id}:${section}`)}
                            searching={search !== ''}
                            dataAttrPrefix="place"
                        />
                        {dropTop && (
                            <div
                                aria-hidden
                                className="pointer-events-none absolute inset-x-2 z-10 h-0.5 rounded-full bg-[var(--ring)]"
                                style={{ top: dropTop.top }}
                            />
                        )}
                    </ContextMenuTrigger>
                    <ContextMenuContent className="min-w-52">
                        {menuItem ? (
                            <>
                                <ContextMenuGroup>
                                    <ContextMenuLabel>{placeItemLabel(menuItem)}</ContextMenuLabel>
                                </ContextMenuGroup>
                                <ContextMenuItem onClick={() => setEditTarget({ placeId: place.id, itemId: menuItem.id })}>
                                    <IconPencil />
                                    {menuItem.kind === 'section' ? 'Rename section' : 'Rename and change icon'}
                                </ContextMenuItem>
                                {menuItem.kind === 'link' && (
                                    <>
                                        <PlaceTargetsSub
                                            label="Move to"
                                            places={places}
                                            exclude={place.id}
                                            onPick={(placeId) => moveItem(place.id, menuItem.id, placeId, undefined, false)}
                                        />
                                        <PlaceTargetsSub
                                            label="Copy to"
                                            places={places}
                                            exclude={place.id}
                                            onPick={(placeId) => moveItem(place.id, menuItem.id, placeId, undefined, true)}
                                        />
                                        <ContextMenuItem
                                            onClick={() => {
                                                const { id: _, ...draft } = menuItem
                                                createPlace(draft)
                                            }}
                                        >
                                            <IconCopy />
                                            New place with this
                                        </ContextMenuItem>
                                    </>
                                )}
                                <ContextMenuSeparator />
                                <ContextMenuItem variant="destructive" onClick={() => removeItem(place.id, menuItem.id)}>
                                    <IconTrash />
                                    Remove from {place.name}
                                </ContextMenuItem>
                            </>
                        ) : menuTarget.kind === 'record' ? (
                            <>
                                <ContextMenuGroup>
                                    <ContextMenuLabel>{menuTarget.row.name}</ContextMenuLabel>
                                </ContextMenuGroup>
                                <ContextMenuItem onClick={() => addItem(place.id, recordDraft(menuTarget.row))}>
                                    <IconPlus />
                                    Keep in {place.name}
                                </ContextMenuItem>
                                <PlaceTargetsSub
                                    label="Add to"
                                    places={places}
                                    exclude={place.id}
                                    onPick={(placeId) => addItem(placeId, recordDraft(menuTarget.row))}
                                />
                                <ContextMenuItem onClick={() => createPlace(recordDraft(menuTarget.row))}>
                                    <IconCopy />
                                    New place with this
                                </ContextMenuItem>
                            </>
                        ) : (
                            <>
                                <ContextMenuItem
                                    onClick={() => addItem(place.id, { kind: 'section', label: 'New section' })}
                                >
                                    <IconPlus />
                                    Add section
                                </ContextMenuItem>
                                <ContextMenuItem onClick={() => setEditMode(!editMode)}>
                                    <IconPencil />
                                    {editMode ? 'Done editing' : `Edit ${place.name}`}
                                </ContextMenuItem>
                                <ContextMenuSeparator />
                                <ContextMenuItem onClick={() => updatePlace(place.id, { showPinned: !place.showPinned })}>
                                    {place.showPinned ? 'Hide Pinned' : 'Show Pinned'}
                                </ContextMenuItem>
                                <ContextMenuItem
                                    onClick={() => updatePlace(place.id, { showRecents: !place.showRecents })}
                                >
                                    {place.showRecents ? 'Hide Recents' : 'Show Recents'}
                                </ContextMenuItem>
                            </>
                        )}
                    </ContextMenuContent>
                </ContextMenu>
            </SidebarSearchList>
            {editMode && (
                <div className="flex items-center gap-2 border-t border-[var(--border)] px-3 py-2">
                    <span className="flex-1 text-xs text-muted-foreground">Drag to reorder. Right-click for more.</span>
                    <Button
                        size="sm"
                        variant="outline"
                        onClick={() => addItem(place.id, { kind: 'section', label: 'New section' })}
                    >
                        <IconPlus />
                        Section
                    </Button>
                    <Button size="sm" variant="primary" onClick={() => setEditMode(false)}>
                        Done
                    </Button>
                </div>
            )}
        </div>
    )
}

