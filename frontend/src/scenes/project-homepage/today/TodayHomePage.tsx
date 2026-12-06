import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { Suspense, useLayoutEffect, useRef } from 'react'

import { Button, Text } from '@posthog/quill'
import { PostHogErrorBoundary } from '@posthog/react'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { organizationLogic } from 'scenes/organizationLogic'

import { useTodayHomePaneEnabled } from '~/layout/today/useTodayHomePaneEnabled'

import { QuillTaskComposerSkeleton } from 'products/posthog_ai/frontend/api/composer'

import { TodayExplore } from './TodayExplore'
import { TodayFirstEventWatcher } from './TodayFirstEventWatcher'
import { TodayForYou } from './TodayForYou'
import { todayHighlightsLogic } from './todayHighlightsLogic'
import { TodayHomeComposer } from './TodayHomeComposer'
import { todayHomeEditLogic } from './todayHomeEditLogic'
import { reportIdFromPath, todayLogic } from './todayLogic'
import { TodayPrimaryDashboard } from './TodayPrimaryDashboard'
import { TodayPromoBanner } from './TodayPromoBanner'
import { TodayPulseSection } from './TodayPulseSection'
import { TodayRecents } from './TodayRecents'
import { TodaySampleBanner } from './TodaySampleBanner'

// Its pickers bring in the PostHog AI 1.0 context and mode logic, so only people on 1.0 load them.
const TodayHomeClassicComposer = lazyWithRetry(() =>
    import('./TodayHomeClassicComposer').then((m) => ({ default: m.TodayHomeClassicComposer }))
)

const TodaySeasonalChecklistEntry = lazyWithRetry(() =>
    import('products/today/frontend/seasonal/TodaySeasonalChecklistEntry').then((m) => ({
        default: m.TodaySeasonalChecklistEntry,
    }))
)

function TodaySeasonalChecklistSlot({ sampleData }: { sampleData: boolean }): JSX.Element | null {
    const enabled = useFeatureFlag('TODAY_SEASONAL_CHECKLIST')
    if (!enabled || sampleData) {
        return null
    }
    return (
        <PostHogErrorBoundary fallback={<></>}>
            <Suspense fallback={null}>
                <TodaySeasonalChecklistEntry />
            </Suspense>
        </PostHogErrorBoundary>
    )
}

const TodayWrappedBanner = lazyWithRetry(() =>
    import('products/today/frontend/wrapped/TodayWrappedBanner').then((m) => ({ default: m.TodayWrappedBanner }))
)

function TodayWrappedSlot({ sampleData }: { sampleData: boolean }): JSX.Element | null {
    const enabled = useFeatureFlag('TODAY_WRAPPED')
    if (!enabled || sampleData) {
        return null
    }
    return (
        <PostHogErrorBoundary fallback={<></>}>
            <Suspense fallback={null}>
                <TodayWrappedBanner />
            </Suspense>
        </PostHogErrorBoundary>
    )
}

const DATE_FORMAT = new Intl.DateTimeFormat(undefined, { weekday: 'long', day: 'numeric', month: 'long' })

function TodayMetaLine(): JSX.Element {
    const { now } = useValues(todayLogic)
    const date = new Date(now)
    return (
        <p className="TodayHome__meta">
            <time translate="no" dateTime={date.toISOString()}>
                {DATE_FORMAT.format(date)}
            </time>
        </p>
    )
}

export function TodayHomePage(): JSX.Element {
    const {
        greeting,
        isNewProject,
        recentObjects,
        recentsHasLoaded,
        frequentObjectsLoading,
        returnFocusReportId,
        useSampleData,
    } = useValues(todayLogic)
    const { setReturnFocusReportId } = useActions(todayLogic)
    const { homeEditing } = useValues(todayHomeEditLogic)
    const { toggleHomeEditing } = useActions(todayHomeEditLogic)
    const {
        currentProjectId,
        highlights,
        highlightsLoading,
        highlightsFailed,
        highlightsPending,
        pulsePending,
        pulseTiles,
        pulseSlots,
    } = useValues(todayHighlightsLogic)
    const { pulseViewMounted, pulseViewUpdated, pulseViewUnmounted } = useActions(todayHighlightsLogic)
    const rootRef = useRef<HTMLDivElement>(null)
    const { currentOrganization } = useValues(organizationLogic)
    const postHogAiTasks = useFeatureFlag('PHAI_SANDBOX_MODE')
    // The Home pane lists recents and pins for the whole project, so the page drops its own recents.
    const recentsInSidebar = useTodayHomePaneEnabled()
    const homeComposer = !!currentOrganization?.is_ai_data_processing_approved

    useLayoutEffect(() => {
        pulseViewMounted(useSampleData)
        return () => pulseViewUnmounted()
    }, [currentProjectId, useSampleData, pulseViewMounted, pulseViewUnmounted])

    useLayoutEffect(() => {
        pulseViewUpdated()
    }, [
        highlights,
        highlightsLoading,
        highlightsFailed,
        highlightsPending,
        pulsePending,
        pulseTiles,
        pulseSlots,
        pulseViewUpdated,
        currentProjectId,
        useSampleData,
    ])

    useLayoutEffect(() => {
        const scroller = rootRef.current?.closest('main')
        const savedTop = todayLogic.values.homeScrollTop
        if (scroller && typeof savedTop === 'number') {
            scroller.scrollTop = savedTop
            todayLogic.actions.setHomeScrollTop(null)
        }
        return () => {
            if (scroller && reportIdFromPath(router.values.location.pathname)) {
                todayLogic.actions.setHomeScrollTop(scroller.scrollTop)
            }
        }
    }, [])

    useLayoutEffect(() => {
        if (returnFocusReportId === null) {
            return
        }
        rootRef.current
            ?.querySelector<HTMLElement>(`[data-today-report="${CSS.escape(returnFocusReportId)}"]`)
            ?.focus({ preventScroll: true })
        setReturnFocusReportId(null)
    }, [returnFocusReportId, setReturnFocusReportId])

    return (
        <div ref={rootRef} className="TodayHome Today__page" data-quill>
            <TodaySampleBanner />
            <TodayPromoBanner />
            <TodayWrappedSlot sampleData={useSampleData} />
            <TodaySeasonalChecklistSlot sampleData={useSampleData} />
            <section className="TodayHome__intro" aria-label="Today">
                <div className="TodayHome__greeting">
                    <Text render={<h1 />} className="m-0 text-[21px] font-[560] tracking-[-0.015em]">
                        {greeting}
                    </Text>
                    <Button
                        variant={homeEditing ? 'primary' : 'outline'}
                        size="sm"
                        className="ms-auto"
                        onClick={toggleHomeEditing}
                        data-attr={homeEditing ? 'today-home-edit-save' : 'today-home-edit'}
                    >
                        {homeEditing ? 'Save' : 'Edit'}
                    </Button>
                </div>
                <TodayMetaLine />
                {homeComposer &&
                    (postHogAiTasks ? (
                        <TodayHomeComposer />
                    ) : (
                        <Suspense
                            fallback={
                                <div className="TodayHome__composer">
                                    <QuillTaskComposerSkeleton />
                                </div>
                            }
                        >
                            <TodayHomeClassicComposer />
                        </Suspense>
                    ))}
            </section>
            <div className="TodayHome__body">
                {isNewProject ? <TodayFirstEventWatcher /> : <TodayPulseSection />}
                {isNewProject ? <TodayForYou /> : null}
                {isNewProject ? null : <TodayPrimaryDashboard />}
                {recentsInSidebar ? null : recentsHasLoaded && !frequentObjectsLoading && recentObjects.length === 0 ? (
                    <TodayExplore />
                ) : (
                    <TodayRecents />
                )}
                {isNewProject ? null : <TodayForYou />}
            </div>
        </div>
    )
}
