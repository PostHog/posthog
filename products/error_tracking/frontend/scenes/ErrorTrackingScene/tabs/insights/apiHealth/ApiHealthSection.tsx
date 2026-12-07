import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { useChartTheme } from 'lib/charts/hooks'
import { Text } from 'lib/ui/quill'

import { errorTrackingInsightsLogic } from '../errorTrackingInsightsLogic'
import { InsightsCard } from '../InsightsCard'
import { buildEndpoints } from './apiHealth'
import { EndpointTable } from './EndpointTable'

export function ApiHealthSection(): JSX.Element {
    const { endpointSummaryRows, endpointSeriesRows, apiHealthLoading, bucketKeys, incompleteTail } =
        useValues(errorTrackingInsightsLogic)
    const { filterByBand } = useActions(errorTrackingInsightsLogic)
    const theme = useChartTheme()

    const endpoints = useMemo(
        () => buildEndpoints(endpointSummaryRows, endpointSeriesRows, bucketKeys.length),
        [endpointSummaryRows, endpointSeriesRows, bucketKeys.length]
    )

    if (!apiHealthLoading && endpoints.length === 0) {
        return (
            <InsightsCard title="No endpoint data">
                <Text size="sm" variant="muted">
                    No exceptions in this period carry request data. Backend framework integrations, such as the Django
                    middleware or the Flask and FastAPI integrations, add the request method and path to every exception
                    raised while serving a request.
                </Text>
            </InsightsCard>
        )
    }

    return (
        <InsightsCard
            title="Failing endpoints"
            description="Endpoints that raised exceptions in this period, busiest first. Select one to filter the whole tab down to it."
        >
            <EndpointTable
                endpoints={endpoints}
                loading={apiHealthLoading}
                theme={theme}
                incompleteTail={incompleteTail}
                onSelectEndpoint={filterByBand}
            />
        </InsightsCard>
    )
}
