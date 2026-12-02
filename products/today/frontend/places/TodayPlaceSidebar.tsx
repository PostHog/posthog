import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useMemo, useRef, useState } from 'react'

import {
    IconArrowRight,
    IconCopy,
    IconDrag,
    IconPencil,
    IconPlus,
    IconPlusSquare,
    IconTrash,
    IconX,
} from '@posthog/icons'
import {
    Button,
    ContextMenu,
    ContextMenuCheckboxItem,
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
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    cn,
} from '@posthog/quill'

import { projectTreeDataLogic } from '~/layout/panel-layout/ProjectTree/projectTreeDataLogic'
import { TodayPlaceEditPopover } from '~/layout/today/places/TodayPlaceEditPopover'
import {
    TodayPlace,
    TodayPlaceItem,
    TodayPlaceItemDraft,
    TodayPlaceLink,
    isPlaceDrag,
    isPlaceReorder,
    placeContains,
    placeItemIcon,
    placeItemLabel,
    placeItemMeta,
    placeRailIcon,
    placePath,
    readPlaceDrop,
    setPlaceItemDrag,
} from '~/layout/today/places/todayPlaces'
import { todayPlacesLogic } from '~/layout/today/places/todayPlacesLogic'
import { SidebarRow } from '~/layout/today/sidebar/SidebarRow'
import { SidebarSearchList } from '~/layout/today/sidebar/SidebarSearchList'
import { SidebarSection } from '~/layout/today/sidebar/SidebarSection'
import { newestByName } from '~/layout/today/todayNewestByName'
import { TodayPinnedRecentSections } from '~/layout/today/TodayPinnedRecentSections'
import { TodayRecentRow } from '~/layout/today/TodayRecentRow'
import { todayRecentsLogic } from '~/layout/today/todayRecentsLogic'

import { useToolStreamListener } from 'products/posthog_ai/frontend/api/logics'

import { todayHomeLogic } from '../home/todayHomeLogic'
import { HomeObjectRow, homeObjectRows } from '../home/todayHomeObjects'
import { localRecentEntry } from '../rail/todayRailPreviewItems'
import { TodayPlaceSectionTitle } from './TodayPlaceSectionTitle'

const RECENTS_SHOWN = 8
const PLACES_WRITE_TOOLS = [
    'today-places-create',
    'today-places-update',
    'today-places-delete',
    'today-places-items-add',
    'today-places-items-update',
    'today-places-items-remove',
    'today-places-items-move',
    'today-places-display-update',
    'today-places-reset',
]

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
            <ContextMenuSubTrigger>
                {label === 'Copy to' ? <IconCopy /> : <IconArrowRight />}
                {label}
            </ContextMenuSubTrigger>
            <ContextMenuSubContent>
                {places
                    .filter((place) => place.id !== exclude && !place.link)
                    .map((place) => (
                        <ContextMenuItem key={place.id} onClick={() => onPick(place.id)}>
                            {placeRailIcon(place)}
                            {place.name}
                        </ContextMenuItem>
                    ))}
            </ContextMenuSubContent>
        </ContextMenuSub>
    )
}

export function TodayPlaceSidebar(): JSX.Element | null {
    const { activePlace: place, places, editMode, isCollapsed, editTarget } = useValues(todayPlacesLogic)
    const {
        addItem,
        moveItem,
        removeItem,
        setEditTarget,
        setEditMode,
        setAddMenuOpen,
        toggleCollapsed,
        createPlace,
        updatePlace,
        updateItem,
        loadPlaces,
    } = useActions(todayPlacesLogic)
    useToolStreamListener({
        tools: PLACES_WRITE_TOOLS,
        onEvent: (event) => {
            if (event.phase === 'completed') {
                loadPlaces()
            }
        },
    })
    const { matchingRecentRows: homeRecentRows } = useValues(todayHomeLogic)
    const { shortcutData } = useValues(projectTreeDataLogic)
    const pinnedRows = useMemo(() => homeObjectRows(shortcutData), [shortcutData])
    const { monitorRecents, dataRecents, peopleRecents, releaseRecents } = useValues(todayRecentsLogic)
    const matchingRecentRows = useMemo(() => {
        const pinned = new Set(pinnedRows.map((row) => row.href))
        const localRows = homeObjectRows(
            [...releaseRecents, ...monitorRecents, ...dataRecents, ...peopleRecents].map(localRecentEntry)
        )
        const seen = new Set<string>()
        return [...homeRecentRows, ...localRows].filter((row) => {
            if (pinned.has(row.href) || seen.has(row.href)) {
                return false
            }
            seen.add(row.href)
            return true
        })
    }, [homeRecentRows, pinnedRows, monitorRecents, dataRecents, peopleRecents, releaseRecents])
    const { loadRecents } = useActions(todayHomeLogic)
    const { location } = useValues(router)
    useEffect(() => {
        const timer = window.setTimeout(loadRecents, 1500)
        return () => window.clearTimeout(timer)
    }, [location.pathname, loadRecents])
    const [query, setQuery] = useState('')
    const [dropTop, setDropTop] = useState<{ index: number; top: number; zone?: string } | null>(null)
    const [draggingId, setDraggingId] = useState<string | null>(null)
    const [menuTarget, setMenuTarget] = useState<MenuTarget>({ kind: 'empty' })
    const [menuOpen, setMenuOpen] = useState(false)
    const lastMenuItem = useRef<TodayPlaceItem | undefined>(undefined)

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
        const zone = (event.target as HTMLElement).closest<HTMLElement>('[data-place-empty]')
        setDropTop(
            zone
                ? { index: Number(zone.dataset.placeEmptyIndex), top: 0, zone: zone.dataset.placeEmpty }
                : indexAt(event.clientY)
        )
    }

    const onDrop = (event: React.DragEvent): void => {
        if (isPlaceReorder(event)) {
            return
        }
        event.preventDefault()
        const zone = (event.target as HTMLElement).closest<HTMLElement>('[data-place-empty]')
        const index = zone ? Number(zone.dataset.placeEmptyIndex) : indexAt(event.clientY).index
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
                    active={
                        activeItemId === item.id ||
                        (menuOpen && menuTarget.kind === 'item' && menuTarget.itemId === item.id)
                    }
                    dataAttr={`place-sidebar-${item.type ? 'record' : 'product'}`}
                    action={
                        editMode ? (
                            <span className="flex items-center gap-0.5 text-muted-foreground">
                                <IconDrag className="size-3.5 cursor-grab" aria-hidden />
                                <Button
                                    size="icon-xs"
                                    aria-label={`Remove ${label}`}
                                    tooltip={`Remove ${label}`}
                                    onClick={() => removeItem(place.id, item.id)}
                                >
                                    <IconX />
                                </Button>
                            </span>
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
    const matchingRecents = recents.filter((row) => matches(row.name))
    const shownRecents = newestByName(
        matchingRecents,
        (row) => row.name,
        (row) => row.href,
        search ? matchingRecents.length : RECENTS_SHOWN
    )
    const foundMenuItem =
        menuTarget.kind === 'item' ? place.items.find((item) => item.id === menuTarget.itemId) : undefined
    if (foundMenuItem) {
        lastMenuItem.current = foundMenuItem
    }
    const menuItem = foundMenuItem ?? (menuTarget.kind === 'item' ? lastMenuItem.current : undefined)

    return (
        <div
            className="TodayPane group/colorful-product-icons colorful-product-icons-true flex min-h-0 flex-1 flex-col"
            data-quill
        >
            <SidebarSearchList
                query={query}
                onQueryChange={setQuery}
                searchLabel={`Search ${place.name}`}
                dataAttr="place-sidebar-search"
            >
                <ContextMenu onOpenChange={setMenuOpen}>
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
                            <Empty className="mx-1 my-1 w-auto min-h-0 flex-none gap-3 rounded-lg border border-dashed border-border px-4 py-6">
                                <EmptyHeader>
                                    <EmptyTitle>{place.name} is empty</EmptyTitle>
                                    <EmptyDescription>Drag products, flags, tickets or any link here.</EmptyDescription>
                                </EmptyHeader>
                                <EmptyContent>
                                    <Button variant="outline" onClick={() => setAddMenuOpen(true)}>
                                        <IconPlus />
                                        Add to {place.name}
                                    </Button>
                                </EmptyContent>
                            </Empty>
                        )}
                        {groups.map((group) =>
                            group.section
                                ? (() => {
                                      const section = group.section
                                      const renaming =
                                          editTarget?.placeId === place.id && editTarget.itemId === section.id
                                      const collapseKey = `${place.id}:${section.id}`
                                      return (
                                          <div
                                              key={section.id}
                                              data-place-row-index={group.sectionIndex}
                                              data-place-item={section.id}
                                              draggable={!renaming}
                                              onMouseDownCapture={renaming ? undefined : stopRowMouseDown}
                                              onPointerDownCapture={renaming ? undefined : stopRowMouseDown}
                                              onDragStart={(event) => startItemDrag(event, section)}
                                              onDragEnd={() => setDraggingId(null)}
                                              onDoubleClick={() =>
                                                  setEditTarget({ placeId: place.id, itemId: section.id })
                                              }
                                              className={cn('relative', draggingId === section.id && 'opacity-30')}
                                          >
                                              <SidebarSection
                                                  label={section.label}
                                                  open={renaming || search !== '' || !isCollapsed(collapseKey)}
                                                  onToggle={() => toggleCollapsed(collapseKey)}
                                                  divider
                                                  dataAttr="place-sidebar-section"
                                                  heading={
                                                      renaming ? (
                                                          <TodayPlaceSectionTitle
                                                              initial={section.label}
                                                              onCommit={(label) => {
                                                                  updateItem(place.id, section.id, { label })
                                                                  setEditTarget(null)
                                                              }}
                                                              onCancel={() => {
                                                                  if (!section.label) {
                                                                      removeItem(place.id, section.id, true)
                                                                  }
                                                                  setEditTarget(null)
                                                              }}
                                                          />
                                                      ) : null
                                                  }
                                                  actions={
                                                      editMode && !renaming ? (
                                                          <Button
                                                              size="icon-xs"
                                                              aria-label={`Remove ${section.label || 'section'}`}
                                                              tooltip={`Remove ${section.label || 'section'}`}
                                                              onClick={() => removeItem(place.id, section.id)}
                                                          >
                                                              <IconX />
                                                          </Button>
                                                      ) : null
                                                  }
                                              >
                                                  {group.rows.map(renderLink)}
                                                  {group.rows.length === 0 && !search && (
                                                      <div
                                                          data-place-empty={section.id}
                                                          data-place-empty-index={group.sectionIndex + 1}
                                                          className={cn(
                                                              'mx-1 my-0.5 rounded-md border border-dashed px-2 py-1.5 text-xs transition-colors duration-100',
                                                              dropTop?.zone === section.id
                                                                  ? 'border-primary bg-fill-hover text-foreground'
                                                                  : 'border-border text-muted-foreground'
                                                          )}
                                                      >
                                                          {dropTop?.zone === section.id
                                                              ? `Drop to add to ${section.label || 'this section'}`
                                                              : 'Drag items here'}
                                                      </div>
                                                  )}
                                              </SidebarSection>
                                          </div>
                                      )
                                  })()
                                : group.rows.length > 0 && (
                                      <div key="lead" className="flex flex-col gap-px pb-2">
                                          {group.rows.map(renderLink)}
                                      </div>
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
                            emptyHints={{
                                pinned: place.showPinned ? 'Pin a page to keep it here.' : undefined,
                                recents: place.showRecents
                                    ? place.allProducts
                                        ? 'Pages you open show up here.'
                                        : `Pages you open in ${place.name} show up here.`
                                    : undefined,
                            }}
                        />
                        {dropTop && !dropTop.zone && (
                            <div
                                aria-hidden
                                className="pointer-events-none absolute inset-x-2 z-10 h-0.5 rounded-full bg-primary before:absolute before:-start-1 before:-top-0.75 before:size-2 before:rounded-full before:border-2 before:border-primary before:bg-background"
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
                                <ContextMenuItem
                                    onClick={() => setEditTarget({ placeId: place.id, itemId: menuItem.id })}
                                >
                                    <IconPencil />
                                    {menuItem.kind === 'section' ? 'Rename…' : 'Rename and change icon…'}
                                </ContextMenuItem>
                                {menuItem.kind === 'link' && (
                                    <>
                                        <PlaceTargetsSub
                                            label="Move to"
                                            places={places}
                                            exclude={place.id}
                                            onPick={(placeId) =>
                                                moveItem(place.id, menuItem.id, placeId, undefined, false)
                                            }
                                        />
                                        <PlaceTargetsSub
                                            label="Copy to"
                                            places={places}
                                            exclude={place.id}
                                            onPick={(placeId) =>
                                                moveItem(place.id, menuItem.id, placeId, undefined, true)
                                            }
                                        />
                                        <ContextMenuItem
                                            onClick={() => {
                                                const { id: _, ...draft } = menuItem
                                                createPlace(draft)
                                            }}
                                        >
                                            <IconPlusSquare />
                                            New place with this
                                        </ContextMenuItem>
                                    </>
                                )}
                                <ContextMenuSeparator />
                                <ContextMenuItem
                                    variant="destructive"
                                    onClick={() => removeItem(place.id, menuItem.id)}
                                >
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
                                    <IconPlusSquare />
                                    New place with this
                                </ContextMenuItem>
                            </>
                        ) : (
                            <>
                                <ContextMenuItem onClick={() => addItem(place.id, { kind: 'section', label: '' })}>
                                    <IconPlus />
                                    Add section
                                </ContextMenuItem>
                                <ContextMenuItem onClick={() => setEditMode(!editMode)}>
                                    <IconPencil />
                                    {editMode ? 'Done editing' : `Edit ${place.name}`}
                                </ContextMenuItem>
                                <ContextMenuSeparator />
                                <ContextMenuGroup>
                                    <ContextMenuLabel>Automatic sections</ContextMenuLabel>
                                    <ContextMenuCheckboxItem
                                        checked={place.showPinned}
                                        onCheckedChange={() => updatePlace(place.id, { showPinned: !place.showPinned })}
                                    >
                                        Pinned
                                    </ContextMenuCheckboxItem>
                                    <ContextMenuCheckboxItem
                                        checked={place.showRecents}
                                        onCheckedChange={() =>
                                            updatePlace(place.id, { showRecents: !place.showRecents })
                                        }
                                    >
                                        Recents
                                    </ContextMenuCheckboxItem>
                                    <ContextMenuCheckboxItem
                                        checked={!!place.allProducts}
                                        onCheckedChange={() =>
                                            updatePlace(place.id, { allProducts: !place.allProducts })
                                        }
                                    >
                                        From all products
                                    </ContextMenuCheckboxItem>
                                </ContextMenuGroup>
                            </>
                        )}
                    </ContextMenuContent>
                </ContextMenu>
            </SidebarSearchList>
            {editMode && (
                <div className="flex items-center justify-between gap-2 border-t border-border px-2 py-2">
                    <Button onClick={() => addItem(place.id, { kind: 'section', label: '' })}>
                        <IconPlus />
                        New section
                    </Button>
                    <Button variant="outline" onClick={() => setEditMode(false)}>
                        Done
                    </Button>
                </div>
            )}
        </div>
    )
}
