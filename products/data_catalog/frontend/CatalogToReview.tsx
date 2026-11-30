import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { QuillSuggestionsBanner } from 'products/warehouse_suggestions/frontend/components/QuillSuggestionsBanner'
import { warehouseSuggestionsLogic } from 'products/warehouse_suggestions/frontend/warehouseSuggestionsLogic'

import { CatalogToReviewList } from './CatalogToReviewList'
import { suggestedMetricsLogic } from './suggestedMetricsLogic'

interface SuggestedMetricsProps {
    suggestedMetricCount: number
}

// The Overview shows only the count, so one row is enough.
const OVERVIEW_SUGGESTIONS = { listKey: 'overview', pageSize: 1 }

function CatalogToReviewWithSuggestions({ suggestedMetricCount }: SuggestedMetricsProps): JSX.Element | null {
    const { stripState } = useValues(warehouseSuggestionsLogic)

    return (
        <CatalogToReviewList
            suggestedMetricCount={suggestedMetricCount}
            suggestionsBanner={
                stripState === 'active' ? (
                    <QuillSuggestionsBanner reviewTo={urls.dataCatalog('suggestions')} />
                ) : undefined
            }
        />
    )
}

function CatalogToReviewRows({ suggestedMetricCount }: SuggestedMetricsProps): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)

    if (!featureFlags[FEATURE_FLAGS.WAREHOUSE_SUGGESTIONS]) {
        return <CatalogToReviewList suggestedMetricCount={suggestedMetricCount} />
    }

    return <CatalogToReviewWithSuggestions suggestedMetricCount={suggestedMetricCount} />
}

function CatalogToReviewWithSuggestedMetrics(): JSX.Element | null {
    const { count } = useValues(suggestedMetricsLogic(OVERVIEW_SUGGESTIONS))

    return <CatalogToReviewRows suggestedMetricCount={count} />
}

export function CatalogToReview(): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)

    // The suggestions logic loads the list when it mounts, so it mounts only when the usage flag is on.
    if (!featureFlags[FEATURE_FLAGS.DATA_CATALOG_USAGE]) {
        return <CatalogToReviewRows suggestedMetricCount={0} />
    }

    return <CatalogToReviewWithSuggestedMetrics />
}
