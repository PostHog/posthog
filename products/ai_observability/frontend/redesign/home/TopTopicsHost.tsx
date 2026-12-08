import { useActions, useValues } from 'kea'

import { urls } from 'scenes/urls'

import { TopTopicsSection } from './components/TopTopicsSection'
import { homeTopicsLogic } from './homeTopicsLogic'

export function TopTopicsHost(): JSX.Element {
    const { latest, latestLoading, failure } = useValues(homeTopicsLogic)
    const { loadLatestClusterRun } = useActions(homeTopicsLogic)
    const runId = latest?.run?.id

    return (
        <TopTopicsSection
            latest={latest}
            loading={latestLoading}
            failure={failure}
            onRetry={loadLatestClusterRun}
            clusterHref={(clusterId) =>
                runId ? urls.aiObservabilityCluster(runId, clusterId) : urls.aiObservabilityClusters()
            }
            viewAllHref={urls.aiObservabilityClusters(runId)}
            setupHref={urls.aiObservabilityClusters()}
            docsUrl="https://posthog.com/docs/ai-observability/clusters"
        />
    )
}
