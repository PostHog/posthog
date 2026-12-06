import { useActions, useValues } from 'kea'

import {
    LemonBanner,
    LemonButton,
    LemonSkeleton,
    LemonWidget,
    PaginationControl,
    ProfilePicture,
    usePagination,
} from '@posthog/lemon-ui'

import { ActivityLogUserName, actorEmailForLogItem } from 'lib/components/ActivityLog/humanizeActivity'
import { TZLabel } from 'lib/components/TZLabel'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { NOTEBOOK_HISTORY_TITLE, NotebookHistoryEntry, useNotebookHistoryEntries } from './notebookHistoryEntries'
import { notebookLogic } from './notebookLogic'
import { QuillNotebookHistory } from './QuillNotebookHistory'
import { QuillNotebookHistoryWarning } from './QuillNotebookHistoryWarning'

function NotebookHistoryEntryContent({ entry }: { entry: NotebookHistoryEntry }): JSX.Element {
    const { logItem } = entry
    return (
        <span className="flex flex-1 gap-2 items-center p-2">
            <ProfilePicture
                user={{
                    first_name: entry.name,
                    email: actorEmailForLogItem(logItem) ?? undefined,
                }}
                type={logItem.is_system ? 'system' : 'person'}
                size="md"
            />
            <span className="flex-1">
                <ActivityLogUserName logItem={logItem} /> {entry.actionLabel}
            </span>
            <span className="text-secondary">
                <TZLabel time={logItem.created_at} />
            </span>
            {entry.statusLabel ? <span className="text-secondary">{entry.statusLabel}</span> : null}
        </span>
    )
}

function NotebookHistoryList(): JSX.Element {
    const { entries, activityResults, activityLoading, pagination, selectEntry } = useNotebookHistoryEntries()
    const paginationState = usePagination(activityResults, pagination)

    return (
        <div className="flex flex-col flex-1 overflow-hidden">
            <ul className="flex-1 overflow-y-auto p-2 deprecated-space-y-px">
                {activityLoading ? (
                    <div className="deprecated-space-y-px">
                        <LemonSkeleton className="w-full h-10" repeat={10} />
                    </div>
                ) : (
                    entries.map((entry) => (
                        <li key={entry.logItem.created_at}>
                            {entry.isButton ? (
                                <LemonButton
                                    fullWidth
                                    size="small"
                                    active={entry.isActive}
                                    onClick={() => selectEntry(entry)}
                                    noPadding
                                >
                                    <NotebookHistoryEntryContent entry={entry} />
                                </LemonButton>
                            ) : (
                                <NotebookHistoryEntryContent entry={entry} />
                            )}
                        </li>
                    ))
                )}
            </ul>
            <div className="p-2">
                <PaginationControl {...paginationState} nouns={['activity', 'activities']} />
            </div>
        </div>
    )
}

export function NotebookHistory(): JSX.Element {
    const { setShowHistory } = useActions(notebookLogic)
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return <QuillNotebookHistory />
    }

    return (
        <LemonWidget title={NOTEBOOK_HISTORY_TITLE} onClose={() => setShowHistory(false)}>
            <div className="NotebookHistory">
                <p className="m-3">
                    Below is the history of all persisted changes. You can select any version to view how it was at that
                    point in time and then choose to <b>revert to that version</b>, or <b>create a copy</b> of it.
                </p>

                <NotebookHistoryList />
            </div>
        </LemonWidget>
    )
}

export function NotebookHistoryWarning(): JSX.Element | null {
    const { previewContent } = useValues(notebookLogic)
    const { clearPreviewContent, revertToPreviewContent, duplicateNotebook } = useActions(notebookLogic)
    const quillSurface = useQuillSurface()

    if (!previewContent) {
        return null
    }

    if (quillSurface) {
        return <QuillNotebookHistoryWarning />
    }

    return (
        <LemonBanner type="info" className="mb-6">
            <span className="flex items-center gap-2 flex-wrap overflow-auto">
                <span className="flex-1 min-w-120">
                    <b>Hello time traveller!</b>
                    <br /> You are viewing an older revision of this Notebook. You can choose to revert to this version,
                    or create a copy of it.
                </span>

                <span className="flex items-center gap-2">
                    <LemonButton type="secondary" onClick={() => clearPreviewContent()}>
                        Cancel
                    </LemonButton>

                    <LemonButton type="primary" onClick={() => revertToPreviewContent()}>
                        Revert to this version
                    </LemonButton>
                    <LemonButton type="primary" onClick={() => duplicateNotebook()}>
                        Create a copy
                    </LemonButton>
                </span>
            </span>
        </LemonBanner>
    )
}
