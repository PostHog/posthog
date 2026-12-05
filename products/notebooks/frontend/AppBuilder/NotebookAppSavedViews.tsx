import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useEffect, useState } from 'react'

import { LemonButton, LemonInput, LemonModal } from '@posthog/lemon-ui'

import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

import { fileSystemShortcutCreate, fileSystemShortcutDestroy } from '~/generated/core/api'
import { projectTreeDataLogic } from '~/layout/panel-layout/ProjectTree/projectTreeDataLogic'
import { escapePath, unescapePath } from '~/layout/panel-layout/ProjectTree/utils'

import { QuillNotebookAppSavedViews } from './QuillNotebookAppSavedViews'

function saveDisabledReason(loadFailed: boolean, dirty: boolean, path: string, duplicate: boolean): string | undefined {
    if (loadFailed) {
        return 'Load your saved views first.'
    }
    if (dirty) {
        return 'Apply your filters before saving this view.'
    }
    if (!path) {
        return 'Enter a name for this view.'
    }
    if (duplicate) {
        return 'Choose a different name for this view.'
    }
}

export default function NotebookAppSavedViews({
    project,
    shortId,
    href,
    dirty,
    onClose,
}: {
    project: string
    shortId: string
    href: string
    dirty: boolean
    onClose: () => void
}): JSX.Element {
    const { shortcutData, shortcutDataHasLoaded, shortcutDataLoading, shortcutLoadFailed } =
        useValues(projectTreeDataLogic)
    const { loadShortcuts, shortcutCreated, shortcutRemoved } = useActions(projectTreeDataLogic)
    const [name, setName] = useState('')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const quillSurface = useQuillSurface()
    useEffect(() => {
        loadShortcuts()
    }, [loadShortcuts])
    const prefix = urls.project(project, urls.notebook(shortId)) + '?view=app#appView='
    const views = shortcutData.filter((item) => item.href?.startsWith(prefix))
    const path = escapePath(name.trim())
    const disabledReason = saveDisabledReason(
        shortcutLoadFailed,
        dirty,
        path,
        views.some((view) => view.path === path)
    )

    async function save(): Promise<void> {
        if (disabledReason || busy || shortcutDataLoading) {
            return
        }
        setBusy(true)
        setError('')
        try {
            const item = { path, type: 'notebook', ref: shortId, href }
            const saved = await fileSystemShortcutCreate(project, item)
            shortcutCreated({ ...item, id: saved.id, created_at: saved.created_at })
            setName('')
            posthog.capture('notebook app view saved', { short_id: shortId })
        } catch {
            setError('Could not save the view. Try again.')
        } finally {
            setBusy(false)
        }
    }

    async function remove(id: string): Promise<void> {
        setBusy(true)
        setError('')
        try {
            await fileSystemShortcutDestroy(project, id)
            shortcutRemoved(id)
            posthog.capture('notebook app view removed', { short_id: shortId })
        } catch {
            setError('Could not remove the view. Try again.')
        } finally {
            setBusy(false)
        }
    }

    const trackOpen = (): void => {
        posthog.capture('notebook app saved view opened', { short_id: shortId })
    }

    if (quillSurface) {
        return (
            <QuillNotebookAppSavedViews
                views={views.map((view) => ({ id: view.id, path: view.path, href: view.href }))}
                name={name}
                setName={setName}
                error={error}
                busy={busy}
                loading={shortcutDataLoading}
                loaded={shortcutDataHasLoaded}
                loadFailed={shortcutLoadFailed}
                saveDisabledReason={disabledReason}
                onSave={() => void save()}
                onRemove={(id) => void remove(id)}
                onOpen={trackOpen}
                onRetry={() => loadShortcuts()}
                onClose={onClose}
            />
        )
    }

    return (
        <LemonModal isOpen onClose={onClose} title="Saved views">
            <p>Save this tab and its applied filters to your starred items.</p>
            <form
                onSubmit={(event) => {
                    event.preventDefault()
                    void save()
                }}
            >
                <LemonLabel htmlFor="notebook-app-view-name">View name</LemonLabel>
                <div className="flex items-center gap-2 mt-1">
                    <LemonInput id="notebook-app-view-name" value={name} onChange={setName} fullWidth maxLength={120} />
                    <LemonButton
                        htmlType="submit"
                        type="primary"
                        disabledReason={disabledReason}
                        loading={busy || shortcutDataLoading}
                    >
                        Save view
                    </LemonButton>
                </div>
            </form>
            {error && (
                <div role="alert" className="text-danger mt-2">
                    {error}
                </div>
            )}
            <div className="mt-4">
                {shortcutLoadFailed && (
                    <div role="alert" className="flex items-center gap-2">
                        Could not load saved views.
                        <LemonButton type="secondary" size="small" onClick={() => loadShortcuts()}>
                            Try again
                        </LemonButton>
                    </div>
                )}
                {views.length > 0 ? (
                    <ul className="list-none p-0 m-0 divide-y">
                        {views.map((view) => (
                            <li key={view.id} className="flex items-center justify-between gap-4 py-1">
                                <LemonButton to={view.href} targetBlank onClick={trackOpen}>
                                    {unescapePath(view.path)}
                                </LemonButton>
                                <LemonButton
                                    size="small"
                                    status="danger"
                                    aria-label={`Remove ${unescapePath(view.path)}`}
                                    disabled={busy || shortcutDataLoading}
                                    onClick={() => void remove(view.id)}
                                >
                                    Remove
                                </LemonButton>
                            </li>
                        ))}
                    </ul>
                ) : !shortcutLoadFailed ? (
                    <p className="text-secondary" role="status">
                        {shortcutDataHasLoaded && !shortcutDataLoading
                            ? 'No saved views for this app yet.'
                            : 'Loading saved views…'}
                    </p>
                ) : null}
            </div>
        </LemonModal>
    )
}
