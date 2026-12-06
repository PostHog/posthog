import { MakeLogicType, afterMount, kea, key, path, props, reducers } from 'kea'
import { loaders } from 'kea-loaders'

import { aiObservabilityClusterTrendsRetrieve } from '../generated/api'
import type { ClusterTrendDayApi } from '../generated/api.schemas'

interface HistoryProps {
    teamId: string
}

export type clusterTrendHistoryLogicType = MakeLogicType<
    { history: ClusterTrendDayApi[]; historyLoading: boolean; historyFailed: boolean },
    {
        loadHistory: () => any
        loadHistorySuccess: (
            history: ClusterTrendDayApi[],
            payload?: any
        ) => { history: ClusterTrendDayApi[]; payload?: any }
        loadHistoryFailure: (error: string, errorObject?: any) => { error: string; errorObject?: any }
    },
    HistoryProps
>

export const clusterTrendHistoryLogic = kea<clusterTrendHistoryLogicType>([
    props({} as HistoryProps),
    key((props) => props.teamId),
    path((key) => ['products', 'ai_observability', 'clusters', 'clusterTrendHistoryLogic', key]),
    loaders(({ props }) => ({
        history: [
            [] as ClusterTrendDayApi[],
            { loadHistory: async () => (await aiObservabilityClusterTrendsRetrieve(props.teamId)).days },
        ],
    })),
    reducers({
        historyFailed: [false, { loadHistory: () => false, loadHistoryFailure: () => true }],
    }),
    afterMount(({ actions }) => actions.loadHistory()),
])
