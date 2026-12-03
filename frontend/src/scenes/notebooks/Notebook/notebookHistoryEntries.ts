import { JSONContent } from '@tiptap/core'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { activityLogLogic } from 'lib/components/ActivityLog/activityLogLogic'
import { ActivityLogItem, userNameForLogItem } from 'lib/components/ActivityLog/humanizeActivity'
import { PaginationManual } from 'lib/lemon-ui/PaginationControl'

import { ActivityScope } from '~/types'

import { notebookLogic } from './notebookLogic'

export const NOTEBOOK_HISTORY_TITLE = 'Notebook History'

export const getFieldChange = (logItem: ActivityLogItem, field: string): any => {
    return logItem.detail.changes?.find((x) => x.field === field)?.after
}

export type NotebookHistoryEntry = {
    logItem: ActivityLogItem
    name: string
    actionLabel: string
    /** "(Current)", "(Last saved)" and the like, or null for an older entry. */
    statusLabel: string | null
    changedContent: any
    isCurrent: boolean
    /** Whether the entry can be picked: only an entry that changed the content has a version to preview. */
    isButton: boolean
    isActive: boolean
}

function getStatusLabel(isCurrent: boolean, isLastSaved: boolean): string | null {
    if (isCurrent && isLastSaved) {
        return '(Current, saved)'
    }
    if (isCurrent) {
        return '(Current)'
    }
    return isLastSaved ? '(Last saved)' : null
}

function getActionLabel(isRejected: boolean, changedContent: unknown): string {
    if (isRejected) {
        return 'unsaved changes'
    }
    return changedContent ? 'made changes' : 'created this'
}

export function getNotebookHistoryEntry(
    logItem: ActivityLogItem,
    index: number,
    currentPage: number | undefined,
    notebookVersion: number | undefined,
    previewContent: unknown
): NotebookHistoryEntry {
    const isRejected = logItem.activity.startsWith('save_rejected_')
    const isLastSaved = !isRejected && getFieldChange(logItem, 'version') === notebookVersion
    // Top of page 1 = most recent attempt (what the editor is showing)
    const isCurrent = index === 0 && currentPage === 1
    const changedContent = getFieldChange(logItem, 'content')

    return {
        logItem,
        name: userNameForLogItem(logItem),
        actionLabel: getActionLabel(isRejected, changedContent),
        statusLabel: getStatusLabel(isCurrent, isLastSaved),
        changedContent,
        isCurrent,
        isButton: !!changedContent,
        isActive: isCurrent ? !previewContent : previewContent === changedContent,
    }
}

/** The activity entries that changed the notebook's content, plus what a history list needs to page through them. */
export function useNotebookHistoryEntries(): {
    entries: NotebookHistoryEntry[]
    /** Every activity on the page, the ones that did not change content included, as the pagination counts them. */
    activityResults: ActivityLogItem[]
    activityLoading: boolean
    pagination: PaginationManual
    selectEntry: (entry: NotebookHistoryEntry) => void
} {
    const { shortId, notebook, previewContent } = useValues(notebookLogic)
    const { clearPreviewContent, setPreviewContent } = useActions(notebookLogic)
    const { activity, pagination, activityLoading } = useValues(
        activityLogLogic({ scope: ActivityScope.NOTEBOOK, id: shortId })
    )

    const entries = useMemo(
        () =>
            (activity?.results ?? [])
                .filter((logItem) => !!getFieldChange(logItem, 'content') || logItem.activity === 'created')
                .map((logItem, index) =>
                    getNotebookHistoryEntry(logItem, index, pagination.currentPage, notebook?.version, previewContent)
                ),
        [activity, pagination.currentPage, notebook?.version, previewContent]
    )

    const selectEntry = (entry: NotebookHistoryEntry): void => {
        if (entry.isCurrent) {
            clearPreviewContent()
            return
        }
        if (!entry.changedContent) {
            lemonToast.error('Could not revert to this version')
            return
        }
        setPreviewContent(entry.changedContent as JSONContent)
    }

    return { entries, activityResults: activity?.results ?? [], activityLoading, pagination, selectEntry }
}

/** Shared by both history warnings: what the "Hello time traveller" banner's buttons do. */
export function useNotebookHistoryWarningActions(): {
    previewContent: JSONContent | null
    cancel: () => void
    revert: () => void
    copy: () => void
} {
    const { previewContent, content } = useValues(notebookLogic)
    const { setLocalContent, clearPreviewContent, duplicateNotebook, setShowHistory } = useActions(notebookLogic)

    return {
        previewContent,
        cancel: () => clearPreviewContent(),
        revert: () => {
            // The historical doc becomes the local content and is saved through the normal
            // markdown flow, same as any other edit.
            clearPreviewContent()
            setLocalContent(content)
            setShowHistory(false)
        },
        copy: () => duplicateNotebook(),
    }
}
