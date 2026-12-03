import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { notebooksModel } from '~/models/notebooksModel'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { notebookExportLogic } from 'products/notebooks/frontend/notebookExportLogic'

import { notebookLogic } from './Notebook/notebookLogic'

export interface NotebookMenuActions {
    showAppBuilder: boolean
    canDelete: boolean
    sharingDisabledReason: string | null
    openAppBuilder: () => void
    duplicate: () => void
    downloadMarkdown: () => void
    copyMarkdown: () => void
    prepareImage: () => void
    preparePrint: () => void
    toggleHistory: () => void
    share: () => void
    remove: () => void
}

/** What the notebook's "more" menu offers, shared by its Lemon and quill views. */
export function useNotebookMenuActions(shortId: string, inPanel?: boolean): NotebookMenuActions {
    const { preparePrint, prepareImage } = useActions(notebookExportLogic({ shortId }))
    const { notebook, showHistory, isLocalOnly, canEditNotebook } = useValues(notebookLogic({ shortId }))
    const { featureFlags } = useValues(featureFlagLogic)
    const { openShareModal, duplicateNotebook, downloadMarkdown, copyMarkdown, setShowHistory, saveNotebookNow } =
        useActions(notebookLogic({ shortId }))

    return {
        showAppBuilder:
            !!featureFlags[FEATURE_FLAGS.NOTEBOOK_APP_BUILDER] &&
            canEditNotebook &&
            !isLocalOnly &&
            !notebook?.is_template,
        canDelete: !isLocalOnly && !notebook?.is_template,
        sharingDisabledReason: getAccessControlDisabledReason(
            AccessControlResourceType.SharingConfiguration,
            AccessControlLevel.Viewer
        ),
        openAppBuilder: () => {
            saveNotebookNow()
            router.actions.push(urls.notebook(shortId), { view: 'builder' })
        },
        duplicate: () => duplicateNotebook(),
        downloadMarkdown: () => downloadMarkdown(),
        copyMarkdown: () => copyMarkdown(),
        prepareImage,
        preparePrint,
        toggleHistory: () => setShowHistory(!showHistory),
        share: () => openShareModal(),
        remove: () => {
            notebooksModel.actions.deleteNotebook(shortId, notebook?.title)
            // In the side panel the deleted notebook is swapped for the
            // scratchpad in place, so we stay on the current scene.
            if (!inPanel) {
                router.actions.push(urls.notebooks())
            }
        },
    }
}
