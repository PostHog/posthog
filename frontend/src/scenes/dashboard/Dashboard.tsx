import './Dashboard.scss'

import { BindLogic, useActions, useMountedLogic, useValues } from 'kea'
import posthog from 'posthog-js'
import { Suspense, useMemo, useState } from 'react'

import { AccessDenied } from 'lib/components/AccessDenied'
import { dashboardTileScreenshotKey } from 'lib/components/Cards/InsightCard/insightCardImageCapture'
import { NotFound } from 'lib/components/NotFound'
import { ScreenShotEditor } from 'lib/components/TakeScreenshot/ScreenShotEditor'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFileSystemLogView } from 'lib/hooks/useFileSystemLogView'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { Link } from 'lib/lemon-ui/Link'
import { cn } from 'lib/utils/css-classes'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { DashboardLogicProps, dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { dataThemeLogic } from 'scenes/dataThemeLogic'
import { InsightErrorState } from 'scenes/insights/EmptyStates'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { isSharedView } from '~/exporter/exporterViewLogic'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneStickyBar, useSceneStickyBarBottom } from '~/layout/scenes/components/SceneStickyBar'
import { ProductKey } from '~/queries/schema/schema-general'
import { DashboardPlacement, DashboardType, DataColorThemeModel } from '~/types'

import { addInsightToDashboardLogic } from 'products/dashboards/frontend/addInsightToDashboardModalLogic'
import { DashboardFilterBar } from 'products/dashboards/frontend/DashboardFilters'
import { DashboardEmbeddedShareButton } from 'products/dashboards/frontend/DashboardHeaderActions'
import { DashboardItems } from 'products/dashboards/frontend/DashboardItems'
import { DashboardModalLoading } from 'products/dashboards/frontend/DashboardModalLoading'
import { dashboardPerformanceLogic } from 'products/dashboards/frontend/dashboardPerformanceLogic'
import { DashboardQueryScanBanner } from 'products/dashboards/frontend/DashboardQueryScanBanner'
import { DashboardQuerySharingDebug } from 'products/dashboards/frontend/DashboardQuerySharingDebug'
import { DashboardRetentionBanner } from 'products/dashboards/frontend/DashboardRetentionBanner'
import { dashboardSubscribeNudgeLogic } from 'products/dashboards/frontend/dashboardSubscribeNudgeLogic'
import { DashboardWarehouseSyncBanner } from 'products/dashboards/frontend/DashboardWarehouseSyncBanner'
import { EmptyDashboardComponent } from 'products/dashboards/frontend/EmptyDashboardComponent'
import { useAttachedContext } from 'products/posthog_ai/frontend/api/logics'
import { SubscriptionSummaries } from 'products/subscriptions/frontend/components/SubscriptionSummaries/SubscriptionSummaries'

import { teamLogic } from '../teamLogic'
import { DashboardHeader } from './DashboardHeader'

// The modal renders the saved insights list, which no dashboard needs until someone adds an insight.
const AddInsightToDashboardModal = lazyWithRetry(() =>
    import('products/dashboards/frontend/components/AddInsightToDashboardModal/AddInsightToDashboardModal').then(
        (m) => ({
            default: m.AddInsightToDashboardModal,
        })
    )
)

// Mount-only: runs the subscribe-nudge eligibility machinery for this dashboard; renders nothing.
function DashboardSubscribeNudgeTrigger({ dashboardId }: { dashboardId: number }): null {
    useMountedLogic(dashboardSubscribeNudgeLogic({ dashboardId }))
    return null
}

interface DashboardProps {
    id?: string
    dashboard?: DashboardType
    placement?: DashboardPlacement
    themes?: DataColorThemeModel[]
    /** When set, the "Edit dashboard" menu item links to the dashboard editor with a back button pointing here. */
    backTo?: { url: string; name: string }
    showCreateAnomalyAlertButton?: boolean
    /** Shows the dashboard without tile menus or drag-to-edit controls. */
    readOnly?: boolean
    /** Extra controls for the dashboard header, when a page shows the dashboard as its main content. */
    headerActions?: JSX.Element
    /** Uses less vertical space above the tiles, for a page where the dashboard is a product's home. */
    compact?: boolean
    /** The parent page reloads the dashboard when PostHog AI adds charts to it, so the header does not. */
    parentReloadsOnAIChanges?: boolean
}

export const parseDashboardId = (id: string | undefined): number => {
    if (!id || !/^\d+$/.test(id)) {
        return NaN
    }
    // Reject "0" and all-zero variants: id 0 is the reserved internal sentinel, never a real dashboard.
    const dashboardId = Number(id)
    return dashboardId > 0 ? dashboardId : NaN
}

// Wrapper needed because SceneComponent<DashboardLogicProps> requires the component to accept
// DashboardLogicProps, but DashboardScene takes { backTo? } (logic props are bound separately).
function DashboardSceneWrapper(): JSX.Element {
    return <DashboardScene />
}

export const scene: SceneExport<DashboardLogicProps> = {
    component: DashboardSceneWrapper,
    logic: dashboardLogic,
    paramsToProps: ({ params: { id, placement } }) => ({ id: parseDashboardId(id), placement }),
    productKey: ProductKey.PRODUCT_ANALYTICS,
}

export function Dashboard({
    id,
    dashboard,
    placement,
    themes,
    backTo,
    showCreateAnomalyAlertButton,
    readOnly,
    headerActions,
    compact,
    parentReloadsOnAIChanges,
}: DashboardProps): JSX.Element {
    useMountedLogic(dataThemeLogic({ themes }))

    return (
        <BindLogic logic={dashboardLogic} props={{ id: parseDashboardId(id), placement, dashboard, readOnly }}>
            <DashboardScene
                backTo={backTo}
                showCreateAnomalyAlertButton={showCreateAnomalyAlertButton}
                headerActions={headerActions}
                compact={compact}
                parentReloadsOnAIChanges={parentReloadsOnAIChanges}
            />
        </BindLogic>
    )
}

function DashboardScene({
    backTo,
    showCreateAnomalyAlertButton,
    headerActions,
    compact,
    parentReloadsOnAIChanges,
}: {
    backTo?: { url: string; name: string }
    showCreateAnomalyAlertButton?: boolean
    headerActions?: JSX.Element
    compact?: boolean
    parentReloadsOnAIChanges?: boolean
}): JSX.Element {
    const {
        placement,
        isPreview,
        dashboard,
        canEditDashboard,
        tiles,
        itemsLoading,
        dashboardLoading,
        dashboardStreaming,
        dashboardFailedToLoad,
        internetConnectionIssue,
        accessDeniedToDashboard,
        error404,
        hasInvalidDashboardId,
        featureFlags,
        querySharingDebug,
        querySharingDebugSummary,
    } = useValues(dashboardLogic)
    const { id: dashboardId } = useMountedLogic(dashboardLogic).props
    useMountedLogic(dashboardPerformanceLogic({ dashboardId, placement }))
    const { currentTeamId } = useValues(teamLogic)
    const { reportDashboardViewed, cancelDashboardRefresh, retryDashboardLoad } = useActions(dashboardLogic)
    const { addInsightToDashboardModalVisible } = useValues(addInsightToDashboardLogic)
    // The filter bar mounts only once tiles load, so the hook needs a new ref object to measure it.
    const [stickyBar, setStickyBar] = useState<HTMLDivElement | null>(null)
    const stickyBarRef = useMemo(() => ({ current: stickyBar }), [stickyBar])
    const stickyBarBottom = useSceneStickyBarBottom(stickyBarRef)
    const { hideAddInsightToDashboardModal } = useActions(addInsightToDashboardLogic)
    const closeAddInsightToDashboardModal = (): void => {
        // Mirror AddInsightToDashboardModal.handleClose, so a close during the chunk load still
        // emits this event. 'insight dashboard modal - closed' is a frozen event name; keep both in sync.
        posthog.capture('insight dashboard modal - closed')
        hideAddInsightToDashboardModal()
    }

    useAttachedContext(
        dashboard ? [{ type: 'dashboard', key: dashboard.id, label: dashboard.name ?? undefined }] : null,
        // The home page renders its primary dashboard as a preview, which the home composer should not pick up
        { active: placement !== DashboardPlacement.ProjectHomepage }
    )

    useFileSystemLogView({
        type: 'dashboard',
        ref: dashboard?.id,
        enabled: Boolean(
            !isPreview && currentTeamId && dashboard?.id && !dashboardFailedToLoad && !accessDeniedToDashboard
        ),
    })

    useOnMountEffect(() => {
        if (!isPreview) {
            reportDashboardViewed()
        }

        // request cancellation of any running insight, widget and tile group loads when this component is no longer in the dom
        // A preview shares its logic with the dashboard it opens, whose mount changes the placement before this cleanup runs
        if (isPreview) {
            return
        }
        return () => cancelDashboardRefresh()
    })

    // `error404` only becomes true once a load has settled as a 404, so pending loads fall through to the empty/loading state
    if (error404 && !dashboard && !dashboardFailedToLoad) {
        return (
            <NotFound
                object="dashboard"
                caption={
                    <>
                        {hasInvalidDashboardId
                            ? 'This dashboard link is not valid.'
                            : 'It may have been deleted, or the link is out of date.'}{' '}
                        <Link to={urls.dashboards()}>Go to your dashboards</Link>.
                    </>
                }
            />
        )
    }

    if (accessDeniedToDashboard) {
        return <AccessDenied object="dashboard" />
    }

    return (
        <SceneContent className={cn('dashboard', compact && 'gap-y-2')}>
            {placement == DashboardPlacement.Dashboard && (
                <DashboardHeader
                    loading={!dashboard && !dashboardFailedToLoad}
                    extraActions={headerActions}
                    reloadOnAIChanges={!parentReloadsOnAIChanges}
                />
            )}
            {placement == DashboardPlacement.Dashboard && !!dashboard?.id && (
                <DashboardSubscribeNudgeTrigger dashboardId={dashboard.id} />
            )}
            {canEditDashboard && addInsightToDashboardModalVisible && (
                <Suspense
                    fallback={
                        <DashboardModalLoading
                            isOpen={addInsightToDashboardModalVisible}
                            onClose={closeAddInsightToDashboardModal}
                            label="Loading insights"
                        />
                    }
                >
                    <AddInsightToDashboardModal />
                </Suspense>
            )}
            {/* Lets a tile copied as a PNG be annotated before it is shared. Export placement renders headlessly. */}
            {placement !== DashboardPlacement.Export && !isPreview && (
                <ScreenShotEditor screenshotKey={dashboardTileScreenshotKey(dashboard?.id)} />
            )}
            <DashboardEmbeddedShareButton dashboard={dashboard} placement={placement} />
            {/* Outside the tile-count branches: a dashboard can keep subscriptions and delivery history after its tiles are removed. */}
            {placement === DashboardPlacement.Dashboard && !!dashboard?.id && (
                <SubscriptionSummaries dashboardId={dashboard.id} className="mt-2 mb-2" />
            )}

            {dashboardFailedToLoad && !tiles?.length ? (
                <InsightErrorState
                    title={
                        internetConnectionIssue
                            ? "We couldn't connect to PostHog. Check your connection and try again."
                            : 'There was an error loading this dashboard'
                    }
                    onRetry={placement === DashboardPlacement.Export ? undefined : retryDashboardLoad}
                    retryLoading={dashboardLoading || dashboardStreaming}
                    placement={placement}
                />
            ) : !tiles || tiles.length === 0 ? (
                <EmptyDashboardComponent loading={itemsLoading || !dashboard} canEdit={canEditDashboard} />
            ) : (
                <div>
                    {dashboardFailedToLoad && (
                        <LemonBanner
                            type="warning"
                            className="mb-4"
                            action={
                                placement === DashboardPlacement.Export
                                    ? undefined
                                    : {
                                          children: 'Try again',
                                          onClick: retryDashboardLoad,
                                          loading: dashboardLoading || dashboardStreaming,
                                          'data-attr': 'dashboard-load-retry',
                                      }
                            }
                        >
                            This dashboard couldn't finish loading.
                        </LemonBanner>
                    )}
                    {!isPreview && (
                        <>
                            <DashboardRetentionBanner />
                            <DashboardQueryScanBanner />
                            <DashboardWarehouseSyncBanner />

                            <SceneStickyBar
                                ref={setStickyBar}
                                showBorderBottom={false}
                                className={cn('flex gap-2 space-y-0', compact && 'py-1')}
                            >
                                <DashboardFilterBar backTo={backTo} />
                            </SceneStickyBar>
                        </>
                    )}

                    {placement === DashboardPlacement.Dashboard &&
                        !isSharedView() &&
                        featureFlags[FEATURE_FLAGS.HOGQL_QUERY_SHARING] === true && (
                            <DashboardQuerySharingDebug
                                dashboardName={dashboard?.name || 'Dashboard'}
                                run={querySharingDebug}
                                summary={querySharingDebugSummary}
                            />
                        )}
                    <DashboardItems
                        showCreateAnomalyAlertButton={showCreateAnomalyAlertButton}
                        stickyTabsTop={isPreview ? undefined : stickyBarBottom}
                    />
                </div>
            )}
        </SceneContent>
    )
}
