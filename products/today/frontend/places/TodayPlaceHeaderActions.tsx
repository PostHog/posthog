import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconCheck, IconPencil, IconPlus } from '@posthog/icons'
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
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { getNavProductPages } from '~/layout/panel-layout/navbar/tabs/navProductItems'
import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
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
import { HomeObjectRow } from '../home/todayHomeObjects'

function inPlace(place: TodayPlace, draft: TodayPlaceItemDraft): boolean {
    return (
        draft.kind === 'link' &&
        place.items.some(
            (item) => item.kind === 'link' && placePath(item.href) === placePath(draft.href) && !item.type === !draft.type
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
    const { activePlace: place, editMode } = useValues(todayPlacesLogic)
    const { addItem, setEditMode } = useActions(todayPlacesLogic)
    const { pinnedRows, matchingRecentRows } = useValues(todayHomeLogic)
    const { location } = useValues(router)

    if (!place) {
        return null
    }

    const pages = getNavProductPages().filter((page) => page.href)
    const thisPage = currentPageDraft(location.pathname, location.search)
    const records: HomeObjectRow[] = [
        ...pinnedRows,
        ...matchingRecentRows.filter((row) => !pinnedRows.some((pin) => pin.href === row.href)),
    ].slice(0, 30)

    const add = (draft: TodayPlaceItemDraft): void => addItem(place.id, draft)

    return (
        <div className="flex items-center gap-1">
            <DropdownMenuFilterProvider autoHighlight>
            <DropdownMenu>
                <Tooltip>
                    <TooltipTrigger
                        render={
                            <DropdownMenuTrigger
                                render={
                                    <Button
                                        size="icon"
                                        aria-label={`Add to ${place.name}`}
                                        data-attr="today-place-add"
                                        className="size-7 data-[popup-open]:bg-[var(--fill-selected)]"
                                    >
                                        <IconPlus />
                                    </Button>
                                }
                            />
                        }
                    />
                    <TooltipContent>Add to {place.name}</TooltipContent>
                </Tooltip>
                <DropdownMenuContent align="end" className="w-80">
                        <DropdownMenuInput
                            autoFocus
                            placeholder="Add a product, flag, ticket, insight..."
                            aria-label="Search things to add"
                        />
                        <DropdownMenuEmpty>Nothing matches this search</DropdownMenuEmpty>
                        <DropdownMenuList className="max-h-96">
                            {thisPage && (
                                <DropdownMenuGroup>
                                    <DropdownMenuLabel>This page</DropdownMenuLabel>
                                    <DropdownMenuItem
                                        className="justify-start"
                                        label={thisPage.kind === 'link' ? thisPage.label : ''}
                                        disabled={inPlace(place, thisPage)}
                                        onClick={() => add(thisPage)}
                                    >
                                        {thisPage.kind === 'link' &&
                                            iconForType(thisPage.iconType as FileSystemIconType, thisPage.iconColor)}
                                        <span className="truncate">{thisPage.kind === 'link' && thisPage.label}</span>
                                        {inPlace(place, thisPage) && <IconCheck className="ms-auto" />}
                                    </DropdownMenuItem>
                                </DropdownMenuGroup>
                            )}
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
                                        const added = inPlace(place, draft)
                                        return (
                                            <DropdownMenuItem
                                        className="justify-start"
                                                key={row.href}
                                                label={`${row.name} ${row.typeCopy.label}`}
                                                disabled={added}
                                                onClick={() => add(draft)}
                                            >
                                                {row.icon}
                                                <span className="min-w-0 flex-1 truncate">{row.name}</span>
                                                {added ? (
                                                    <IconCheck />
                                                ) : (
                                                    <span className="text-xs text-muted-foreground">
                                                        {row.typeCopy.label}
                                                    </span>
                                                )}
                                            </DropdownMenuItem>
                                        )
                                    })}
                                </DropdownMenuGroup>
                            )}
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Products</DropdownMenuLabel>
                                {pages.map((page) => {
                                    const draft = productLink(page)
                                    const added = inPlace(place, draft)
                                    return (
                                        <DropdownMenuItem
                                        className="justify-start"
                                            key={page.href}
                                            label={draft.label}
                                            disabled={added}
                                            onClick={() => add(draft)}
                                        >
                                            {iconForType(draft.iconType as FileSystemIconType, draft.iconColor)}
                                            <span className="min-w-0 flex-1 truncate">{draft.label}</span>
                                            {added && <IconCheck />}
                                        </DropdownMenuItem>
                                    )
                                })}
                            </DropdownMenuGroup>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                                        className="justify-start"
                                label="Section heading"
                                onClick={() => {
                                    add({ kind: 'section', label: 'New section' })
                                    setEditMode(true)
                                }}
                            >
                                <IconPlus />
                                Section heading
                            </DropdownMenuItem>
                        </DropdownMenuList>
                </DropdownMenuContent>
            </DropdownMenu>
            </DropdownMenuFilterProvider>
            <Tooltip>
                <TooltipTrigger
                    render={
                        <Button
                            size="icon"
                            variant={editMode ? 'primary' : 'default'}
                            aria-label={editMode ? 'Done editing' : `Edit ${place.name}`}
                            aria-pressed={editMode}
                            data-attr="today-place-edit-mode"
                            className="size-7"
                            onClick={() => setEditMode(!editMode)}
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
