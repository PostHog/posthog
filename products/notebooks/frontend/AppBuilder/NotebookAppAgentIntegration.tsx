import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useState } from 'react'

import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useAttachedContext, useComposerOverride, useMcpToolApplyBack } from 'products/posthog_ai/frontend/api/logics'

import { notebookNodeGeneratedWidgetLogic } from '../NotebookNodeGeneratedWidget/notebookNodeGeneratedWidgetLogic'
import { appSourceCells } from './notebookAppLayout'
import { notebookAppLogic } from './notebookAppLogic'

const APP_COMPOSER = {
    placeholder: 'Ask AI to build or change this app…',
    hideRepositorySelector: true,
}

export function NotebookAppAgentIntegration({ shortId }: { shortId: string }): null {
    const source = notebookLogic({ shortId })
    const { notebook, localContent, notebookLoading, canEditNotebook, isTemplate } = useValues(source)
    const { currentTeamId } = useValues(teamLogic)
    const dismissGroup = `notebook-app:${shortId}`
    const [pendingSourceRefresh, setPendingSourceRefresh] = useState<string | null>(null)
    useAttachedContext([
        { type: 'notebook', key: shortId, label: notebook?.title || 'Notebook', dismissGroup },
        {
            type: 'instructions',
            key: 'notebook-app-builder',
            label: 'App builder',
            value: 'For requests to build or edit an analytical app or React canvas, read the building-notebook-apps skill. Use this notebook for analysis and variables. Build a single canvas output with explicit canvas_exports for a new React app. For a targeted change, keep the current layout, unrelated cells, controls, and exports. When canvas_widget_node_id is set, use notebooks-widget-status on that cell, then notebooks-widget-generate with generation_operation="improve" and its expected_current_version_id. Regenerate from scratch only when the user asks to start over. Use notebooks-get and notebooks-app-get before saving with notebooks-app-update. If attached editor state reports unsaved changes, ask the user to save those before editing that resource. Publish only when asked.',
            dismissGroup,
        },
        {
            type: 'notebook-editor-state',
            key: shortId,
            value: JSON.stringify({
                has_unsaved_notebook_changes: localContent !== null,
                notebook_saving: notebookLoading,
                read_only: !canEditNotebook || isTemplate,
            }),
            hidden: true,
            dismissGroup,
        },
    ])
    useMcpToolApplyBack({
        tools: ['notebooks-app-update'],
        targetKey: dismissGroup,
        onApply: (event, { innerInput }) => {
            if (innerInput?.short_id !== shortId || event.invocation.error) {
                return
            }
            const app = notebookAppLogic({ shortId })
            if (app.isMounted()) {
                app.actions.refreshFromAgent()
            }
            if (source.values.localContent === null && !source.values.notebookLoading) {
                source.actions.loadNotebook()
            }
            if (!app.isMounted() && source.values.canEditNotebook && !source.values.isTemplate) {
                router.actions.push(urls.notebook(shortId), { view: 'builder' })
            }
        },
    })
    useMcpToolApplyBack({
        tools: [
            'notebooks-add-cell',
            'notebooks-update-cell',
            'notebooks-delete-cell',
            'notebooks-set-variables',
            'notebooks-run-cell',
            'notebooks-run-cell-result',
            'notebooks-run',
            'notebooks-run-status',
            'notebooks-widget-generate',
            'notebooks-widget-status',
            'notebooks-widget-attach',
        ],
        targetKey: dismissGroup,
        applyOn: 'turn_end',
        matches: (event, { innerInput }) =>
            (innerInput?.notebook_id ?? innerInput?.short_id) === shortId && !event.invocation.error,
        onApply: () => {
            if (source.values.localContent === null) {
                setPendingSourceRefresh(shortId)
            }
        },
    })
    useEffect(() => {
        if (pendingSourceRefresh === null) {
            return
        }
        if (pendingSourceRefresh !== shortId || localContent !== null) {
            setPendingSourceRefresh(null)
            return
        }
        if (notebookLoading) {
            return
        }
        setPendingSourceRefresh(null)
        async function refreshWidgets(): Promise<void> {
            try {
                await source.asyncActions.loadNotebook()
            } catch {
                return
            }
            if (!source.isMounted() || source.values.localContent !== null) {
                return
            }
            for (const cell of appSourceCells(source.values.markdownEditorValue)) {
                if (cell.type === 'component' && cell.tagName === 'Widget') {
                    notebookNodeGeneratedWidgetLogic
                        .findMounted({
                            projectId: currentTeamId,
                            notebookShortId: shortId,
                            nodeId: cell.id,
                        })
                        ?.actions.refreshData()
                }
            }
        }
        void refreshWidgets()
    }, [currentTeamId, localContent, notebookLoading, pendingSourceRefresh, shortId, source])
    return null
}

export function NotebookAppEditorAgentContext({
    shortId,
    canvasNodeId,
}: {
    shortId: string
    canvasNodeId?: string | null
}): null {
    useComposerOverride(APP_COMPOSER)
    const { dirty, savedNotebookLoading, selectedBlockId, activeTabId } = useValues(notebookAppLogic({ shortId }))
    useAttachedContext([
        {
            type: 'notebook-app-editor-state',
            key: shortId,
            value: JSON.stringify({
                has_unsaved_app_changes: dirty,
                app_saving: savedNotebookLoading,
                selected_block_id: selectedBlockId,
                active_tab_id: activeTabId,
                canvas_widget_node_id: canvasNodeId,
            }),
            hidden: true,
            dismissGroup: `notebook-app:${shortId}`,
        },
    ])
    return null
}
