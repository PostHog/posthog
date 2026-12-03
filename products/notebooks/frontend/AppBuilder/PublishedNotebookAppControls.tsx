import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { Suspense, useState } from 'react'

import { LemonButton, LemonCheckbox } from '@posthog/lemon-ui'

import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { urls } from 'scenes/urls'

import type { NotebookAppReleaseApi } from '../generated/api.schemas'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { notebookAppViewPath } from './notebookAppViewLink'
import { QuillPublishedNotebookAppControls } from './QuillPublishedNotebookAppControls'

const NotebookAppSavedViews = lazyWithRetry(() => import('./NotebookAppSavedViews'))

function SavedViewsDialog({
    open,
    setOpen,
    viewer,
    viewPath,
    dirty,
}: {
    open: boolean
    setOpen: (open: boolean) => void
    viewer: ViewerProps
    viewPath: () => string
    dirty: boolean
}): JSX.Element | null {
    return open ? (
        <Suspense fallback={null}>
            <NotebookAppSavedViews
                project={viewer.project}
                shortId={viewer.shortId}
                href={viewPath()}
                dirty={dirty}
                onClose={() => setOpen(false)}
            />
        </Suspense>
    ) : null
}

function SavedViewsButton({
    viewer,
    viewPath,
    dirty,
}: {
    viewer: ViewerProps
    viewPath: () => string
    dirty: boolean
}): JSX.Element {
    const [open, setOpen] = useState(false)
    return (
        <>
            <LemonButton size="small" onClick={() => setOpen(true)}>
                Saved views
            </LemonButton>
            <SavedViewsDialog open={open} setOpen={setOpen} viewer={viewer} viewPath={viewPath} dirty={dirty} />
        </>
    )
}

function ResultTimestamp({
    updatedAt,
    publishedAsOf,
}: {
    updatedAt?: string
    publishedAsOf: string | null
}): JSX.Element | null {
    if (updatedAt) {
        return <span role="status">Results updated {new Date(updatedAt).toLocaleTimeString()}</span>
    }
    return publishedAsOf ? (
        <span className="text-secondary">Oldest published result ran {new Date(publishedAsOf).toLocaleString()}</span>
    ) : null
}

export function PublishedNotebookAppControls({
    viewer,
    release,
    cells,
    activeTab,
}: {
    viewer: ViewerProps
    release: NotebookAppReleaseApi
    cells: NotebookBlockNode[]
    activeTab: string
}): JSX.Element {
    const { shortId } = viewer
    const { layout } = release
    const { canEditNotebook, isTemplate } = useValues(notebookLogic({ shortId }))
    const logic = notebookAppViewerLogic(viewer)
    const { variables, results, resultsLoading: busy, auto, dirty } = useValues(logic)
    const { setAuto, refresh } = useActions(logic)
    const quillSurface = useQuillSurface()
    const [savedViewsOpen, setSavedViewsOpen] = useState(false)
    const viewPath = (): string => notebookAppViewPath(viewer.project, shortId, activeTab, variables)
    const hasRefreshableOutput = cells.some(
        (cell) =>
            cell.type === 'component' &&
            (cell.tagName === 'Widget' ||
                (cell.tagName === 'SQLV2' && !cell.props.connectionId && !cell.props.sendRawQuery)) &&
            layout.blocks.some((block) => block.node_id === cell.id && block.display !== 'source')
    )
    const copyViewLink = async (): Promise<void> => {
        if (await copyToClipboard(urls.absolute(viewPath()), 'view link')) {
            posthog.capture('notebook app view link copied', {
                short_id: shortId,
                revision: release.revision,
            })
        }
    }

    if (quillSurface) {
        return (
            <>
                <QuillPublishedNotebookAppControls
                    shortId={shortId}
                    release={release}
                    isDraft={!!viewer.draft}
                    canOpenBuilder={canEditNotebook && !isTemplate}
                    updatedAt={results?.updatedAt}
                    hasVariables={variables.length > 0}
                    canRefresh={hasRefreshableOutput || variables.length > 0}
                    auto={auto}
                    busy={busy}
                    dirty={dirty}
                    setAuto={setAuto}
                    onRefresh={() => refresh(!dirty)}
                    onCopyViewLink={() => void copyViewLink()}
                    onOpenSavedViews={() => setSavedViewsOpen(true)}
                />
                <SavedViewsDialog
                    open={savedViewsOpen}
                    setOpen={setSavedViewsOpen}
                    viewer={viewer}
                    viewPath={viewPath}
                    dirty={dirty}
                />
            </>
        )
    }

    return (
        <div className="flex flex-wrap items-center gap-3 mb-4">
            {viewer.draft ? (
                <span className="text-secondary">Preview filters apply only to this session.</span>
            ) : (
                <>
                    <span className="text-secondary">
                        {release.published_at
                            ? 'Published ' + new Date(release.published_at).toLocaleString()
                            : 'Published app'}
                    </span>
                    <LemonButton size="small" to={urls.notebook(shortId)}>
                        Open notebook
                    </LemonButton>
                    {canEditNotebook && !isTemplate && (
                        <LemonButton size="small" to={urls.notebook(shortId) + '?view=builder'}>
                            App builder
                        </LemonButton>
                    )}
                    <LemonButton
                        size="small"
                        disabledReason={dirty ? 'Apply your filters before copying this view.' : undefined}
                        onClick={copyViewLink}
                    >
                        Copy view link
                    </LemonButton>
                    <SavedViewsButton viewer={viewer} viewPath={viewPath} dirty={dirty} />
                </>
            )}
            <ResultTimestamp updatedAt={results?.updatedAt} publishedAsOf={release.results_as_of} />
            {variables.length > 0 && <LemonCheckbox label="Auto-update results" checked={auto} onChange={setAuto} />}
            {(hasRefreshableOutput || variables.length > 0) && (
                <LemonButton type="secondary" size="small" loading={busy} onClick={() => refresh(!dirty)}>
                    {dirty ? 'Apply filters' : 'Refresh results'}
                </LemonButton>
            )}
            {dirty && <span role="status">Filters pending</span>}
        </div>
    )
}
