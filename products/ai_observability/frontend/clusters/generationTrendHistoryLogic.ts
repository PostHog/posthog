import { MakeLogicType, afterMount, kea, key, path, props, reducers } from 'kea'
import { loaders } from 'kea-loaders'

import { llmAnalyticsClusteringJobsTrendHistoryList } from '../generated/api'
import type { GenerationTrendDayApi } from '../generated/api.schemas'

interface HistoryProps {
    teamId: string
}

export type generationTrendHistoryLogicType = MakeLogicType<
    { history: GenerationTrendDayApi[]; historyLoading: boolean; historyFailed: boolean },
    {
        loadHistory: () => any
        loadHistorySuccess: (
            history: GenerationTrendDayApi[],
            payload?: any
        ) => { history: GenerationTrendDayApi[]; payload?: any }
        loadHistoryFailure: (error: string, errorObject?: any) => { error: string; errorObject?: any }
    },
    HistoryProps
>

export const generationTrendHistoryLogic = kea<generationTrendHistoryLogicType>([
    props({} as HistoryProps),
    key((props) => props.teamId),
    path((key) => ['products', 'ai_observability', 'clusters', 'generationTrendHistoryLogic', key]),
    loaders(({ props }) => ({
        history: [
            [] as GenerationTrendDayApi[],
            { loadHistory: () => llmAnalyticsClusteringJobsTrendHistoryList(props.teamId) },
        ],
    })),
    reducers({
        historyFailed: [false, { loadHistory: () => false, loadHistoryFailure: () => true }],
    }),
    afterMount(({ actions }) => actions.loadHistory()),
])
