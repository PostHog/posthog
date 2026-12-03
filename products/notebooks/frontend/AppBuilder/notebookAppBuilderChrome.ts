import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import type { NotebookApi, NotebookAppLayoutApi, NotebookAppReleaseReviewApi } from '../generated/api.schemas'

const MAX_TABS = 20

export interface NotebookAppBuilderChromeInput {
    shortId: string
    savedNotebook: NotebookApi
    savedNotebookLoading: boolean
    sourceSavingReason: string | undefined
    isPhaiSandboxFlagOn: boolean
    dirty: boolean
    preview: boolean
    isRunning: boolean
    releaseReview: NotebookAppReleaseReviewApi | null
    releaseReviewLoading: boolean
    error: string | null
    history: { past: unknown[]; future: unknown[] }
    layout: NotebookAppLayoutApi
}

/** The labels, disabled reasons and links of the app builder's header and menus, shared by its Lemon and quill views. */
export interface NotebookAppBuilderChrome {
    status: string
    askAiDisabledReason: string | undefined
    previewDisabledReason: string | undefined
    previewLabel: string
    saveDisabledReason: string | undefined
    publishDisabledReason: string | undefined
    publishLabel: string
    templateDisabledReason: string | undefined
    notebookUrl: string
    appUrl: string
    copyLinkDisabledReason: string | undefined
    copyAppLink: () => void
    undoDisabledReason: string | undefined
    redoDisabledReason: string | undefined
    unpublishDisabledReason: string | undefined
    addTabDisabledReason: string | undefined
    removeTabDisabledReason: string | undefined
}

export function notebookAppBuilderChrome({
    shortId,
    savedNotebook,
    savedNotebookLoading,
    sourceSavingReason,
    isPhaiSandboxFlagOn,
    dirty,
    preview,
    isRunning,
    releaseReview,
    releaseReviewLoading,
    error,
    history,
    layout,
}: NotebookAppBuilderChromeInput): NotebookAppBuilderChrome {
    const appUrl = `${urls.notebook(shortId)}?view=app`
    return {
        status: dirty ? 'Unsaved changes' : savedNotebook.app_draft ? 'Draft saved' : 'New app',
        askAiDisabledReason:
            (!isPhaiSandboxFlagOn ? 'App building requires access to PostHog AI 2.0.' : undefined) ||
            sourceSavingReason ||
            (savedNotebookLoading ? 'Wait for the app to finish saving.' : undefined) ||
            (dirty ? 'Save your draft before asking AI to edit it.' : undefined),
        previewDisabledReason: preview ? undefined : sourceSavingReason,
        previewLabel: preview ? 'Back to builder' : 'Preview',
        saveDisabledReason: sourceSavingReason || (!dirty ? 'No unsaved changes' : undefined),
        publishDisabledReason:
            sourceSavingReason ||
            (preview && (isRunning || releaseReviewLoading || !releaseReview || error || releaseReview.problems.length)
                ? 'Check the preview before publishing.'
                : undefined),
        publishLabel: preview ? 'Publish release' : 'Review and publish',
        templateDisabledReason: savedNotebookLoading ? 'Wait for the draft to finish saving.' : undefined,
        notebookUrl: urls.notebook(shortId),
        appUrl,
        copyLinkDisabledReason: !savedNotebook.app_published ? 'Publish a layout first' : undefined,
        copyAppLink: () => void copyToClipboard(`${window.location.origin}${appUrl}`, 'App link'),
        undoDisabledReason: !history.past.length || savedNotebookLoading ? 'Nothing to undo' : undefined,
        redoDisabledReason: !history.future.length || savedNotebookLoading ? 'Nothing to redo' : undefined,
        unpublishDisabledReason: !savedNotebook.app_published || savedNotebookLoading ? 'No published app' : undefined,
        addTabDisabledReason: layout.tabs.length >= MAX_TABS ? `Maximum ${MAX_TABS} tabs` : undefined,
        removeTabDisabledReason: layout.tabs.length <= 1 ? 'Keep at least one tab' : undefined,
    }
}
