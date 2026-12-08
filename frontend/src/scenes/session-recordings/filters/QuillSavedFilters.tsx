import { useActions, useValues } from 'kea'
import { combineUrl } from 'kea-router'

import { IconArrowRight, IconShare, IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    Card,
    CardContent,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Input,
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { MemberSelect } from 'lib/components/MemberSelect'
import { TZLabel } from 'lib/components/TZLabel'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import {
    AccessControlLevel,
    AccessControlResourceType,
    RecordingUniversalFilters,
    ReplayTabs,
    SessionRecordingPlaylistType,
} from '~/types'

import { playlistFiltersLogic } from '../playlist/playlistFiltersLogic'
import { stripSessionIds } from '../playlist/playlistUtils'
import { asUniversalFilters } from '../playlist/sessionRecordingsPlaylistLogic'
import { isPlaylistRecordingsCounts } from './SavedFilters'
import { sessionRecordingSavedFiltersLogic } from './sessionRecordingSavedFiltersLogic'

const savedFilterName = (filter: SessionRecordingPlaylistType): string =>
    filter.name || filter.derived_name || 'Unnamed'

function SavedFilterCount({ filter }: { filter: SessionRecordingPlaylistType }): JSX.Element | null {
    const counts = filter.recordings_counts
    if (!isPlaylistRecordingsCounts(counts)) {
        return null
    }
    const savedFilters = counts.saved_filters
    const hasResults = savedFilters?.count !== null && savedFilters?.count !== undefined
    const total = savedFilters?.count || 0
    const unwatched = total - (savedFilters?.watched_count || 0)

    return (
        <Tooltip>
            <TooltipTrigger render={<span className="inline-flex" />}>
                <Badge variant={hasResults && unwatched > 0 ? 'info' : 'default'}>
                    {hasResults ? `${total}${savedFilters?.has_more ? '+' : ''}` : '?'}
                </Badge>
            </TooltipTrigger>
            <TooltipContent>
                <span className="flex flex-col gap-1">
                    <span>
                        {!hasResults
                            ? 'Not counted yet'
                            : total === 0
                              ? 'No matching recordings'
                              : unwatched > 0
                                ? `${unwatched} unwatched of ${total}${savedFilters?.has_more ? '+' : ''}`
                                : `All ${total} watched`}
                    </span>
                    {savedFilters?.last_refreshed_at ? (
                        <span>
                            Counted <TZLabel time={savedFilters.last_refreshed_at} showPopover={false} />
                        </span>
                    ) : null}
                </span>
            </TooltipContent>
        </Tooltip>
    )
}

export function QuillSavedFilters({
    applyFilters,
}: {
    applyFilters: (filters: Partial<RecordingUniversalFilters>) => void
}): JSX.Element {
    const { filters, savedFilters, paginationSavedFilters, savedFiltersLoading, loadSavedFiltersFailed } = useValues(
        sessionRecordingSavedFiltersLogic
    )
    const { deletePlaylist, setSavedPlaylistsFilters, setAppliedSavedFilter } = useActions(
        sessionRecordingSavedFiltersLogic
    )
    const { setActiveFilterTab } = useActions(playlistFiltersLogic)

    const hasSearch = !!filters.search || (!!filters.createdBy && filters.createdBy !== 'All users')
    const results = savedFilters.results ?? []
    const deleteDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.SessionRecording,
        AccessControlLevel.Editor
    )

    const apply = (filter: SessionRecordingPlaylistType): void => {
        const universalFilters = asUniversalFilters(filter.filters)
        if (!universalFilters) {
            return
        }
        applyFilters(stripSessionIds(universalFilters))
        setActiveFilterTab('filters')
        setAppliedSavedFilter(filter)
    }

    if (loadSavedFiltersFailed) {
        return (
            <Callout tone="destructive">
                <CalloutContent>
                    <CalloutDescription>Couldn't load saved filters. Try again in a moment.</CalloutDescription>
                </CalloutContent>
            </Callout>
        )
    }

    if (!hasSearch && savedFiltersLoading && results.length === 0) {
        return (
            <div className="flex flex-col gap-2">
                <Skeleton className="h-8 w-full" />
                <Skeleton className="h-8 w-full" />
                <Skeleton className="h-8 w-4/5" />
            </div>
        )
    }

    if (!hasSearch && results.length === 0) {
        return (
            <Empty>
                <EmptyHeader>
                    <EmptyTitle>No saved filters yet</EmptyTitle>
                    <EmptyDescription>Apply at least one filter, then save it to find it here.</EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }

    const { currentPage = 1, pageSize = results.length, entryCount, onBackward, onForward } = paginationSavedFilters
    const firstEntry = (currentPage - 1) * pageSize + 1
    const lastEntry = firstEntry + results.length - 1

    return (
        <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
                <Input
                    type="search"
                    className="flex-1"
                    placeholder="Search saved filters"
                    aria-label="Search saved filters"
                    value={filters.search || ''}
                    onChange={(event) => setSavedPlaylistsFilters({ search: event.target.value || undefined })}
                    data-attr="filters-saved-search"
                />
                {/* MemberSelect is LemonUI, so it opts out of quill's token scope. */}
                <div data-not-quill>
                    <MemberSelect
                        defaultLabel="Any user"
                        value={filters.createdBy && filters.createdBy !== 'All users' ? filters.createdBy : null}
                        onChange={(user) => setSavedPlaylistsFilters({ createdBy: user?.id ?? 'All users' })}
                    />
                </div>
            </div>

            {/* A card with no header keeps its top padding, so `pt-0` lets the table reach the top edge too. */}
            <Card size="sm" flush className="pt-0">
                <CardContent>
                    <Table size="sm" fullWidth>
                        <TableHeader>
                            <TableRow>
                                <TableHead>Name</TableHead>
                                <TableHead className="w-0">Recordings</TableHead>
                                <TableHead className="w-0">
                                    <span className="sr-only">Actions</span>
                                </TableHead>
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {results.length === 0 ? (
                                <TableRow>
                                    <TableCell colSpan={3}>
                                        <Text variant="muted" render={<span />}>
                                            No saved filters match
                                        </Text>
                                    </TableCell>
                                </TableRow>
                            ) : (
                                results.map((filter) => (
                                    <TableRow key={filter.short_id} className="group/row">
                                        <TableCell className="max-w-0">
                                            <Button
                                                variant="link-foreground"
                                                size="sm"
                                                className="max-w-full"
                                                onClick={() => apply(filter)}
                                                data-attr="filters-saved-filter-apply"
                                            >
                                                <span className="truncate">{savedFilterName(filter)}</span>
                                            </Button>
                                        </TableCell>
                                        <TableCell>
                                            <SavedFilterCount filter={filter} />
                                        </TableCell>
                                        <TableCell>
                                            <div className="flex items-center justify-end gap-1">
                                                <Button
                                                    size="icon-sm"
                                                    aria-label="Copy link to saved filter"
                                                    tooltip="Copy link to saved filter"
                                                    onClick={() => {
                                                        const url = urls.absolute(
                                                            combineUrl(urls.replay(ReplayTabs.Home), {
                                                                savedFilterId: filter.short_id,
                                                            }).url
                                                        )
                                                        void copyToClipboard(url, `link to ${savedFilterName(filter)}`)
                                                    }}
                                                    data-attr="filters-saved-filter-copy-link"
                                                >
                                                    <IconShare />
                                                </Button>
                                                <Button
                                                    size="icon-sm"
                                                    aria-label="Delete saved filter"
                                                    tooltip="Delete saved filter"
                                                    disabledReason={deleteDisabledReason ?? undefined}
                                                    onClick={() => {
                                                        deletePlaylist(filter)
                                                        if (results.length === 1) {
                                                            setActiveFilterTab('filters')
                                                        }
                                                    }}
                                                    data-attr="filters-saved-filter-delete"
                                                >
                                                    <IconTrash />
                                                </Button>
                                            </div>
                                        </TableCell>
                                    </TableRow>
                                ))
                            )}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>

            {(onBackward || onForward) && (
                <div className="flex items-center justify-end gap-2">
                    {entryCount !== undefined && results.length > 0 && (
                        <Text size="xs" variant="muted" render={<span />}>
                            {firstEntry}-{lastEntry} of {entryCount}
                        </Text>
                    )}
                    <Button
                        size="icon-sm"
                        variant="outline"
                        aria-label="Previous page"
                        disabledReason={onBackward ? undefined : 'This is the first page'}
                        onClick={onBackward}
                    >
                        <IconArrowRight className="rotate-180" />
                    </Button>
                    <Button
                        size="icon-sm"
                        variant="outline"
                        aria-label="Next page"
                        disabledReason={onForward ? undefined : 'This is the last page'}
                        onClick={onForward}
                    >
                        <IconArrowRight />
                    </Button>
                </div>
            )}
        </div>
    )
}
