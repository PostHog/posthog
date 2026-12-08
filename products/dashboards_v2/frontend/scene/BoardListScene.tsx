import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useMemo, useState } from 'react'
import { useInView } from 'react-intersection-observer'

import { IconArrowUpRight, IconEllipsis, IconPlusSmall, IconTrash } from '@posthog/icons'
import {
    Button,
    Card,
    DataTable,
    type DataTableProps,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    FilterClearItem,
    FilterMenuTrigger,
    FilterOption,
    FilterRadioSubMenu,
    Text,
} from '@posthog/quill'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { NotFound } from 'lib/components/NotFound'
import { QuillCreatedBySubMenu } from 'lib/components/QuillCreatedBySubMenu'
import { QuillDataTableSkeleton } from 'lib/components/QuillDataTableSkeleton/QuillDataTableSkeleton'
import { QuillEmptyCell } from 'lib/components/QuillTableCells/QuillEmptyCell'
import { QuillTimeCell } from 'lib/components/QuillTableCells/QuillTimeCell'
import { FEATURE_FLAGS } from 'lib/constants'
// oxlint-disable-next-line no-restricted-imports
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { AnalyticsOwner } from 'scenes/analytics/AnalyticsOwner'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneMenuBar, SceneMenuBarItem, SceneMenuBarMenu } from '~/layout/scenes/components/SceneMenuBar'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { membersLogic } from '~/models/membersLogic'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { BoardListItemApi } from 'products/dashboards/frontend/generated/api.schemas'

import { accessLevelOf } from '../dashboard/saved/boardApi'
import { BOARD_LIST_SORT_LABELS, BoardListSort, boardListSceneLogic, isBoardListSort } from './boardListSceneLogic'

type ColumnDef<T> = DataTableProps<T, unknown>['columns'][number]

// Older-first orders are only reachable from a column header, so each joins the menu only while it is in force.
const MENU_SORTS: BoardListSort[] = ['-last_modified_at', '-last_viewed_at', 'title']

function sortOptions(sort: BoardListSort): FilterOption<BoardListSort>[] {
    const sorts = MENU_SORTS.includes(sort) ? MENU_SORTS : [...MENU_SORTS, sort]
    return sorts.map((value) => ({ value, label: BOARD_LIST_SORT_LABELS[value] }))
}

function toSorting(sort: BoardListSort): { id: string; desc: boolean }[] {
    return [{ id: sort.replace('-', ''), desc: sort.startsWith('-') }]
}

function fromSorting({ id, desc }: { id: string; desc: boolean }): BoardListSort | undefined {
    const order = `${desc ? '-' : ''}${id}`
    return isBoardListSort(order) ? order : undefined
}

export const scene: SceneExport = {
    component: BoardListScene,
    logic: boardListSceneLogic,
}

export function BoardListScene(): JSX.Element {
    return (
        <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2} fallback={<NotFound object="page" />}>
            <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2_USERS} fallback={<NotFound object="page" />}>
                <BoardList />
            </FlaggedFeature>
        </FlaggedFeature>
    )
}

function BoardList(): JSX.Element {
    const { createBoard, loadBoards } = useActions(boardListSceneLogic)
    const { creatingBoard, boardsLoadFailed } = useValues(boardListSceneLogic)
    const editDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Dashboard,
        AccessControlLevel.Editor
    )

    return (
        <SceneContent className="min-h-0 flex-1 pb-4">
            <SceneMenuBar>
                <SceneMenuBarMenu label="File" dataAttr="dashboards-v2-menubar-file">
                    <SceneMenuBarItem
                        data-attr="dashboards-v2-menubar-new-dashboard"
                        disabledReason={editDisabledReason ?? (creatingBoard ? 'Creating a dashboard…' : undefined)}
                        onClick={createBoard}
                    >
                        <IconPlusSmall />
                        New dashboard
                    </SceneMenuBarItem>
                </SceneMenuBarMenu>
            </SceneMenuBar>
            <SceneTitleSection
                name="Dashboards v2"
                resourceType={{ type: sceneConfigurations[Scene.Dashboards].iconType || 'default_icon_type' }}
                actions={
                    <div className="flex items-center gap-2">
                        <Button
                            variant="outline"
                            data-attr="dashboards-v2-demo"
                            render={<LinkPrimitive to={urls.dashboardV2()} />}
                        >
                            Demo dashboard
                        </Button>
                        <Button
                            variant="primary"
                            data-attr="dashboards-v2-new-dashboard"
                            loading={creatingBoard}
                            disabledReason={editDisabledReason ?? undefined}
                            onClick={createBoard}
                        >
                            New dashboard
                        </Button>
                    </div>
                }
            />
            {boardsLoadFailed ? (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>Could not load dashboards</EmptyTitle>
                        <EmptyDescription>Something went wrong fetching your dashboards.</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button size="sm" variant="outline" onClick={() => loadBoards(null)}>
                            Try again
                        </Button>
                    </EmptyContent>
                </Empty>
            ) : (
                <div data-quill className="flex min-h-0 flex-col gap-3">
                    <BoardListFilters />
                    <BoardTable />
                </div>
            )}
        </SceneContent>
    )
}

// Starts the next page before the end of the list comes into view, so scrolling rarely waits.
const SCROLL_PREFETCH_MARGIN = '1200px 0px'

function BoardTable(): JSX.Element {
    const {
        boards,
        boardPage,
        boardPageLoading,
        loadingMoreBoards,
        hasMoreBoards,
        loadMoreBoardsFailed,
        sort,
        filtersActive,
    } = useValues(boardListSceneLogic)
    const { loadMoreBoards, setSort } = useActions(boardListSceneLogic)
    const [tableViewport, setTableViewport] = useState<HTMLDivElement | null>(null)
    const { ref: tableEndRef, inView: tableEndInView } = useInView({
        root: tableViewport,
        rootMargin: SCROLL_PREFETCH_MARGIN,
        skip: !tableViewport,
    })

    useEffect(() => {
        if (tableEndInView && hasMoreBoards && !boardPageLoading) {
            loadMoreBoards()
        }
    }, [tableEndInView, hasMoreBoards, boardPageLoading, boards.length, loadMoreBoards])

    const columns = useMemo<ColumnDef<BoardListItemApi>[]>(
        () => [
            {
                id: 'title',
                header: 'Name',
                accessorKey: 'title',
                enableMultiSort: false,
                meta: { sortDataAttr: 'dashboards-v2-list-sort-name', expand: true },
                cell: ({ row }) => (
                    <Button
                        variant="link-foreground"
                        size="sm"
                        nativeButton={false}
                        left
                        render={<LinkPrimitive to={urls.dashboardV2(row.original.uid)} />}
                        className="min-w-0 shrink"
                    >
                        <span className="truncate">{row.original.title}</span>
                    </Button>
                ),
            },
            {
                id: 'folder',
                header: 'Folder',
                enableSorting: false,
                cell: ({ row }) =>
                    row.original.folder ? <Text size="xs">{row.original.folder}</Text> : <QuillEmptyCell />,
            },
            {
                id: 'owner',
                meta: { skeleton: 'avatar-text' },
                header: 'Owner',
                enableSorting: false,
                cell: ({ row }) => <AnalyticsOwner owner={row.original.created_by} />,
            },
            {
                id: 'last_modified_at',
                header: 'Last saved',
                accessorKey: 'last_modified_at',
                sortDescFirst: true,
                enableMultiSort: false,
                meta: { sortDataAttr: 'dashboards-v2-list-sort-last-saved' },
                cell: ({ row }) => <QuillTimeCell time={row.original.last_modified_at} />,
            },
            {
                id: 'last_viewed_at',
                header: 'Last viewed by me',
                accessorKey: 'last_viewed_at',
                sortDescFirst: true,
                enableMultiSort: false,
                meta: { sortDataAttr: 'dashboards-v2-list-sort-last-viewed' },
                cell: ({ row }) => <QuillTimeCell time={row.original.last_viewed_at} />,
            },
            {
                id: 'actions',
                meta: { skeleton: 'icon' },
                header: '',
                enableSorting: false,
                enableResizing: false,
                cell: ({ row }) => (
                    <div className="flex justify-end">
                        <BoardRowMenu board={row.original} />
                    </div>
                ),
            },
        ],
        []
    )

    if (boardPage === null) {
        return (
            <Card size="sm" flush className="pt-0">
                <QuillDataTableSkeleton columns={columns} label="Loading dashboards" />
            </Card>
        )
    }

    return (
        <Card
            size="sm"
            flush
            className={
                boardPageLoading && !loadingMoreBoards ? 'min-h-0 pt-0 opacity-60 transition-opacity' : 'min-h-0 pt-0'
            }
            aria-busy={boardPageLoading}
        >
            <DataTable
                columns={columns}
                data={boards}
                fullWidth
                size="sm"
                stickyHeader
                viewportRef={setTableViewport}
                viewportEndRef={tableEndRef}
                sorting={toSorting(sort)}
                onSortingChange={([next]) => {
                    const order = next && fromSorting(next)
                    if (order) {
                        setSort(order)
                    }
                }}
                className="flex min-h-0 flex-col [--quill-table-sticky-bg:var(--card)]"
                empty={
                    <Empty className="min-h-64">
                        <EmptyHeader>
                            <EmptyTitle>{filtersActive ? 'No dashboards match' : 'No dashboards yet'}</EmptyTitle>
                            <EmptyDescription>
                                {filtersActive
                                    ? 'Try a different search or clear the filters.'
                                    : 'Create a dashboard to see it here.'}
                            </EmptyDescription>
                        </EmptyHeader>
                    </Empty>
                }
            />
            {loadMoreBoardsFailed && (
                <div className="flex justify-center p-2">
                    <Button variant="outline" size="sm" onClick={() => loadMoreBoards()}>
                        Could not load more dashboards. Retry
                    </Button>
                </div>
            )}
        </Card>
    )
}

function BoardRowMenu({ board }: { board: BoardListItemApi }): JSX.Element {
    const { deleteBoard } = useActions(boardListSceneLogic)
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        variant="default"
                        size="icon-sm"
                        aria-label={`Actions for ${board.title}`}
                        data-attr="dashboards-v2-list-row-menu"
                    />
                }
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-56">
                <DropdownMenuItem onClick={() => router.actions.push(urls.dashboardV2(board.uid))}>
                    <IconArrowUpRight />
                    View
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                    variant="destructive"
                    disabledReason={deleteDisabledReason(board)}
                    onClick={() => deleteBoard(board)}
                >
                    <IconTrash />
                    Delete
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

function deleteDisabledReason(board: BoardListItemApi): string | undefined {
    if (board.managed_by !== 'native') {
        return 'This dashboard is read-only'
    }
    return (
        getAccessControlDisabledReason(
            AccessControlResourceType.Dashboard,
            AccessControlLevel.Editor,
            accessLevelOf(board.user_access_level),
            false
        ) ?? undefined
    )
}

function BoardListFilters(): JSX.Element {
    const { search, sort, createdBy, filtersActive } = useValues(boardListSceneLogic)
    // The submenu's summary names the picked people, so they load as soon as the menu opens.
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const { setSearch, setSort, setCreatedBy, clearFilters } = useActions(boardListSceneLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            <AnalyticsSearchInput
                value={search}
                onChange={setSearch}
                label="Search dashboards"
                placeholder="Search"
                dataAttr="dashboards-v2-list-search"
            />
            <DropdownMenu
                onOpenChange={(open) => {
                    if (open && createdBy.length > 0) {
                        ensureAllMembersLoaded()
                    }
                }}
            >
                <FilterMenuTrigger active={filtersActive} dataAttr="dashboards-v2-list-filter" />
                <DropdownMenuContent align="start" className="min-w-64">
                    <FilterRadioSubMenu
                        label="Sort by"
                        options={sortOptions(sort)}
                        value={sort}
                        onChange={setSort}
                        optionDataAttr="dashboards-v2-list-sort"
                    />
                    <DropdownMenuSeparator />
                    <QuillCreatedBySubMenu
                        idKey="uuid"
                        selected={createdBy}
                        onChange={setCreatedBy}
                        dataAttr="dashboards-v2-list-created-by"
                        optionDataAttr="dashboards-v2-list-created-by-option"
                    />
                    <FilterClearItem
                        active={filtersActive}
                        onClear={clearFilters}
                        dataAttr="dashboards-v2-list-clear"
                    />
                </DropdownMenuContent>
            </DropdownMenu>
        </div>
    )
}
