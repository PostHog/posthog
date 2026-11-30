import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { router } from 'kea-router'
import type { LocationChangedPayload } from 'kea-router/lib/types'
import posthog from 'posthog-js'

import { ApiError } from 'lib/api'
import { NAV_PANEL_CARD_TYPE } from 'lib/components/NavPanelAdvertisement/navPanelAdShared'
import { navPanelProductPushLogic } from 'lib/components/NavPanelAdvertisement/navPanelProductPushLogic'
import { NavPanelSlotCard, pickNavPanelSlotCard } from 'lib/components/NavPanelAdvertisement/navPanelSlotCard'
import { PRODUCT_PUSH_PROMPTS } from 'lib/components/NavPanelAdvertisement/productPushPrompts'
import { FEATURE_FLAGS } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic, getFeatureFlagPayload } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { getProductAccessDisabledReason } from 'lib/utils/accessControlUtils'
import { withTimeout } from 'lib/utils/async'
import { isObject } from 'lib/utils/guards'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { objectsEqual } from 'lib/utils/objects'
import { openAiPrompt } from 'lib/utils/openAiPrompt'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { fileSystemFrequentList } from '~/generated/core/api'
import { recentItemsModel } from '~/models/recentItemsModel'
import { FileSystemEntry } from '~/queries/schema/schema-general'
import { TeamPublicType, TeamType, UserType } from '~/types'

import type { ProductPushCampaignApi } from 'products/growth/frontend/generated/api.schemas'
import { signalsReportsList, signalsReportsRetrieve } from 'products/signals/frontend/generated/api'
import type { SignalReportListApi } from 'products/signals/frontend/generated/api.schemas'
import {
    NO_TODAY_REPORT_RANKING,
    TodayReportList,
    TodayReportRanking,
    TodayReportSnapshot,
    captureTodayReportAction,
    captureTodayReportsImpressed,
} from 'products/signals/frontend/inbox/inboxAnalytics'
import { isActionCapableReport } from 'products/signals/frontend/inbox/inboxTaskKickoffLogic'
import { scoutNamesLogic } from 'products/signals/frontend/inbox/logics/scoutNamesLogic'
import { SignalReport } from 'products/signals/frontend/inbox/types'
import { reportPullRequests } from 'products/signals/frontend/inbox/utils/reportPullRequests'
import type { HighlightItemApi, HighlightsApi } from 'products/today/frontend/generated/api.schemas'

import type { FeatureFlagsSet } from '../../../lib/logic/featureFlagLogic'
import { TodayAskContext, todayAskPrompt } from './todayAskPrompt'
import { EXPLORE_ITEMS, type TodayExploreItem } from './todayExploreItems'
import {
    VISIBLE_ROWS,
    forYouRows,
    productPushSlot,
    reportRows,
    rowReportId,
    type TodayForYouRow,
    type TodayForYouRows,
    type TodayProductPush,
} from './todayForYouRows'
import type { TodayForYouSource, TodayPulseBrief } from './todayForYouSources'
import { todayForYouSourcesLogic } from './todayForYouSourcesLogic'
import { greetingFor } from './todayGreeting'
import { todayHighlightsLogic } from './todayHighlightsLogic'
import { JumpBackObject, jumpBackObjectsForHome, objectKey } from './todayRecentObjects'
import { type TodayReportPreview, reportPreview } from './todayReportPreviews'
import type { TodayReportState } from './todayReportState'
import { isSampleReportId, parseSampleParam, sampleTopReports } from './todaySampleReports'
import { todayVerdictLogic } from './todayVerdictLogic'

export const TOP_REPORT_COUNT = 5
export const MORE_REPORTS_PAGE_SIZE = 20
export const RECENT_OBJECT_COUNT = 4
const RECENT_OBJECT_MORE_COUNT = 8
const CLOCK_MS = 30_000

// Recommended serves the person's stored personal order when they have one.
function todayReportListParams(): Record<string, string | undefined> {
    return {
        view: 'for_you',
        sort: 'recommended',
        created_after: new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString(),
    }
}

/** Where a report was opened from, sent with the `today report opened` event. */
export type TodayReportOpenSource = 'list' | 'more'

/**
 * The list position of a report the person opened from Today. The report page reads it once, and sends the
 * `Inbox report opened` event with it. `step` is the previous / next control on a report page.
 */
export interface TodayReportOpenContext {
    reportId: string
    list: TodayReportList | null
    rank: number | null
    listSize: number | null
    source: TodayReportOpenSource | 'step'
    /** Read from the list row, because the report page loads the report without its personal fields. */
    ranking?: TodayReportRanking
}

/** Where a question to PostHog AI came from, sent with the `today ai asked` event. */
export type TodayAskSource = 'walk_through' | 'report_page'

export type TodayList = 'for_you' | 'recents'
export type TodayJumpBackPinSource = 'picker' | 'card'

export interface TodayReports {
    results: SignalReport[]
    /** Every report that matches the filter, including the ones past the top five. */
    count: number
    /** The personal ranking that ordered the list, so the reports past it keep the same order. */
    rankingId?: string | null
    rankerId?: string | null
}

export interface TodayMoreReports {
    exclude: string[]
    results: SignalReport[]
    count: number
    hasMore: boolean
    rankerId?: string | null
}

/** The report a Today report page shows, read from a path such as `/project/1/home/reports/abc`. */
export function reportIdFromPath(pathname: string): string | null {
    const match = removeProjectIdIfPresent(pathname).match(/^\/home\/reports\/([^/]+)\/?$/)
    return match ? decodeURIComponent(match[1]) : null
}

export function isTodayPath(pathname: string): boolean {
    return /^\/(home(\/reports\/[^/]+)?\/?)?$/.test(removeProjectIdIfPresent(pathname))
}

/**
 * The page shows the report as it was when it loaded, but the action-or-answer framing must follow its current
 * state: somebody can resolve the report or open a PR on it meanwhile. A failed refetch fails closed to answering.
 */
async function currentReportContext(
    report: SignalReport,
    projectId: number | string
): Promise<{ report: SignalReport; canAct: boolean }> {
    let current: SignalReport | null = null
    try {
        // The generated type is wider than the handwritten SignalReport the Inbox helpers take. See loadTopReports.
        current = (await signalsReportsRetrieve(String(projectId), report.id)) as unknown as SignalReport
    } catch {
        current = null
    }
    if (current && isActionCapableReport(report) && !isActionCapableReport(current)) {
        lemonToast.info('This report can no longer take actions, so PostHog AI will answer instead.')
    }
    return { report: current ?? report, canAct: !!current && isActionCapableReport(current) }
}

function todayReportRanking(report: SignalReport, rankerId: string | null | undefined): TodayReportRanking {
    return {
        rankerId: rankerId ?? null,
        personalTier: report.personal_tier ?? null,
        personalReasonShown: !!report.personal_reason,
    }
}

export function signalReportSnapshot(
    report: SignalReport,
    ranking: TodayReportRanking = NO_TODAY_REPORT_RANKING
): TodayReportSnapshot {
    return {
        reportId: report.id,
        priority: report.priority ?? null,
        hasPr: reportPullRequests(report).length > 0,
        signalCount: report.signal_count,
        sourceProducts: report.source_products ?? [],
        ...ranking,
    }
}

export type TodayPromoBanner = Exclude<NavPanelSlotCard, { type: typeof NAV_PANEL_CARD_TYPE.PRODUCT_PUSH }>

interface TodayRankedReport {
    report: TodayReportSnapshot
    rank: number
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface todayLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    activeCampaign: ProductPushCampaignApi | null // navPanelProductPushLogic
    activeCampaignResolved: boolean // navPanelProductPushLogic
    isCloudOrDev: boolean | undefined // preflightLogic
    recents: FileSystemEntry[] // recentItemsModel
    recentsHasLoaded: boolean // recentItemsModel
    scoutNamesBySkill: Record<string, string> // scoutNamesLogic
    currentProjectId: number | string // teamLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    monitoringReports: SignalReportListApi[] | null // todayForYouSourcesLogic
    pulseBriefs: TodayPulseBrief[] | null // todayForYouSourcesLogic
    shownSources: TodayForYouSource[] // todayForYouSourcesLogic
    doneHighlightKeys: string[] // todayHighlightsLogic
    forYouHighlights: HighlightItemApi[] // todayHighlightsLogic
    highlights: HighlightsApi | null // todayHighlightsLogic
    highlightsFailed: boolean // todayHighlightsLogic
    highlightsLoading: boolean // todayHighlightsLogic
    highlightsPending: boolean // todayHighlightsLogic
    highlightsWaitOver: boolean // todayHighlightsLogic
    reportStateOverrides: Record<string, TodayReportState> // todayVerdictLogic
    user: UserType | null // userLogic
    askingAi: boolean
    canLoadMoreReports: boolean
    currentMoreReports: TodayMoreReports | null
    expandedReportRows: Record<string, boolean>
    exploreItems: TodayExploreItem[]
    forYouCanShowLess: boolean
    forYouCanShowMore: boolean
    forYouFailedNote: string | null
    forYouOpenCount: number
    forYouProductPush: TodayProductPush | null
    forYouReady: boolean
    forYouRows: TodayForYouRows
    forYouVisibleRows: TodayForYouRow[]
    frequentObjects: FileSystemEntry[]
    frequentObjectsLoading: boolean
    greeting: string
    growthSlotCard: NavPanelSlotCard | null
    homeScrollTop: number | null
    isNewProject: boolean
    jumpBackPinScope: string | null
    jumpBackPins: Record<string, FileSystemEntry[]>
    listExpanded: Record<TodayList, boolean>
    loadedMoreReports: SignalReport[]
    moreReportCount: number
    moreReports: TodayMoreReports | null
    moreReportsInInbox: number
    moreReportsLoading: boolean
    now: number
    pinnedObjects: FileSystemEntry[]
    promoBanner: TodayPromoBanner | null
    recentObjects: JumpBackObject[]
    reportId: string | null
    reportOpenContext: TodayReportOpenContext | null
    reportPreviews: Record<string, TodayReportPreview>
    reports: SignalReport[]
    reportsBroken: boolean
    reportsFailed: boolean
    returnFocusReportId: string | null
    shownReportIds: string[]
    topReports: TodayReports | null
    topReportsLoading: boolean
    useSampleData: boolean
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface todayLogicActions {
    locationChanged: ({
        method,
        pathname,
        search,
        searchParams,
        hash,
        hashParams,
        initial,
        url,
        routerState,
    }: LocationChangedPayload) => {
        hash: string
        hashParams: Record<string, any>
        initial: boolean
        method: 'POP' | 'PUSH' | 'REPLACE'
        pathname: string
        routerState: Record<string, any>
        search: string
        searchParams: Record<string, any>
        url: string
    } // router
    loadCurrentTeamSuccess: (
        currentTeam: TeamPublicType | null,
        payload?: any
    ) => {
        currentTeam: TeamPublicType | null
        payload?: any
    } // teamLogic
    loadHighlights: (refresh?: boolean | undefined) => boolean // todayHighlightsLogic
    askAi: (
        prompt: string,
        source: TodayAskSource,
        report?: SignalReport
    ) => {
        prompt: string
        report: SignalReport | undefined
        source: TodayAskSource
    }
    askAiFinished: (
        prompt: string,
        reportId: string | null,
        opened: boolean
    ) => {
        opened: boolean
        prompt: string
        reportId: string | null
    }
    exploreOpened: (
        product: string,
        position: number
    ) => {
        position: number
        product: string
    }
    jumpBackOpened: (
        entry: FileSystemEntry,
        position: number,
        frequent: boolean
    ) => {
        entry: FileSystemEntry
        frequent: boolean
        position: number
    }
    loadFrequentObjects: () => any
    loadFrequentObjectsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadFrequentObjectsSuccess: (
        frequentObjects: FileSystemEntry[],
        payload?: any
    ) => {
        frequentObjects: FileSystemEntry[]
        payload?: any
    }
    loadMoreReports: () => any
    loadMoreReportsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadMoreReportsSuccess: (
        moreReports: TodayMoreReports | null,
        payload?: any
    ) => {
        moreReports: TodayMoreReports | null
        payload?: any
    }
    loadTopReports: () => any
    loadTopReportsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadTopReportsSuccess: (
        topReports: TodayReports,
        payload?: any
    ) => {
        topReports: TodayReports
        payload?: any
    }
    reportOpened: (
        report: SignalReport,
        source: TodayReportOpenSource
    ) => {
        report: SignalReport
        source: TodayReportOpenSource
    }
    retryFailedLoads: () => {
        value: true
    }
    setHomeScrollTop: (top: number | null) => {
        top: number | null
    }
    setListExpanded: (
        list: TodayList,
        expanded: boolean
    ) => {
        expanded: boolean
        list: TodayList
    }
    setReportOpenContext: (context: TodayReportOpenContext | null) => {
        context: TodayReportOpenContext | null
    }
    setReturnFocusReportId: (reportId: string | null) => {
        reportId: string | null
    }
    setUseSampleData: (useSampleData: boolean) => {
        useSampleData: boolean
    }
    showMoreForYou: () => {
        value: true
    }
    tick: () => {
        value: true
    }
    toggleJumpBackPin: (
        scope: string,
        entry: FileSystemEntry,
        source: TodayJumpBackPinSource
    ) => {
        entry: FileSystemEntry
        scope: string
        source: TodayJumpBackPinSource
    }
    toggleReportRow: (
        rowKey: string,
        reportId: string
    ) => {
        reportId: string
        rowKey: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface todayLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        reportId: (location: { hash: string; pathname: string; search: string }) => string | null
        reports: (topReports: TodayReports | null) => SignalReport[]
        moreReportCount: (topReports: TodayReports | null) => number
        greeting: (now: number, user: UserType | null) => string
        jumpBackPinScope: (user: UserType | null, currentTeam: TeamPublicType | TeamType | null) => string | null
        pinnedObjects: (
            jumpBackPins: Record<string, FileSystemEntry[]>,
            jumpBackPinScope: string | null
        ) => FileSystemEntry[]
        recentObjects: (
            recents: FileSystemEntry[],
            frequentObjects: FileSystemEntry[],
            pinnedObjects: FileSystemEntry[]
        ) => JumpBackObject[]
        shownReportIds: (reports: SignalReport[]) => string[]
        currentMoreReports: (
            moreReports: TodayMoreReports | null,
            shownReportIds: string[],
            useSampleData: boolean
        ) => TodayMoreReports | null
        loadedMoreReports: (currentMoreReports: TodayMoreReports | null) => SignalReport[]
        canLoadMoreReports: (
            currentMoreReports: TodayMoreReports | null,
            useSampleData: boolean,
            moreReportCount: number
        ) => boolean
        moreReportsInInbox: (currentMoreReports: TodayMoreReports | null) => number
        growthSlotCard: (
            featureFlags: FeatureFlagsSet,
            isCloudOrDev: boolean | undefined,
            activeCampaign: ProductPushCampaignApi | null,
            activeCampaignResolved: boolean,
            user: UserType | null
        ) => NavPanelSlotCard | null
        forYouProductPush: (
            growthSlotCard: NavPanelSlotCard | null,
            user: UserType | null,
            useSampleData: boolean
        ) => TodayProductPush | null
        promoBanner: (growthSlotCard: NavPanelSlotCard | null, useSampleData: boolean) => TodayPromoBanner | null
        forYouRows: (
            reports: SignalReport[],
            loadedMoreReports: SignalReport[],
            forYouHighlights: HighlightItemApi[],
            doneHighlightKeys: string[],
            reportStateOverrides: Record<string, TodayReportState>,
            forYouProductPush: TodayProductPush | null,
            shownSources: TodayForYouSource[],
            monitoringReports: SignalReportListApi[] | null,
            pulseBriefs: TodayPulseBrief[] | null,
            useSampleData: boolean
        ) => TodayForYouRows
        reportsBroken: (reportsFailed: boolean, topReports: TodayReports | null) => boolean
        forYouReady: (
            topReports: TodayReports | null,
            reportsFailed: boolean,
            highlightsPending: boolean,
            highlightsWaitOver: boolean,
            forYouRows: TodayForYouRows
        ) => boolean
        forYouFailedNote: (reportsBroken: boolean, highlightsFailed: boolean) => string | null
        forYouOpenCount: (forYouRows: TodayForYouRows) => number
        forYouVisibleRows: (forYouRows: TodayForYouRows, listExpanded: Record<TodayList, boolean>) => TodayForYouRow[]
        forYouCanShowMore: (
            forYouRows: TodayForYouRows,
            listExpanded: Record<TodayList, boolean>,
            canLoadMoreReports: boolean,
            shownSources: TodayForYouSource[]
        ) => boolean
        forYouCanShowLess: (forYouRows: TodayForYouRows, listExpanded: Record<TodayList, boolean>) => boolean
        isNewProject: (currentTeam: TeamPublicType | TeamType | null, useSampleData: boolean) => boolean
        exploreItems: (currentTeam: TeamPublicType | TeamType | null) => TodayExploreItem[]
        reportPreviews: (
            reports: SignalReport[],
            loadedMoreReports: SignalReport[],
            scoutNamesBySkill: Record<string, string>
        ) => Record<string, TodayReportPreview>
    }
}

export type todayLogicType = MakeLogicType<todayLogicValues, todayLogicActions, Record<string, any>, todayLogicMeta>

export const todayLogic = kea<todayLogicType>([
    path(['scenes', 'project-homepage', 'today', 'todayLogic']),
    connect(() => ({
        values: [
            userLogic,
            ['user'],
            teamLogic,
            ['currentTeam', 'currentProjectId'],
            recentItemsModel,
            ['recents', 'recentsHasLoaded'],
            todayHighlightsLogic,
            [
                'highlights',
                'highlightsLoading',
                'highlightsFailed',
                'highlightsPending',
                'highlightsWaitOver',
                'forYouHighlights',
                'doneHighlightKeys',
            ],
            todayVerdictLogic,
            ['reportStateOverrides'],
            featureFlagLogic,
            ['featureFlags'],
            navPanelProductPushLogic,
            ['activeCampaign', 'activeCampaignResolved'],
            preflightLogic,
            ['isCloudOrDev'],
            scoutNamesLogic,
            ['scoutNamesBySkill'],
            todayForYouSourcesLogic,
            ['shownSources', 'monitoringReports', 'pulseBriefs'],
        ],
        actions: [
            router,
            ['locationChanged'],
            todayHighlightsLogic,
            ['loadHighlights'],
            teamLogic,
            ['loadCurrentTeamSuccess'],
        ],
    })),
    actions({
        // `report` is the report the person reads. Without it, the context is the report list.
        askAi: (prompt: string, source: TodayAskSource, report?: SignalReport) => ({ prompt, source, report }),
        askAiFinished: (prompt: string, reportId: string | null, opened: boolean) => ({ prompt, reportId, opened }),
        reportOpened: (report: SignalReport, source: TodayReportOpenSource) => ({ report, source }),
        toggleReportRow: (rowKey: string, reportId: string) => ({ rowKey, reportId }),
        exploreOpened: (product: string, position: number) => ({ product, position }),
        setHomeScrollTop: (top: number | null) => ({ top }),
        setReturnFocusReportId: (reportId: string | null) => ({ reportId }),
        setReportOpenContext: (context: TodayReportOpenContext | null) => ({ context }),
        setListExpanded: (list: TodayList, expanded: boolean) => ({ list, expanded }),
        toggleJumpBackPin: (scope: string, entry: FileSystemEntry, source: TodayJumpBackPinSource) => ({
            scope,
            entry,
            source,
        }),
        jumpBackOpened: (entry: FileSystemEntry, position: number, frequent: boolean) => ({
            entry,
            position,
            frequent,
        }),
        showMoreForYou: true,
        retryFailedLoads: true,
        setUseSampleData: (useSampleData: boolean) => ({ useSampleData }),
        tick: true,
    }),
    loaders(({ values }) => ({
        frequentObjects: [
            [] as FileSystemEntry[],
            {
                loadFrequentObjects: async (): Promise<FileSystemEntry[]> => {
                    if (values.useSampleData || values.currentProjectId === null) {
                        return []
                    }
                    try {
                        const projectId = values.currentProjectId
                        const entries = await withTimeout(
                            (signal) => fileSystemFrequentList(String(projectId), { limit: 8 }, { signal }),
                            10_000,
                            'loadFrequentObjects timed out'
                        )
                        if (values.currentProjectId !== projectId) {
                            return []
                        }
                        return entries.map((entry) => ({
                            id: entry.id,
                            path: entry.path,
                            type: entry.type,
                            ref: entry.ref ?? undefined,
                            href: entry.href ?? undefined,
                            meta: isObject(entry.meta) ? entry.meta : undefined,
                            last_viewed_at: entry.last_viewed_at,
                        }))
                    } catch (error) {
                        if (!(error instanceof ApiError && error.status === 403)) {
                            posthog.captureException(error)
                        }
                        return []
                    }
                },
            },
        ],
        topReports: [
            null as TodayReports | null,
            {
                loadTopReports: async (): Promise<TodayReports> => {
                    if (values.useSampleData) {
                        return sampleTopReports(TOP_REPORT_COUNT)
                    }
                    if (values.currentProjectId === null) {
                        return { results: [], count: 0 }
                    }
                    // The person's own reports, ranked and counted.
                    let response
                    try {
                        response = await signalsReportsList(String(values.currentProjectId), {
                            ...todayReportListParams(),
                            limit: TOP_REPORT_COUNT,
                        })
                    } catch (error) {
                        if (error instanceof ApiError && error.status === 403) {
                            return { results: [], count: 0 }
                        }
                        throw error
                    }
                    // Today passes reports to the Inbox's helpers, which take the handwritten SignalReport. The
                    // generated row type is wider (string status and priority, read-only arrays), so the cast
                    // goes away when the Inbox moves to generated types.
                    return {
                        results: response.results as unknown as SignalReport[],
                        count: response.count,
                        rankingId: response.ranking_id,
                        rankerId: response.ranker ?? null,
                    }
                },
            },
        ],
        moreReports: [
            null as TodayMoreReports | null,
            {
                loadMoreReports: async (): Promise<TodayMoreReports | null> => {
                    if (values.currentProjectId === null) {
                        return null
                    }
                    const exclude = values.shownReportIds
                    const loaded = values.loadedMoreReports
                    const response = await signalsReportsList(String(values.currentProjectId), {
                        ...todayReportListParams(),
                        limit: MORE_REPORTS_PAGE_SIZE,
                        offset: loaded.length,
                        exclude: exclude.length > 0 ? exclude : undefined,
                        ranking_id: values.topReports?.rankingId ?? undefined,
                    })
                    const results = [...loaded, ...(response.results as unknown as SignalReport[])]
                    return {
                        exclude,
                        results,
                        count: response.count,
                        hasMore: response.results.length === MORE_REPORTS_PAGE_SIZE && results.length < response.count,
                        rankerId: response.ranker ?? null,
                    }
                },
            },
        ],
    })),
    reducers({
        // Turned on with `?sample=1` and kept until `?sample=0`, so the sample survives moving between pages.
        useSampleData: [false, { persist: true }, { setUseSampleData: (_, { useSampleData }) => useSampleData }],
        jumpBackPins: [
            {} as Record<string, FileSystemEntry[]>,
            { persist: true },
            {
                toggleJumpBackPin: (state, { scope, entry }) => {
                    const pins = state[scope] ?? []
                    const key = objectKey(entry)
                    const { jumpBackReason: _, ...stored } = entry as JumpBackObject
                    const next = pins.some((pin) => objectKey(pin) === key)
                        ? pins.filter((pin) => objectKey(pin) !== key)
                        : [...pins, stored]
                    return { ...state, [scope]: next }
                },
            },
        ],
        // A question about a report waits for the report's current state before PostHog AI opens.
        askingAi: [false, { askAi: (_, { report }) => !!report, askAiFinished: () => false }],
        expandedReportRows: [
            {} as Record<string, boolean>,
            {
                toggleReportRow: (state, { rowKey }) => {
                    const { [rowKey]: open, ...rest } = state
                    return open ? rest : { ...state, [rowKey]: true }
                },
            },
        ],
        homeScrollTop: [
            null as number | null,
            {
                setHomeScrollTop: (_, { top }) => top,
                locationChanged: (top, { pathname }) => (isTodayPath(pathname) ? top : null),
            },
        ],
        reportOpenContext: [
            null as TodayReportOpenContext | null,
            { setReportOpenContext: (_, { context }) => context },
        ],
        returnFocusReportId: [
            null as string | null,
            {
                setReturnFocusReportId: (_, { reportId }) => reportId,
                locationChanged: (reportId, { pathname }) =>
                    isTodayPath(pathname) ? (reportIdFromPath(pathname) ?? reportId) : null,
            },
        ],
        reportsFailed: [
            false,
            {
                loadTopReports: () => false,
                loadTopReportsFailure: () => true,
            },
        ],
        now: [Date.now(), { tick: () => Date.now() }],
        moreReports: {
            setUseSampleData: () => null,
        },
        topReports: {
            setUseSampleData: () => null,
        },
        listExpanded: [
            { for_you: false, recents: false } as Record<TodayList, boolean>,
            {
                setListExpanded: (state, { list, expanded }) => ({ ...state, [list]: expanded }),
            },
        ],
    }),
    selectors({
        reportId: [
            () => [router.selectors.location],
            (location: { pathname: string }): string | null => reportIdFromPath(location.pathname),
        ],
        reports: [
            (s) => [s.topReports],
            (topReports: TodayReports | null): SignalReport[] => topReports?.results ?? [],
        ],
        moreReportCount: [
            (s) => [s.topReports],
            (topReports: TodayReports | null): number =>
                topReports ? Math.max(topReports.count - topReports.results.length, 0) : 0,
        ],
        greeting: [
            (s) => [s.now, s.user],
            (now: number, user: UserType | null): string => greetingFor(new Date(now), user?.first_name),
        ],
        jumpBackPinScope: [
            (s) => [s.user, s.currentTeam],
            (user: UserType | null, currentTeam: TeamPublicType | TeamType | null): string | null =>
                user && currentTeam ? `${user.uuid}/${currentTeam.id}` : null,
        ],
        pinnedObjects: [
            (s) => [s.jumpBackPins, s.jumpBackPinScope],
            (jumpBackPins: Record<string, FileSystemEntry[]>, jumpBackPinScope: string | null): FileSystemEntry[] =>
                jumpBackPinScope ? (jumpBackPins[jumpBackPinScope] ?? []) : [],
        ],
        recentObjects: [
            (s) => [s.recents, s.frequentObjects, s.pinnedObjects],
            (
                recents: FileSystemEntry[],
                frequentObjects: FileSystemEntry[],
                pinnedObjects: FileSystemEntry[]
            ): JumpBackObject[] =>
                jumpBackObjectsForHome(recents, frequentObjects, RECENT_OBJECT_MORE_COUNT, pinnedObjects),
        ],
        shownReportIds: [(s) => [s.reports], (reports: SignalReport[]): string[] => reports.map((report) => report.id)],
        currentMoreReports: [
            (s) => [s.moreReports, s.shownReportIds, s.useSampleData],
            (
                moreReports: TodayMoreReports | null,
                shownReportIds: string[],
                useSampleData: boolean
            ): TodayMoreReports | null =>
                moreReports && !useSampleData && objectsEqual(moreReports.exclude, shownReportIds) ? moreReports : null,
        ],
        loadedMoreReports: [
            (s) => [s.currentMoreReports],
            (currentMoreReports: TodayMoreReports | null): SignalReport[] => currentMoreReports?.results ?? [],
        ],
        canLoadMoreReports: [
            (s) => [s.currentMoreReports, s.useSampleData, s.moreReportCount],
            (currentMoreReports: TodayMoreReports | null, useSampleData: boolean, moreReportCount: number): boolean => {
                if (useSampleData) {
                    return false
                }
                if (currentMoreReports) {
                    return currentMoreReports.hasMore
                }
                return moreReportCount > 0
            },
        ],
        moreReportsInInbox: [
            (s) => [s.currentMoreReports],
            (currentMoreReports: TodayMoreReports | null): number =>
                currentMoreReports && !currentMoreReports.hasMore
                    ? Math.max(currentMoreReports.count - currentMoreReports.results.length, 0)
                    : 0,
        ],
        growthSlotCard: [
            // featureFlags is a dependency so the broadcast payload is read again when flags reload.
            (s) => [s.featureFlags, s.isCloudOrDev, s.activeCampaign, s.activeCampaignResolved, s.user],
            (
                _featureFlags: FeatureFlagsSet,
                isCloudOrDev: boolean | undefined,
                activeCampaign: ProductPushCampaignApi | null,
                activeCampaignResolved: boolean,
                user: UserType | null
            ): NavPanelSlotCard | null =>
                pickNavPanelSlotCard({
                    isCloudOrDev,
                    broadcastPayload: getFeatureFlagPayload(FEATURE_FLAGS.NAV_PANEL_BROADCAST),
                    activeCampaign,
                    campaignResolved: activeCampaignResolved,
                    user,
                }),
        ],
        forYouProductPush: [
            (s) => [s.growthSlotCard, s.user, s.useSampleData],
            (
                growthSlotCard: NavPanelSlotCard | null,
                user: UserType | null,
                useSampleData: boolean
            ): TodayProductPush | null => {
                if (growthSlotCard?.type !== NAV_PANEL_CARD_TYPE.PRODUCT_PUSH || !user || useSampleData) {
                    return null
                }
                const { campaign } = growthSlotCard
                return PRODUCT_PUSH_PROMPTS[campaign.product_key]
                    ? { campaign, slot: productPushSlot(campaign.id, user.uuid, dayjs().format('YYYY-MM-DD')) }
                    : null
            },
        ],
        promoBanner: [
            (s) => [s.growthSlotCard, s.useSampleData],
            (growthSlotCard: NavPanelSlotCard | null, useSampleData: boolean): TodayPromoBanner | null =>
                // The sample data banner already takes the top of the page.
                !growthSlotCard || growthSlotCard.type === NAV_PANEL_CARD_TYPE.PRODUCT_PUSH || useSampleData
                    ? null
                    : growthSlotCard,
        ],
        forYouRows: [
            (s) => [
                s.reports,
                s.loadedMoreReports,
                s.forYouHighlights,
                s.doneHighlightKeys,
                s.reportStateOverrides,
                s.forYouProductPush,
                s.shownSources,
                s.monitoringReports,
                s.pulseBriefs,
                s.useSampleData,
            ],
            (
                reports: SignalReport[],
                loadedMoreReports: SignalReport[],
                highlights: HighlightItemApi[],
                doneHighlightKeys: string[],
                reportStateOverrides: Record<string, TodayReportState>,
                productPush: TodayProductPush | null,
                shownSources: TodayForYouSource[],
                monitoringReports: SignalReportListApi[] | null,
                pulseBriefs: TodayPulseBrief[] | null,
                useSampleData: boolean
            ): TodayForYouRows =>
                forYouRows({
                    reports,
                    loadedMoreReports,
                    highlights,
                    doneHighlightKeys,
                    reportStateOverrides,
                    // The sample shows sample reports only, so it leaves out the project's real fixes and briefs.
                    monitoringReports: useSampleData ? [] : (monitoringReports ?? []),
                    pulseBriefs: useSampleData ? [] : (pulseBriefs ?? []),
                    shownSources,
                    productPush,
                }),
        ],
        reportsBroken: [
            (s) => [s.reportsFailed, s.topReports],
            (reportsFailed: boolean, topReports: TodayReports | null): boolean => reportsFailed && topReports === null,
        ],
        forYouReady: [
            (s) => [s.topReports, s.reportsFailed, s.highlightsPending, s.highlightsWaitOver, s.forYouRows],
            (
                topReports: TodayReports | null,
                reportsFailed: boolean,
                highlightsPending: boolean,
                highlightsWaitOver: boolean,
                { rows }: TodayForYouRows
            ): boolean =>
                (topReports !== null || reportsFailed) &&
                (!highlightsPending || (highlightsWaitOver && rows.length > 0)),
        ],
        forYouFailedNote: [
            (s) => [s.reportsBroken, s.highlightsFailed],
            (reportsBroken: boolean, highlightsFailed: boolean): string | null =>
                reportsBroken && highlightsFailed
                    ? 'Reports and highlights didn’t load.'
                    : reportsBroken
                      ? 'Reports didn’t load.'
                      : highlightsFailed
                        ? 'Highlights didn’t load.'
                        : null,
        ],
        forYouOpenCount: [
            (s) => [s.forYouRows],
            ({ rows }: TodayForYouRows): number =>
                rows.filter((row) => !row.done && row.kind !== 'product_push').length,
        ],
        forYouVisibleRows: [
            (s) => [s.forYouRows, s.listExpanded],
            ({ rows, limit }: TodayForYouRows, listExpanded: Record<TodayList, boolean>): TodayForYouRow[] =>
                listExpanded.for_you ? rows : rows.slice(0, limit),
        ],
        forYouCanShowMore: [
            (s) => [s.forYouRows, s.listExpanded, s.canLoadMoreReports, s.shownSources],
            (
                { rows, limit }: TodayForYouRows,
                listExpanded: Record<TodayList, boolean>,
                canLoadMoreReports: boolean,
                shownSources: TodayForYouSource[]
            ): boolean =>
                (!listExpanded.for_you && rows.length > limit) ||
                (canLoadMoreReports && shownSources.includes('reports')),
        ],
        forYouCanShowLess: [
            (s) => [s.forYouRows, s.listExpanded],
            ({ rows }: TodayForYouRows, listExpanded: Record<TodayList, boolean>): boolean =>
                listExpanded.for_you && rows.length > VISIBLE_ROWS + 1,
        ],
        isNewProject: [
            (s) => [s.currentTeam, s.useSampleData],
            (currentTeam: TeamPublicType | TeamType | null, useSampleData: boolean): boolean =>
                !useSampleData && currentTeam?.ingested_event === false,
        ],
        exploreItems: [
            (s) => [s.currentTeam],
            (): TodayExploreItem[] => EXPLORE_ITEMS.filter((item) => !getProductAccessDisabledReason(item)),
        ],
        reportPreviews: [
            (s) => [s.reports, s.loadedMoreReports, s.scoutNamesBySkill],
            (
                reports: SignalReport[],
                loadedMoreReports: SignalReport[],
                scoutNamesBySkill: Record<string, string>
            ): Record<string, TodayReportPreview> => {
                const previews: Record<string, TodayReportPreview> = {}
                for (const report of [...reports, ...loadedMoreReports]) {
                    const preview = reportPreview(report, scoutNamesBySkill)
                    if (preview) {
                        previews[report.id] = preview
                    }
                }
                return previews
            },
        ],
    }),
    listeners(({ actions, values, cache }) => {
        const rowRanking = (report: SignalReport, source: TodayReportOpenSource): TodayReportRanking =>
            todayReportRanking(
                report,
                source === 'more' ? values.currentMoreReports?.rankerId : values.topReports?.rankerId
            )
        // The ranking dataset reads these as the home's exposure log: one impression per report per mount,
        // like the Inbox list.
        const impress = (list: TodayReportList, ranked: TodayRankedReport[], listSize: number): void => {
            const impressed: Set<string> = (cache.impressedReportIds ??= new Set<string>())
            const fresh = ranked.filter(({ report }) => !impressed.has(report.reportId))
            if (fresh.length === 0) {
                return
            }
            fresh.forEach(({ report }) => impressed.add(report.reportId))
            captureTodayReportsImpressed({
                list,
                reports: fresh.map(({ report }) => report),
                ranks: fresh.map(({ rank }) => rank),
                listSize,
            })
        }
        const captureImpressions = (): void => {
            if (values.useSampleData) {
                return
            }
            const { rows } = values.forYouRows
            // pinned: the ranking dataset reads the home list as 'briefing'. Renaming it breaks the dataset.
            impress(
                'briefing',
                reportRows(rows, 'list').map((row, index) => ({
                    report: signalReportSnapshot(row.report, rowRanking(row.report, 'list')),
                    rank: index + 1,
                })),
                values.reports.length
            )
            const moreRows = reportRows(rows, 'more')
            impress(
                'sidebar_more',
                moreRows.map((row, index) => ({
                    report: signalReportSnapshot(row.report, rowRanking(row.report, 'more')),
                    rank: index + 1,
                })),
                moreRows.length
            )
        }
        const capturePreview = (reportId: string, list: TodayReportList, rank: number): void => {
            captureTodayReportAction({
                reportId,
                actionType: 'expand_preview',
                todaySurface: 'list',
                extra: { list, rank },
            })
        }
        return {
            loadCurrentTeamSuccess: () => actions.loadFrequentObjects(),
            toggleJumpBackPin: ({ scope, entry, source }) => {
                if (!values.useSampleData) {
                    posthog.capture('today jump back pin toggled', {
                        object_type: entry.type,
                        source,
                        pinned: (values.jumpBackPins[scope] ?? []).some((pin) => objectKey(pin) === objectKey(entry)),
                        pin_count: (values.jumpBackPins[scope] ?? []).length,
                    })
                }
            },
            jumpBackOpened: ({ entry, position, frequent }) => {
                if (!values.useSampleData) {
                    posthog.capture('today jump back opened', {
                        object_type: entry.type,
                        object_ref: entry.ref ?? entry.id,
                        position,
                        reason: frequent ? 'frequent' : 'recent',
                    })
                }
            },
            askAi: async ({ prompt, source, report }, breakpoint) => {
                const disposables = cache.disposables
                let context: TodayAskContext
                // Sample reports have ids that do not exist, so PostHog AI gets no context to look up. A real
                // report can still open while sample mode is on, so a report decides by its own id.
                if (report) {
                    context = isSampleReportId(report.id)
                        ? { kind: 'none' }
                        : { kind: 'report', ...(await currentReportContext(report, values.currentProjectId)) }
                    breakpoint()
                } else {
                    context = values.useSampleData ? { kind: 'none' } : { kind: 'reports', reports: values.reports }
                }
                const opened = await openAiPrompt(todayAskPrompt(prompt, context), {
                    target: 'scene',
                    isCancelled: () => disposables.isDisposed,
                })
                actions.askAiFinished(prompt, report?.id ?? null, opened)
                if (!opened) {
                    return
                }
                // pinned: analytics event name and properties. Renaming them breaks dashboards.
                posthog.capture('today ai asked', {
                    source,
                    context: context.kind,
                    report_id: context.kind === 'report' ? context.report.id : null,
                })
            },
            tick: () => {
                const { now, highlights } = values
                if (highlights && !values.highlightsLoading && now >= Date.parse(highlights.refresh_at)) {
                    actions.loadHighlights()
                }
            },
            setUseSampleData: () => {
                actions.loadTopReports()
                actions.loadFrequentObjects()
            },
            exploreOpened: ({ product, position }) => {
                posthog.capture('today explore opened', { product, position })
            },
            toggleReportRow: ({ rowKey, reportId }) => {
                if (!values.expandedReportRows[rowKey] || values.useSampleData) {
                    return
                }
                const { rows } = values.forYouRows
                for (const [list, source, reportList] of [
                    ['team', 'list', 'briefing'],
                    ['more', 'more', 'sidebar_more'],
                ] as const) {
                    const listRows = reportRows(rows, source)
                    const index = listRows.findIndex((row) => row.report.id === reportId)
                    if (index !== -1) {
                        posthog.capture('today report previewed', {
                            list,
                            report_id: reportId,
                            rank: index + 1,
                            has_metric: !!listRows[index].report.metrics?.length,
                            surface: 'list',
                        })
                        capturePreview(reportId, reportList, index + 1)
                        return
                    }
                }
            },
            // A verdict that failed without an answer can still have saved, so the list reloads from the server.
            [todayVerdictLogic.actionTypes.setReportVerdictFailure]: () => {
                if (!values.useSampleData) {
                    actions.loadTopReports()
                }
            },
            showMoreForYou: () => {
                actions.setListExpanded('for_you', true)
                if (values.canLoadMoreReports && values.shownSources.includes('reports')) {
                    actions.loadMoreReports()
                }
            },
            retryFailedLoads: () => {
                if (values.reportsBroken) {
                    actions.loadTopReports()
                }
                if (values.highlightsFailed) {
                    actions.loadHighlights()
                }
            },
            locationChanged: ({ searchParams }) => {
                const useSampleData = parseSampleParam(searchParams.sample)
                if (useSampleData !== null && useSampleData !== values.useSampleData) {
                    actions.setUseSampleData(useSampleData)
                }
                const { reportId, listExpanded } = values
                if (reportId && !listExpanded.for_you) {
                    const { rows, limit } = values.forYouRows
                    if (rows.findIndex((row) => rowReportId(row) === reportId) >= limit) {
                        actions.setListExpanded('for_you', true)
                    }
                }
            },
            loadTopReports: () => {
                cache.topReportsStartedAt = performance.now()
            },
            loadTopReportsSuccess: ({ topReports }) => {
                if (values.useSampleData) {
                    return
                }
                captureImpressions()
                // pinned: analytics event name and properties. Renaming them breaks dashboards.
                posthog.capture('today home loaded', {
                    report_count: topReports.results.length,
                    more_report_count: values.moreReportCount,
                    jump_back_ranking: 'recent-and-frequent-v1',
                    duration_ms:
                        cache.topReportsStartedAt != null
                            ? Math.round(performance.now() - cache.topReportsStartedAt)
                            : null,
                })
            },
            loadMoreReports: () => {
                // pinned: analytics event name and properties. Renaming them breaks dashboards.
                posthog.capture('today more reports clicked', { shown_report_count: values.shownReportIds.length })
            },
            loadMoreReportsSuccess: () => {
                captureImpressions()
                // pinned: analytics event name and properties. Renaming them breaks dashboards.
                posthog.capture('today more reports loaded', {
                    report_count: values.loadedMoreReports.length,
                    inbox_report_count: values.moreReportsInInbox,
                })
            },
            loadMoreReportsFailure: () => {
                lemonToast.error('Couldn’t load more reports. Try again in a minute.')
            },
            reportOpened: ({ report, source }) => {
                const listRows = reportRows(values.forYouRows.rows, source)
                const rank = listRows.findIndex((row) => row.report.id === report.id) + 1
                const ranking = rowRanking(report, source)
                actions.setReportOpenContext({
                    reportId: report.id,
                    list: source === 'more' ? 'sidebar_more' : 'briefing',
                    rank: rank || null,
                    listSize: listRows.length,
                    source,
                    ranking,
                })
                if (values.useSampleData) {
                    return
                }
                // pinned: analytics event name and properties. Renaming them breaks dashboards.
                posthog.capture('today report opened', {
                    report_id: report.id,
                    priority: report.priority ?? null,
                    has_pr: !!report.implementation_pr_url,
                    source,
                    ranker_id: ranking.rankerId,
                    personal_tier: ranking.personalTier,
                    personal_reason_shown: ranking.personalReasonShown,
                })
            },
        }
    }),
    afterMount(({ actions, values, cache }) => {
        // `now` defaults to the time the module loaded, so set it before anything reads the hour.
        actions.tick()
        const useSampleData = parseSampleParam(router.values.searchParams.sample)
        if (useSampleData !== null && useSampleData !== values.useSampleData) {
            actions.setUseSampleData(useSampleData)
        } else {
            actions.loadTopReports()
        }
        actions.loadFrequentObjects()
        cache.disposables.add(() => {
            const clock = window.setInterval(() => actions.tick(), CLOCK_MS)
            return () => clearInterval(clock)
        }, 'clock')
    }),
])
