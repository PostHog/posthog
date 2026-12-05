import { useActions } from 'kea'

import { IconChevronLeft, IconChevronRight, IconX } from '@posthog/icons'
import {
    Button,
    Card,
    CardAction,
    CardContent,
    CardHeader,
    CardTitle,
    ItemContent,
    ItemDescription,
    ItemRadio,
    ItemTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import { actorEmailForLogItem } from 'lib/components/ActivityLog/humanizeActivity'
import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { TZLabel } from 'lib/components/TZLabel'

import { NOTEBOOK_HISTORY_TITLE, NotebookHistoryEntry, useNotebookHistoryEntries } from './notebookHistoryEntries'
import { notebookLogic } from './notebookLogic'

function QuillNotebookHistoryEntry({
    entry,
    onSelect,
}: {
    entry: NotebookHistoryEntry
    onSelect: (entry: NotebookHistoryEntry) => void
}): JSX.Element {
    const { logItem } = entry
    return (
        <ItemRadio size="sm" aria-checked={entry.isActive} disabled={!entry.isButton} onClick={() => onSelect(entry)}>
            <QuillPersonAvatar
                name={entry.name}
                email={actorEmailForLogItem(logItem) ?? undefined}
                system={logItem.is_system}
                size="xs"
            />
            <ItemContent variant="menuItem" className="min-w-0">
                <ItemTitle className="truncate">
                    <span className="ph-no-capture">{entry.name}</span> <span>{entry.actionLabel}</span>
                </ItemTitle>
                <ItemDescription className="flex flex-wrap gap-1">
                    <TZLabel time={logItem.created_at} />
                    {entry.statusLabel ? <span>{entry.statusLabel}</span> : null}
                </ItemDescription>
            </ItemContent>
        </ItemRadio>
    )
}

function QuillNotebookHistoryList(): JSX.Element {
    const { entries, activityLoading, pagination, selectEntry } = useNotebookHistoryEntries()
    const currentPage = pagination.currentPage ?? 1
    const hasPrevious = currentPage > 1 && !!pagination.onBackward
    const pageCount =
        pagination.entryCount && pagination.pageSize ? Math.ceil(pagination.entryCount / pagination.pageSize) : 1
    const hasNext = currentPage < pageCount && !!pagination.onForward

    if (activityLoading) {
        return (
            <div className="flex flex-col gap-1" aria-busy="true">
                {Array.from({ length: 10 }, (_, index) => (
                    <Skeleton key={index} className="h-10 w-full" />
                ))}
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-2">
            {entries.length ? (
                <div role="radiogroup" aria-label="Notebook versions" className="flex flex-col gap-px">
                    {entries.map((entry) => (
                        <QuillNotebookHistoryEntry
                            key={entry.logItem.created_at}
                            entry={entry}
                            onSelect={selectEntry}
                        />
                    ))}
                </div>
            ) : (
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    No saved versions yet.
                </Text>
            )}
            {hasPrevious || hasNext ? (
                <div className="flex items-center justify-end gap-1">
                    <Button
                        size="icon"
                        aria-label="Previous page"
                        tooltip="Previous page"
                        disabledReason={hasPrevious ? undefined : 'No previous page'}
                        onClick={() => pagination.onBackward?.()}
                    >
                        <IconChevronLeft />
                    </Button>
                    <Button
                        size="icon"
                        aria-label="Next page"
                        tooltip="Next page"
                        disabledReason={hasNext ? undefined : 'No next page'}
                        onClick={() => pagination.onForward?.()}
                    >
                        <IconChevronRight />
                    </Button>
                </div>
            ) : null}
        </div>
    )
}

export function QuillNotebookHistory(): JSX.Element {
    const { setShowHistory } = useActions(notebookLogic)

    return (
        <Card size="sm" data-quill>
            <CardHeader>
                <CardTitle>{NOTEBOOK_HISTORY_TITLE}</CardTitle>
                <CardAction>
                    <Button
                        size="icon"
                        aria-label="Close history"
                        tooltip="Close history"
                        onClick={() => setShowHistory(false)}
                    >
                        <IconX />
                    </Button>
                </CardAction>
            </CardHeader>
            <CardContent className="flex max-h-(--notebook-sidebar-height) flex-col gap-3 overflow-y-auto">
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    Below is the history of all persisted changes. You can select any version to view how it was at that
                    point in time and then choose to revert to that version, or create a copy of it.
                </Text>
                <QuillNotebookHistoryList />
            </CardContent>
        </Card>
    )
}
