import { useValues } from 'kea'
import { useMemo } from 'react'

import { IconExternal, IconGraph } from '@posthog/icons'
import { Button, Skeleton, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { insightLogic } from 'scenes/insights/insightLogic'

import { Query } from '~/queries/Query/Query'
import { Node, NodeKind, SavedInsightNode } from '~/queries/schema/schema-general'
import type { InsightLogicProps, InsightShortId } from '~/types'

import type { SpaceGoalInsightApi } from 'products/signals/frontend/generated/api.schemas'

import { asEmbeddedChart } from '../../inbox/utils/reportChartQuery'
import type { SpaceId } from '../spaceTypes'
import { captureSpaceOverviewItemOpened } from './overviewAnalytics'
import { goalChartContainerClassName } from './overviewHelpers'

export interface GoalInsightChartProps {
    spaceId: SpaceId
    goalId: string
    insight: SpaceGoalInsightApi
}

export function GoalInsightChart({ spaceId, goalId, insight }: GoalInsightChartProps): JSX.Element {
    const shortId = insight.short_id as InsightShortId
    const insightProps: InsightLogicProps = useMemo(() => ({ dashboardItemId: shortId }), [shortId])
    const { insight: loadedInsight, insightLoading, insightMissing } = useValues(insightLogic(insightProps))

    const embeddedQuery = useMemo(
        () =>
            asEmbeddedChart({
                kind: NodeKind.SavedInsightNode,
                shortId,
            }) as SavedInsightNode,
        [shortId]
    )

    const displayName = loadedInsight?.name || loadedInsight?.derived_name || insight.name || 'Untitled insight'
    const hasLoadedQuery = Boolean(loadedInsight?.query) && !insightMissing
    const containerClass = useMemo(
        () => (loadedInsight?.query ? goalChartContainerClassName(loadedInsight.query as Node) : 'flex flex-col h-64'),
        [loadedInsight?.query]
    )

    return (
        <div className="flex flex-col gap-2" data-attr="inbox-space-goal-insight">
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-1 items-center gap-1.5">
                    <IconGraph className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
                    <Text size="xs" variant="muted" weight="medium" render={<span className="min-w-0 truncate" />}>
                        {displayName}
                    </Text>
                </div>
                <Button
                    variant="link-muted"
                    size="sm"
                    nativeButton={false}
                    render={
                        <LinkPrimitive
                            to={insight.url}
                            onClick={() => captureSpaceOverviewItemOpened(spaceId, 'goal_insight')}
                        />
                    }
                    className="shrink-0"
                    data-attr="inbox-space-goal-open-insight"
                >
                    Open insight
                    <IconExternal />
                </Button>
            </div>

            {insightLoading && !loadedInsight?.query ? (
                <Skeleton className="h-48 w-full rounded-md" aria-label="Loading insight" />
            ) : !hasLoadedQuery ? (
                <Text
                    size="xs"
                    variant="muted"
                    render={<p className="m-0 py-6 text-center" />}
                    data-attr="inbox-space-goal-insight-error"
                >
                    Can’t load the insight behind this goal. Refresh the page, or check that it still exists.
                </Text>
            ) : (
                <QuillSurfaceContext.Provider value={true}>
                    <div className={containerClass}>
                        {/* The SQLEditor prefix opts SQL charts into container-governed height. */}
                        <Query
                            query={embeddedQuery}
                            uniqueKey={`SQLEditor-space-goal-${goalId}-${shortId}`}
                            readOnly
                            embedded
                        />
                    </div>
                </QuillSurfaceContext.Provider>
            )}
        </div>
    )
}
