import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useMemo } from 'react'

import { IconPencil, IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuEmpty,
    DropdownMenuFilterProvider,
    DropdownMenuGroup,
    DropdownMenuInput,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuList,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { getNavProductPages } from '~/layout/panel-layout/navbar/tabs/navProductItems'
import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { projectTreeDataLogic } from '~/layout/panel-layout/ProjectTree/projectTreeDataLogic'
import {
    TodayPlace,
    TodayPlaceItemDraft,
    placePath,
    productLink,
    productPageForHref,
} from '~/layout/today/places/todayPlaces'
import { todayPlacesLogic } from '~/layout/today/places/todayPlacesLogic'
import { FileSystemIconType } from '~/queries/schema/schema-general'

import { todayHomeLogic } from '../home/todayHomeLogic'
import { HomeObjectRow, homeObjectRows } from '../home/todayHomeObjects'

function sidebarAnchor(): Element | null {
    return document.querySelector('.TodayShell__sidebar')
}

function AddRow({
    label,
    meta,
    icon,
    addedTo,
    onClick,
}: {
    label: string
    meta?: string
    icon: JSX.Element
    addedTo?: string
    onClick: () => void
}): JSX.Element {
    const trailing = addedTo ? 'Added' : meta
    return (
        <DropdownMenuItem
            label={`${label} ${meta ?? ''}`}
            disabledReason={addedTo ? `Already in ${addedTo}` : undefined}
            onClick={onClick}
            className="[&>span]:w-full"
        >
            <span className="flex w-full min-w-0 items-center gap-2 text-start">
                <span className="flex size-3.5 shrink-0 items-center justify-center [&_svg]:size-3.5" aria-hidden>
                    {icon}
                </span>
                <span className="min-w-0 flex-1 truncate">{label}</span>
                {trailing && (
                    <Text size="xs" variant="muted" render={<span />} className="shrink-0">
                        {trailing}
                    </Text>
                )}
            </span>
        </DropdownMenuItem>
    )
}

function inPlace(place: TodayPlace, draft: TodayPlaceItemDraft): boolean {
    return (
        draft.kind === 'link' &&
        place.items.some(
            (item) =>
                item.kind === 'link' && placePath(item.href) === placePath(draft.href) && !item.type === !draft.type
        )
    )
}

function currentPageDraft(pathname: string, search: string): TodayPlaceItemDraft | null {
    const page = productPageForHref(pathname)
    if (page && placePath(page.href ?? '') === placePath(pathname)) {
        return productLink(page)
    }
    const title = document.title.split(/ • | \| /)[0]?.trim()
    if (!title) {
        return null
    }
    return {
        kind: 'link',
        href: `${pathname}${search}`,
        label: title,
        iconType: page?.iconType ?? page?.type,
        iconColor: page?.iconColor,
    }
}

export function TodayPlaceHeaderActions(): JSX.Element | null {
    const { activePlace: place, editMode, addMenuOpen } = useValues(todayPlacesLogic)
    const { addItem, setEditMode, setAddMenuOpen } = useActions(todayPlacesLogic)
    const { matchingRecentRows: homeRecentRows } = useValues(todayHomeLogic)
    const { shortcutData } = useValues(projectTreeDataLogic)
    const pinnedRows = useMemo(() => homeObjectRows(shortcutData), [shortcutData])
    const matchingRecentRows = useMemo(() => {
        const pinned = new Set(pinnedRows.map((row) => row.href))
        return homeRecentRows.filter((row) => !pinned.has(row.href))
    }, [homeRecentRows, pinnedRows])
    const { location } = useValues(router)

    if (!place) {
        return null
    }

    const pages = getNavProductPages()
        .filter((page) => page.href)
        .sort((a, b) => productLink(a).label.localeCompare(productLink(b).label))
    const thisPage = currentPageDraft(location.pathname, location.search)
    const records: HomeObjectRow[] = [
        ...pinnedRows,
        ...matchingRecentRows.filter((row) => !pinnedRows.some((pin) => pin.href === row.href)),
    ]
        .filter((row) => !thisPage || thisPage.kind !== 'link' || placePath(row.href) !== placePath(thisPage.href))
        .slice(0, 30)

    const add = (draft: TodayPlaceItemDraft): void => addItem(place.id, draft)

    return (
        <div className="flex items-center gap-1">
            <DropdownMenuFilterProvider autoHighlight>
                <DropdownMenu open={addMenuOpen} onOpenChange={setAddMenuOpen}>
                    <Tooltip>
                        <TooltipTrigger
                            delay={0}
                            render={
                                <DropdownMenuTrigger
                                    render={
                                        <Button
                                            size="icon"
                                            aria-label={`Add to ${place.name}`}
                                            data-attr="today-place-add"
                                            className="data-[popup-open]:bg-fill-selected"
                                        >
                                            <IconPlus />
                                        </Button>
                                    }
                                />
                            }
                        />
                        <TooltipContent>Add to {place.name}</TooltipContent>
                    </Tooltip>
                    <DropdownMenuContent
                        side="right"
                        align="start"
                        sideOffset={8}
                        alignOffset={0}
                        anchor={sidebarAnchor}
                        className="group/colorful-product-icons colorful-product-icons-true w-80"
                    >
                        <DropdownMenuInput
                            autoFocus
                            placeholder="Search products, flags, insights…"
                            aria-label="Search things to add"
                        />
                        <DropdownMenuEmpty>Nothing matches this search</DropdownMenuEmpty>
                        <DropdownMenuList className="max-h-[26rem]">
                            <DropdownMenuGroup>
                                <AddRow
                                    label="New section"
                                    icon={<IconPlus />}
                                    onClick={() => add({ kind: 'section', label: '' })}
                                />
                                {thisPage?.kind === 'link' && (
                                    <AddRow
                                        label={thisPage.label}
                                        meta="This page"
                                        icon={iconForType(thisPage.iconType as FileSystemIconType, thisPage.iconColor)}
                                        addedTo={inPlace(place, thisPage) ? place.name : undefined}
                                        onClick={() => add(thisPage)}
                                    />
                                )}
                            </DropdownMenuGroup>
                            <DropdownMenuSeparator />
                            {records.length > 0 && (
                                <DropdownMenuGroup>
                                    <DropdownMenuLabel>Pinned and recent</DropdownMenuLabel>
                                    {records.map((row) => {
                                        const draft: TodayPlaceItemDraft = {
                                            kind: 'link',
                                            href: row.href,
                                            label: row.name,
                                            type: row.type,
                                        }
                                        return (
                                            <AddRow
                                                key={row.href}
                                                label={row.name}
                                                meta={row.typeCopy.label}
                                                icon={row.icon}
                                                addedTo={inPlace(place, draft) ? place.name : undefined}
                                                onClick={() => add(draft)}
                                            />
                                        )
                                    })}
                                </DropdownMenuGroup>
                            )}
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Products</DropdownMenuLabel>
                                {pages.map((page) => {
                                    const draft = productLink(page)
                                    return (
                                        <AddRow
                                            key={page.href}
                                            label={draft.label}
                                            icon={iconForType(draft.iconType as FileSystemIconType, draft.iconColor)}
                                            addedTo={inPlace(place, draft) ? place.name : undefined}
                                            onClick={() => add(draft)}
                                        />
                                    )
                                })}
                            </DropdownMenuGroup>
                        </DropdownMenuList>
                    </DropdownMenuContent>
                </DropdownMenu>
            </DropdownMenuFilterProvider>
            <Tooltip>
                <TooltipTrigger
                    delay={0}
                    render={
                        <Button
                            size="icon"
                            aria-label={editMode ? 'Done editing' : `Edit ${place.name}`}
                            aria-pressed={editMode}
                            onClick={() => setEditMode(!editMode)}
                            data-attr="today-place-edit-mode"
                            className={editMode ? 'bg-fill-selected text-foreground' : undefined}
                        >
                            <IconPencil />
                        </Button>
                    }
                />
                <TooltipContent>{editMode ? 'Done editing' : `Edit ${place.name}`}</TooltipContent>
            </Tooltip>
        </div>
    )
}
