import { notebooksWidgetGenerate, notebooksWidgetStatus } from '../generated/api'
import type { NotebookAppBlockApi } from '../generated/api.schemas'
import { notebookNodeGeneratedWidgetLogic } from '../NotebookNodeGeneratedWidget/notebookNodeGeneratedWidgetLogic'
import { DEFAULT_WIDGET_MODEL } from '../NotebookNodeGeneratedWidget/widgetModels'
import { canvasExportSources } from './notebookAppLayout'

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
    const widget = notebookNodeGeneratedWidgetLogic.findMounted({ projectId, notebookShortId: shortId, nodeId })
    const status = widget?.values.status ?? (await notebooksWidgetStatus(project, shortId, nodeId))
    if (status.active_job) {
        throw new Error('Wait for the current widget edit to finish.')
    }
    if (!status.current_version_id) {
        throw new Error('Generate the first version in the notebook before asking for changes.')
    }
    const updated = await notebooksWidgetGenerate(project, shortId, nodeId, {
        prompt,
        model: DEFAULT_WIDGET_MODEL,
        generation_operation: 'improve',
        expected_current_version_id: status.current_version_id,
        generation_id: generationId,
        dataframes: [...new Set(dataframes)],
    })
    notebookNodeGeneratedWidgetLogic
        .findMounted({ projectId, notebookShortId: shortId, nodeId })
        ?.actions.statusReceived(updated)
}
