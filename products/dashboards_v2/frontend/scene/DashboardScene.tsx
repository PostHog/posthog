import { BindLogic, useActions, useValues } from 'kea'
import { combineUrl, router } from 'kea-router'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { Button, Spinner } from '@posthog/quill'
import { ChartThemeProvider } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { isSystemAnnotation } from 'lib/components/AnnotationsOverlay/AnnotationsOverlay'
import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { dataThemeLogic } from 'lib/logic/dataThemeLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { humanFriendlyDetailedTime } from 'lib/utils/datetime'
import { fullName } from 'lib/utils/strings'
import { sampleDataStateLogic } from 'scenes/insights/EmptyStates/sampleDataStateLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { annotationsModel } from '~/models/annotationsModel'
import { AnnotationScope, type AnnotationType } from '~/types'

import { QuillAnnotationModal } from 'products/annotations/frontend/components/QuillAnnotationModal'
import { annotationModalLogic } from 'products/annotations/frontend/logics/annotationModalLogic'

import type { AnnotationActions } from '../annotations/annotationsContext'
import type { ChartAnnotation } from '../annotations/annotationSettings'
import { DashboardActions } from '../dashboard/actions/DashboardActions'
import { DashboardUnavailable } from '../dashboard/core/DashboardUnavailable'
import { DashboardView } from '../dashboard/core/DashboardView'
import type { Dashboard } from '../dashboard/document/dashboardTypes'
import { SaveConflictDialog } from '../dashboard/saved/SaveConflictDialog'
import { savedDashboardLogic } from '../dashboard/saved/savedDashboardLogic'
import { SaveStatus } from '../dashboard/saved/SaveStatus'
import { analyticsFilterKinds } from '../filters/analytics/analyticsFilterKinds'
import type { FilterPreset } from '../filters/presets/filterPresets'
import type { FiltersController } from '../filters/useFiltersController'
import { runSampleQuery } from '../fixtures/runSampleQuery'
import { ImportDashboardDialog } from '../import/ImportDashboardDialog'
import type { MenuAction } from '../menu/menuAction'
import type { ChartBackgroundColor } from '../panels/chart/ChartPanel'
import { createChartPanel } from '../panels/chart/createChartPanel'
import { ACCENT_COLORS } from '../panels/core/accentColors'
import { AppearanceProvider, type ColorTheme } from '../panels/core/appearance'
import { markdownPanel } from '../panels/markdown/markdownSpec'
import { createQueryBatchRunner } from '../query/queryBatchRunner'
import {
    type DashboardSceneLogicProps,
    KITCHEN_SINK_CUSTOM_PANEL,
    savedDashboardLogicProps,
    dashboardSceneLogic,
} from './dashboardSceneLogic'
import { DashboardSceneMenuBar } from './DashboardSceneMenuBar'

// TODO(2026-11-27): Remove with the kitchen sink fixture. It shows a host coloring a tile from the chart's data.
const kitchenSinkBackgroundColor: ChartBackgroundColor = ({ panel, frames }) => {
    if (panel.title !== 'Percentage') {
        return null
    }
    const latest = frames[0]?.fields.find((field) => field.type === 'number')?.values.at(-1)
    return typeof latest === 'number' && latest > 0.5 ? ACCENT_COLORS.red.css : ACCENT_COLORS.green.css
}

// Insight and dashboard annotations belong to v1 objects a board doesn't show.
const BOARD_SCOPES: Partial<Record<string, ChartAnnotation['scope']>> = {
    [AnnotationScope.Project]: 'project',
    [AnnotationScope.Organization]: 'organization',
}

function useBoardAnnotations(timezone: string): {
    annotations: ChartAnnotation[]
    annotationActions: AnnotationActions
} {
    const { annotations: saved } = useValues(annotationsModel)
    const { deleteAnnotation } = useActions(annotationsModel)
    const { openModalToCreateAnnotation, openModalToEditAnnotation } = useActions(annotationModalLogic)
    const { user: currentUser } = useValues(userLogic)
    const byId = useMemo(() => new Map(saved.map((annotation) => [annotation.id, annotation])), [saved])
    const annotations = useMemo(
        (): ChartAnnotation[] =>
            saved.flatMap((annotation) => {
                const scope = BOARD_SCOPES[annotation.scope]
                if (!annotation.date_marker || !scope) {
                    return []
                }
                const system = isSystemAnnotation(annotation)
                const author =
                    annotation.creation_type === 'GIT'
                        ? { first_name: 'GitHub automation' }
                        : (annotation.created_by ?? undefined)
                const name = fullName(author)
                const email = author && 'email' in author ? author.email : undefined
                return [
                    {
                        id: annotation.id,
                        date: annotation.date_marker.toISOString(),
                        content: annotation.content ?? '',
                        scope,
                        emoji: annotation.emoji,
                        system,
                        author: {
                            name,
                            email,
                            label: email && currentUser?.email === email ? 'you' : name || email || 'an unknown user',
                        },
                        createdAt: humanFriendlyDetailedTime(annotation.created_at, 'MMMM DD, YYYY', 'h:mm A'),
                        editable: !system,
                    },
                ]
            }),
        [saved, currentUser?.email]
    )
    const annotationActions = useMemo((): AnnotationActions => {
        const withSaved =
            (act: (annotation: AnnotationType) => void) =>
            ({ id }: ChartAnnotation): void => {
                const annotation = byId.get(Number(id))
                if (annotation) {
                    act(annotation)
                }
            }
        return {
            onAdd: (date) => openModalToCreateAnnotation(dayjs(date).tz(timezone)),
            onEdit: withSaved((annotation) => openModalToEditAnnotation(annotation)),
            onDelete: withSaved(deleteAnnotation),
        }
    }, [byId, timezone, openModalToCreateAnnotation, openModalToEditAnnotation, deleteAnnotation])
    return { annotations, annotationActions }
}

export const scene: SceneExport = {
    component: DashboardScene,
    logic: dashboardSceneLogic,
    paramsToProps: ({ params: { uid } }): DashboardSceneLogicProps => ({ uid }),
}

function eventPropertyIs(label: string, key: string, value: string): FilterPreset['filters'][number] {
    return {
        filter: { type: 'property', label, config: { key, source: 'event' } },
        value: [{ operator: 'exact', value: [value] }],
    }
}

// TODO(2026-12-03): replace with presets the host product supplies, such as web analytics' saved presets.
// Temporary so the scene shows the Presets menu before any product passes its own.
const DEMO_PRESETS: FilterPreset[] = [
    { key: 'mobile', label: 'Mobile', filters: [eventPropertyIs('Device type', '$device_type', 'Mobile')] },
    { key: 'desktop', label: 'Desktop', filters: [eventPropertyIs('Device type', '$device_type', 'Desktop')] },
    {
        key: 'chrome-desktop',
        label: 'Chrome on desktop',
        filters: [
            eventPropertyIs('Device type', '$device_type', 'Desktop'),
            eventPropertyIs('Browser', '$browser', 'Chrome'),
        ],
    },
]

export function DashboardScene({ uid }: DashboardSceneLogicProps): JSX.Element {
    return (
        // The boards API needs both flags, so the scene does too.
        <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2} fallback={<NotFound object="page" />}>
            <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2_USERS} fallback={<NotFound object="page" />}>
                <BindLogic logic={savedDashboardLogic} props={savedDashboardLogicProps({ uid })}>
                    {/* Keyed, so one board's closed sections and open slideshow do not carry over to the next. */}
                    <DashboardV2 key={uid} />
                </BindLogic>
            </FlaggedFeature>
        </FlaggedFeature>
    )
}

/**
 * Adds "Copy link" to each tile and section, and scrolls to the tile a link names. The link carries the tab, which
 * `dashboardSceneLogic` already opens from the URL.
 */
function useTileLinks(
    shownTabId: string | null,
    loaded: boolean
): (actions: MenuAction[], tile: { id: string }) => MenuAction[] {
    const { searchParams } = useValues(router)
    const linkedTileId = typeof searchParams.tile === 'string' ? searchParams.tile : null
    const shownTabRef = useRef(shownTabId)
    shownTabRef.current = shownTabId

    useEffect(() => {
        if (!linkedTileId || !loaded) {
            return
        }
        // The tab renders after the board loads, so the tile is looked for over the next frames. Opening its tab again
        // looks again.
        let frame = 0
        let tries = 0
        const find = (): void => {
            const element = document.querySelector<HTMLElement>(`[data-dv2-tile="${CSS.escape(linkedTileId)}"]`)
            if (element) {
                element.scrollIntoView({ block: 'center' })
            } else if (++tries < 300) {
                frame = requestAnimationFrame(find)
            }
        }
        frame = requestAnimationFrame(find)
        return () => cancelAnimationFrame(frame)
    }, [linkedTileId, loaded, shownTabId])

    // Stable, so adding the action does not re-render every tile on each edit.
    return useCallback(
        (actions, tile) => [
            ...actions,
            {
                key: 'copy-link',
                label: 'Copy link',
                dataAttr: 'dashboard-v2-tile-copy-link',
                disabledReason: null,
                group: 'view',
                onSelect: () => {
                    const { url } = combineUrl(router.values.location.pathname, {
                        tab: shownTabRef.current ?? undefined,
                        tile: tile.id,
                    })
                    void copyToClipboard(window.location.origin + url, 'link to tile')
                },
            },
        ],
        []
    )
}

const BUILT_IN_COLOR_THEMES: ColorTheme[] = [
    {
        id: 'ocean',
        name: 'Ocean',
        colors: ['#0b5394', '#1c8ad6', '#2bb3c0', '#5fd3a6', '#1a3a5c', '#7fb3e0', '#127a77', '#a8e6cf'],
    },
]

function DashboardV2(): JSX.Element {
    const { dashboard, canUndo, canRedo, unavailable, invalidProblems } = useValues(savedDashboardLogic)
    const { loadBoard } = useActions(savedDashboardLogic)
    const { activeTabId, activeTab, disabledReasonFor, filterValues } = useValues(dashboardSceneLogic)
    const { applyDashboardEdit, setActiveTab, undo, redo, openDashboard, setFilterValue } =
        useActions(dashboardSceneLogic)
    const [importing, setImporting] = useState(false)
    const { featureFlags } = useValues(featureFlagLogic)
    // The app theme adds the tooltip z-index above app overlays and the Storybook snapshot switch.
    const chartTheme = useChartTheme()
    const { themes } = useValues(dataThemeLogic)
    // PostHog's own theme is what charts draw with when nothing is picked, so "Default" already stands for it.
    const colorThemes = useMemo(
        (): ColorTheme[] => [
            ...BUILT_IN_COLOR_THEMES,
            ...(themes ?? []).filter((theme) => !theme.is_global).map(({ id, name, colors }) => ({ id, name, colors })),
        ],
        [themes]
    )
    const { currentTeamId, timezone } = useValues(teamLogic)
    const { annotations, annotationActions } = useBoardAnnotations(timezone)
    // With no tab in the URL the first tab shows, so queries are tagged with the tab on screen.
    const shownTabId = activeTab?.id ?? activeTabId
    const tabRef = useRef(shownTabId)
    tabRef.current = shownTabId
    const { currentOrganization } = useValues(organizationLogic)
    const organizationRef = useRef(currentOrganization)
    organizationRef.current = currentOrganization
    // The same check as v1 insights: a project that has sent no events yet sees sample charts instead of empty ones.
    const { shouldShowSampleData } = useValues(sampleDataStateLogic)
    // TODO(2026-11-25): Remove with the kitchen sink fixture, once the board list can open saved boards.
    // Lets the "Tile states" tab show the sample data state in a project that already has events.
    const { searchParams } = useValues(router)
    const forceSampleData = searchParams.sample_data === true || searchParams.sample_data === 'true'
    // The same pair of flags as the v1 dashboard query layer: the project turns it on, the person sees it.
    const runsRealQueries =
        !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2] &&
        !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2_USERS] &&
        !!currentTeamId
    const sampleData = shouldShowSampleData || forceSampleData
    // The chart cache is keyed by runner, so a runner per visit drops results checked against this person's access
    // when they leave, instead of showing them again after their access changes.
    const panels = useMemo(() => {
        const runQuery =
            runsRealQueries && currentTeamId
                ? createQueryBatchRunner(currentTeamId, {
                      context: () => ({ dashboard_tab_id: tabRef.current }),
                      allowsProject: (project) =>
                          !!organizationRef.current?.teams.some(
                              (team) => team.id === project || team.project_id === project
                          ),
                  })
                : runSampleQuery
        return [
            createChartPanel({ runQuery, sampleData, editor: true, backgroundColor: kitchenSinkBackgroundColor }),
            markdownPanel,
            KITCHEN_SINK_CUSTOM_PANEL,
        ]
    }, [runsRealQueries, currentTeamId, sampleData])
    const filterKinds = useMemo(() => analyticsFilterKinds({ timezone }), [timezone])
    const filters = useMemo<FiltersController>(
        () => ({ kinds: filterKinds, values: filterValues, onValueChange: setFilterValue, presets: DEMO_PRESETS }),
        [filterKinds, filterValues, setFilterValue]
    )
    const dashboardActions = useCallback(
        (actions: MenuAction[]): MenuAction[] => [
            {
                key: 'import',
                label: 'Import a dashboard',
                dataAttr: 'dashboard-v2-import-open-dialog',
                // Without real queries, charts show sample numbers, which would pass as the imported board's own.
                disabledReason: runsRealQueries
                    ? disabledReasonFor('addTab')
                    : 'Importing needs live queries, which are not on for you yet',
                onSelect: () => setImporting(true),
                group: 'import',
            },
            ...actions,
        ],
        [disabledReasonFor, runsRealQueries]
    )
    const tileActions = useTileLinks(shownTabId, !!dashboard)
    if (!dashboard) {
        return unavailable ? (
            <DashboardUnavailable
                problem={unavailable}
                problems={invalidProblems}
                actions={
                    unavailable === 'error' ? (
                        <Button variant="outline" onClick={() => loadBoard()} data-attr="dashboard-v2-load-retry">
                            Try again
                        </Button>
                    ) : (
                        <Button
                            variant="outline"
                            onClick={() => router.actions.push(urls.dashboards())}
                            data-attr="dashboard-v2-unavailable-dashboards-link"
                        >
                            Go to dashboards
                        </Button>
                    )
                }
            />
        ) : (
            <div className="flex justify-center p-8">
                <Spinner />
            </div>
        )
    }
    return (
        <ChartThemeProvider value={chartTheme}>
            <AppearanceProvider themes={colorThemes}>
                <DashboardView
                    surface="dashboard-v2-scene"
                    timezone={timezone}
                    annotations={annotations}
                    annotationActions={annotationActions}
                    dashboard={dashboard}
                    activeTabId={activeTabId}
                    panels={panels}
                    disabledReasonFor={disabledReasonFor}
                    onEdit={applyDashboardEdit}
                    onActiveTabChange={setActiveTab}
                    tileActions={tileActions}
                    history={{ canUndo, canRedo, onUndo: undo, onRedo: redo }}
                    dashboardActions={dashboardActions}
                    refresh={{}}
                    filters={filters}
                    header={<DashboardHeader dashboard={dashboard} />}
                />
                <SaveConflictDialog />
                <QuillAnnotationModal />
                <ImportDashboardDialog
                    open={importing}
                    filterKinds={filterKinds}
                    panels={panels}
                    onClose={() => setImporting(false)}
                    onOpenBoard={(imported) => {
                        openDashboard(imported)
                        // Values picked on the last board would override the ranges and filters the import saved.
                        Object.keys(filterValues).forEach((id) => setFilterValue(id, undefined))
                    }}
                />
            </AppearanceProvider>
        </ChartThemeProvider>
    )
}

function DashboardHeader({ dashboard }: { dashboard: Dashboard }): JSX.Element {
    const { isUnsavedBoard, isCreatingBoard, boardCreationStatus, saveAsBoardDisabledReason } =
        useValues(dashboardSceneLogic)
    const { saveAsBoard } = useActions(dashboardSceneLogic)
    return (
        // DashboardV2 pads itself inside the padded scene, so the header pulls back out to sit where other scenes' headers do.
        <div className="-mx-4 -mt-4">
            <DashboardSceneMenuBar />
            <SceneTitleSection
                name={dashboard.title}
                description={dashboard.description}
                resourceType={{ type: 'dashboard' }}
                actions={
                    <>
                        {isUnsavedBoard && (
                            <Button
                                variant="primary"
                                size="sm"
                                data-attr="dashboard-v2-save-as-board"
                                loading={isCreatingBoard}
                                disabledReason={saveAsBoardDisabledReason}
                                onClick={saveAsBoard}
                            >
                                Save as board
                            </Button>
                        )}
                        <SaveStatus />
                        <DashboardActions />
                    </>
                }
            />
            {boardCreationStatus === 'failed' && (
                <p
                    role="alert"
                    data-attr="dashboard-v2-save-as-board-error"
                    className="w-full text-sm text-destructive-foreground m-0"
                >
                    Could not save this board. Your edits are still here. Try saving again.
                </p>
            )}
        </div>
    )
}
