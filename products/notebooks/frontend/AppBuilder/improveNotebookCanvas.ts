import posthog from 'posthog-js'

import { notebooksWidgetGenerate, notebooksWidgetStatus } from '../generated/api'
import type { NotebookAppBlockApi } from '../generated/api.schemas'
import { notebookNodeGeneratedWidgetLogic } from '../NotebookNodeGeneratedWidget/notebookNodeGeneratedWidgetLogic'
import { NOTEBOOK_APP_MODEL } from '../NotebookNodeGeneratedWidget/widgetModels'
import { canvasExportSources } from './notebookAppLayout'
import { notebookAppWidgetLogic } from './notebookAppWidgetLogic'

export async function improveNotebookCanvas(
    projectId: number,
    shortId: string,
    canvas: NotebookAppBlockApi,
    markdown: string,
    prompt: string,
    generationId: string
): Promise<void> {
    const nodeId = canvas.node_id
    if (!nodeId || !canvas.canvas_exports) {
        throw new Error('Choose a widget for the app first.')
    }
    const names = new Map(canvasExportSources(markdown).map((node) => [node.nodeId, node.name]))
    const dataframes = canvas.canvas_exports.map(({ source_node_id }) => {
        const name = names.get(source_node_id)
        if (!name) {
            throw new Error('An exported query is missing. Update the exports and save the draft.')
        }
        return name
    })
    const project = String(projectId)
    const status = await notebooksWidgetStatus(project, shortId, nodeId)
    if (status.active_job) {
        throw new Error('Wait for the current widget edit to finish.')
    }
    const updated = await notebooksWidgetGenerate(project, shortId, nodeId, {
        prompt,
        model: NOTEBOOK_APP_MODEL,
        generation_operation: status.current_version_id ? 'improve' : 'initial',
        expected_current_version_id: status.current_version_id ?? undefined,
        generation_id: generationId,
        dataframes: [...new Set(dataframes)],
    })
    posthog.capture('notebook app generation requested', {
        operation: status.current_version_id ? 'improve' : 'initial',
    })
    notebookAppWidgetLogic.findMounted({ project, shortId, nodeId })?.actions.loadStatusSuccess(updated)
    notebookNodeGeneratedWidgetLogic
        .findMounted({ projectId, notebookShortId: shortId, nodeId })
        ?.actions.statusReceived(updated)
}
