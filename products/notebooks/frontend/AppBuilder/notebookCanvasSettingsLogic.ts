import { MakeLogicType, afterMount, kea, key, path, props, reducers } from 'kea'
import { loaders } from 'kea-loaders'

import { notebooksWidgetStatus } from '../generated/api'
import type { WidgetStatusApi } from '../generated/api.schemas'

export interface NotebookCanvasSettingsLogicProps {
    projectId: number | null
    shortId: string
    nodeId?: string
}

export interface notebookCanvasSettingsLogicValues {
    status: WidgetStatusApi | null
    statusLoading: boolean
    statusFailed: boolean
}

export interface notebookCanvasSettingsLogicActions {
    loadStatus: () => void
    loadStatusSuccess: (status: WidgetStatusApi | null) => { status: WidgetStatusApi | null }
    loadStatusFailure: (error: string) => { error: string }
}

export type notebookCanvasSettingsLogicType = MakeLogicType<
    notebookCanvasSettingsLogicValues,
    notebookCanvasSettingsLogicActions,
    NotebookCanvasSettingsLogicProps
>

export const notebookCanvasSettingsLogic = kea<notebookCanvasSettingsLogicType>([
    props({} as NotebookCanvasSettingsLogicProps),
    key(({ projectId, shortId, nodeId }) => `${projectId}-${shortId}-${nodeId}`),
    path((key) => ['products', 'notebooks', 'notebookCanvasSettingsLogic', key]),
    loaders(({ props }) => ({
        status: [
            null as WidgetStatusApi | null,
            {
                loadStatus: async (_, breakpoint) => {
                    if (!props.projectId || !props.nodeId) {
                        return null
                    }
                    const status = await notebooksWidgetStatus(String(props.projectId), props.shortId, props.nodeId)
                    breakpoint()
                    return status
                },
            },
        ],
    })),
    reducers({
        statusFailed: [false, { loadStatus: () => false, loadStatusFailure: () => true }],
    }),
    afterMount(({ actions }) => actions.loadStatus()),
])
