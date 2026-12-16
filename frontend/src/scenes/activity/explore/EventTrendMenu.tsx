import { useValues } from 'kea'

import { IconTrends } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { formatEventName } from 'lib/insights/entityFilterNames'
import { peekFeatureFlag } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { dataTableLogic } from '~/queries/nodes/DataTable/dataTableLogic'
import { isEventsQuery } from '~/queries/utils'

import { eventTrendsForTable } from './eventTrends'

export function EventTrendMenu(): JSX.Element | null {
    const {
        currentTeam,
        dataTableRows,
        columnsInResponse,
        featureFlags,
        responseLoading,
        responseError,
        queryWithDefaults,
    } = useValues(dataTableLogic)
    const { source } = queryWithDefaults
    if (
        !currentTeam?.ingested_event ||
        currentTeam.is_demo !== false ||
        responseLoading ||
        responseError ||
        !isEventsQuery(source) ||
        typeof peekFeatureFlag(featureFlags, FEATURE_FLAGS.EVENTS_VIEW_TREND) !== 'string'
    ) {
        return null
    }

    const trends = eventTrendsForTable(source, dataTableRows, columnsInResponse, currentTeam)
    if (!trends.length || featureFlags[FEATURE_FLAGS.EVENTS_VIEW_TREND] !== 'test') {
        return null
    }

    return (
        <LemonMenu
            items={[
                {
                    title: 'Events seen more than once',
                    items: trends.map(({ name, query }) => ({
                        label: (
                            <span className="max-w-64 whitespace-normal [overflow-wrap:anywhere]">
                                {formatEventName(name)}
                            </span>
                        ),
                        to: urls.insightNew({ query }),
                        'data-attr': 'events-view-trend-option',
                    })),
                },
            ]}
        >
            <LemonButton icon={<IconTrends />} type="secondary" size="small" data-attr="events-view-trend">
                View trend
            </LemonButton>
        </LemonMenu>
    )
}
