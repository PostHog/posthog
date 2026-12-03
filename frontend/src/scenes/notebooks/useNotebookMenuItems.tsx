import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconApps, IconClock, IconCopy, IconDownload, IconShare, IconTrash } from '@posthog/icons'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { notebooksModel } from '~/models/notebooksModel'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { notebookExportLogic } from 'products/notebooks/frontend/notebookExportLogic'

import { notebookLogic } from './Notebook/notebookLogic'

export interface NotebookMenuItem {
    key: string
    label: string
    icon: JSX.Element
    onClick: () => void
    dataAttr?: string
    disabledReason?: string
    danger?: boolean
}

/** The notebook's "more" menu in display order, mapped by both its Lemon and quill views. */
export function useNotebookMenuItems(shortId: string, inPanel?: boolean): NotebookMenuItem[] {
    const { preparePrint, prepareImage } = useActions(notebookExportLogic({ shortId }))
    const { notebook, showHistory, isLocalOnly, canEditNotebook } = useValues(notebookLogic({ shortId }))
    const { featureFlags } = useValues(featureFlagLogic)
    const { openShareModal, duplicateNotebook, downloadMarkdown, copyMarkdown, setShowHistory, saveNotebookNow } =
        useActions(notebookLogic({ shortId }))

    const isOwnNotebook = !isLocalOnly && !notebook?.is_template
    const showAppBuilder = !!featureFlags[FEATURE_FLAGS.NOTEBOOK_APP_BUILDER] && canEditNotebook && isOwnNotebook
    const sharingDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.SharingConfiguration,
        AccessControlLevel.Viewer
    )

    const items: (NotebookMenuItem | false)[] = [
        showAppBuilder && {
            key: 'app-builder',
            label: 'App builder',
            icon: <IconApps />,
            dataAttr: 'notebook-open-app-builder',
            onClick: () => {
                saveNotebookNow()
                router.actions.push(urls.notebook(shortId), { view: 'builder' })
            },
        },
        { key: 'duplicate', label: 'Duplicate', icon: <IconCopy />, onClick: () => duplicateNotebook() },
        { key: 'download-markdown', label: 'Download .md', icon: <IconDownload />, onClick: () => downloadMarkdown() },
        { key: 'copy-markdown', label: 'Copy markdown', icon: <IconCopy />, onClick: () => copyMarkdown() },
        {
            key: 'download-png',
            label: 'Download PNG',
            icon: <IconDownload />,
            dataAttr: 'notebook-export-png',
            onClick: () => prepareImage(),
        },
        {
            key: 'print',
            label: 'Print / save PDF',
            icon: <IconDownload />,
            dataAttr: 'notebook-print-pdf',
            onClick: () => preparePrint(),
        },
        { key: 'history', label: 'History', icon: <IconClock />, onClick: () => setShowHistory(!showHistory) },
        {
            key: 'share',
            label: 'Share',
            icon: <IconShare />,
            disabledReason: sharingDisabledReason ?? undefined,
            onClick: () => openShareModal(),
        },
        isOwnNotebook && {
            key: 'delete',
            label: 'Delete',
            icon: <IconTrash />,
            danger: true,
            onClick: () => {
                notebooksModel.actions.deleteNotebook(shortId, notebook?.title)
                // In the side panel the deleted notebook is swapped for the
                // scratchpad in place, so we stay on the current scene.
                if (!inPanel) {
                    router.actions.push(urls.notebooks())
                }
            },
        },
    ]
    return items.filter((item): item is NotebookMenuItem => !!item)
}
