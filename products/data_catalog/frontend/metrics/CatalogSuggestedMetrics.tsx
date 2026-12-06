import { useActions, useValues } from 'kea'

import { IconRefresh } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { ModelsOverviewErrorCallout } from 'products/data_modeling/frontend/ModelsOverviewErrorCallout'

import { metricSuggestionsLogic } from '../metricSuggestionsLogic'
import { CatalogMetricsLayer } from './CatalogMetricsLayer'
import { catalogSuggestedMetricsLogic } from './catalogSuggestedMetricsLogic'
import { CatalogSuggestedMetricsTable } from './CatalogSuggestedMetricsTable'

// pinned: autocapture reads the data-attr value to tell this list from the lists of catalog metrics
const DATA_ATTR = 'data-catalog-metrics-layer-suggested'

function RefreshButton(): JSX.Element {
    const { refreshStarted, refreshStartedLoading } = useValues(metricSuggestionsLogic)
    const { refreshSuggestions } = useActions(metricSuggestionsLogic)
    return (
        <Button
            variant="outline"
            size="sm"
            loading={refreshStartedLoading}
            disabledReason={refreshStarted ? 'A refresh started. Reload the page later to see the new list.' : null}
            tooltip="Look for suggestions in this project's recent queries now, before the next weekly run."
            onClick={() => refreshSuggestions()}
            data-attr="data-catalog-suggested-metrics-refresh"
        >
            <IconRefresh />
            Refresh
        </Button>
    )
}

export function CatalogSuggestedMetrics(): JSX.Element | null {
    const { listState, visibleEntries } = useValues(catalogSuggestedMetricsLogic)
    const { loadSuggestions } = useActions(metricSuggestionsLogic)

    if (listState === 'failed') {
        return (
            <ModelsOverviewErrorCallout
                message="Suggested metrics could not be loaded."
                onRetry={() => loadSuggestions()}
                dataAttr="data-catalog-suggested-metrics-load-error"
            />
        )
    }
    if (listState !== 'shown' && listState !== 'empty' && listState !== 'no_query_access') {
        return null
    }

    return (
        <CatalogMetricsLayer
            title="Suggested"
            count={visibleEntries.length}
            description={
                listState === 'shown' && (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        These measures are computed often in queries and charts, but no metric defines them yet. Open
                        one to create a metric, so later queries and charts reuse its definition.
                    </Text>
                )
            }
            actions={listState === 'no_query_access' ? null : <RefreshButton />}
            dataAttr={DATA_ATTR}
        >
            {listState === 'no_query_access' ? (
                <Text size="sm" variant="muted" render={<p className="m-0" />}>
                    Suggested metrics come from this project's queries, so you need query access to see them. Ask a
                    project admin for access.
                </Text>
            ) : listState === 'empty' ? (
                <Text size="sm" variant="muted" render={<p className="m-0" />}>
                    No suggested metrics yet. A weekly run looks for measures that people in this project compute often.
                </Text>
            ) : (
                <CatalogSuggestedMetricsTable />
            )}
        </CatalogMetricsLayer>
    )
}
