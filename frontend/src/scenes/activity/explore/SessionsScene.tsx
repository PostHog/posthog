import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { ActivitySceneHeader } from 'scenes/activity/ActivitySceneHeader'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { Query } from '~/queries/Query/Query'
import { DataTableNode, ProductKey } from '~/queries/schema/schema-general'
import { ActivityTab } from '~/types'

import { useAttachedContext } from 'products/posthog_ai/frontend/api/logics'

import { buildExploreAgentContext } from '../activityAgentContext'
import { createSessionsRowTransformer, getSessionsColumns } from './sessionsColumns'
import { sessionsSceneLogic } from './sessionsSceneLogic'

export function SessionsScene(): JSX.Element {
    const { query } = useValues(sessionsSceneLogic())
    const { setQuery } = useActions(sessionsSceneLogic())
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    // Create the row transformer based on the current query
    const dataTableRowsTransformer = useMemo(() => createSessionsRowTransformer(query as DataTableNode), [query])

    useAttachedContext(buildExploreAgentContext(ActivityTab.ExploreSessions, query))

    return (
        <SceneContent>
            <ActivitySceneHeader
                activeKey={ActivityTab.ExploreSessions}
                name={sceneConfigurations[Scene.ExploreSessions].name}
                description={sceneConfigurations[Scene.ExploreSessions].description}
                iconType={sceneConfigurations[Scene.ExploreSessions].iconType}
            />
            <QuillSurfaceContext.Provider value={todayRailNav}>
                <Query
                    attachTo={sessionsSceneLogic()}
                    uniqueKey="sessions-scene"
                    query={query}
                    setQuery={setQuery}
                    context={{
                        columns: getSessionsColumns(),
                        showOpenEditorButton: true,
                        extraDataTableQueryFeatures: [QueryFeature.highlightExceptionEventRows],
                        dataTableMaxPaginationLimit: 200,
                        dataTableRowsTransformer,
                        // A live-data explorer over captured events, so it keeps the hidden ones selectable.
                        includeHiddenEvents: true,
                    }}
                />
            </QuillSurfaceContext.Provider>
        </SceneContent>
    )
}

export const scene: SceneExport = {
    component: SessionsScene,
    logic: sessionsSceneLogic,
    productKey: ProductKey.PRODUCT_ANALYTICS,
}
