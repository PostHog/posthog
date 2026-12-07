import {
    MakeLogicType,
    actions,
    connect,
    events,
    kea,
    listeners,
    path,
    reducers,
    selectors,
    sharedListeners,
} from 'kea'
import { loaders } from 'kea-loaders'
import { actionToUrl, router, urlToAction } from 'kea-router'

import { lemonToast } from '@posthog/lemon-ui'

import { ApiError } from 'lib/api-error'
import { FIRST_REPORT_SCOUT_NAME } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { reconcileById } from 'lib/utils/objects'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import {
    signalsScoutChatTasksCreate,
    signalsScoutConfigDestroy,
    signalsScoutConfigList,
    signalsScoutConfigRun,
    signalsScoutConfigStop,
    signalsScoutConfigSync,
    signalsScoutConfigUpdate,
    signalsScoutMetadataGet,
    signalsScoutRunsFindingsSummary,
    signalsScoutRunsList,
    signalsScoutRunsRecentPerScout,
} from 'products/signals/frontend/generated/api'
import type {
    FleetFindingsSummaryApi,
    PatchedSignalScoutConfigUpdateApi,
    ScoutMetadataApi,
    SignalScoutConfigApi,
    SignalsScoutConfigSyncSurface,
    SlackScoutChatApi,
} from 'products/signals/frontend/generated/api.schemas'
import { llmSkillsNameArchiveCreate, llmSkillsNamePublishCommunityCreate } from 'products/skills/frontend/generated/api'
import type { CommunitySkillScoutConfigApi } from 'products/skills/frontend/generated/api.schemas'

import {
    captureScoutAction,
    captureScoutChatStartFailed,
    captureScoutChatStarted,
    captureScoutConfigChanged,
    captureScoutToolsSaveResult,
    ScoutChatType,
    ScoutDeleteEntryPoint,
    ScoutFleetSyncOutcome,
    ScoutSurface,
} from '../inboxAnalytics'
import { SignalScoutRunSummary } from '../types'
import { aiConsentDisabledReason } from '../utils/aiConsent'
import { compareScoutsByName, SCOUT_GROUP_ORDER, scoutGroup, ScoutGroupKey, ScoutRosterRow } from '../utils/scoutGroups'
import { selfDrivingSpendLogic } from './selfDrivingSpendLogic'

export type ScoutEnabledFilter = 'all' | 'enabled' | 'disabled'
export type ScoutRosterSort = 'name' | 'status' | 'created' | 'updated' | 'last_run'
import type { BreakPointFunction } from 'kea'

import type { UserType } from '~/types'

import { configMatchesScoutOwner, listScoutOwnerOptions } from '../utils/scoutOwners'
import type { ScoutOwnerOption } from '../utils/scoutOwners'
import {
    computeFleetSummary,
    computeScoutRollups,
    FleetSummary,
    isSettledRun,
    normalizeRunStatus,
    runResponseCoversFleet,
    scoutDisplayName,
    scoutNamesBySkill,
    SCOUT_ROSTER_WINDOW_HOURS,
    SCOUT_RUNS_PER_SCOUT,
    SCOUT_RUNS_WINDOW_HOURS,
    ScoutRollup,
} from '../utils/scoutRunsWindow'
import { configMatchesScoutTags, listScoutTagOptions } from '../utils/scoutTags'
import type { ScoutTagOption } from '../utils/scoutTags'

// Exported because kea-typegen writes an import for it into any logic that connects `scoutConfigs`,
// which Replay Vision's scanner scouts do.
export type SignalScoutConfig = SignalScoutConfigApi
type SignalScoutConfigUpdate = PatchedSignalScoutConfigUpdateApi

const SCOUT_RECENCY_TIMESTAMPS: Record<
    'created' | 'updated' | 'last_run',
    (config: SignalScoutConfig) => string | null
> = {
    created: (config) => config.created_at,
    updated: (config) => config.updated_at,
    last_run: (config) => config.last_run_at,
}

// `setTimeout` fires at once when the delay is longer than this. A reset further out sets no timer,
// so the chats stay disabled until the page reloads.
const MAX_TIMEOUT_MS = 2 ** 31 - 1

export interface ScoutChatRefusal {
    reason: string
    retryAt: number | null
}

/**
 * Why the server refused a scout chat, and when it may start again. Covers the daily cap and the
 * team's PostHog Desktop usage and billing limits, which refuse every scout chat until they lift.
 */
function scoutChatRefusalFromError(error: unknown): ScoutChatRefusal | null {
    if (!(error instanceof ApiError) || error.status !== 429) {
        return null
    }
    if (error.code === 'throttled') {
        const seconds = Number(error.headers?.get('Retry-After'))
        if (!Number.isSafeInteger(seconds) || seconds <= 0) {
            return null
        }
        const retryAt = Date.now() + seconds * 1000
        return {
            reason: `You've reached today's limit for scout chats. Try again after ${formatRetryAt(retryAt)}.`,
            retryAt,
        }
    }
    if (
        error.code === 'usage_limit_exceeded' ||
        error.code === 'posthog_code_billing_limit_exceeded' ||
        error.data?.type === 'billing_limit'
    ) {
        const message = error.data?.error || error.detail || "You've reached your PostHog Desktop usage limit."
        const resetAt = error.data?.reset_at ? dayjs(error.data.reset_at) : null
        const retryAt = resetAt?.isValid() && resetAt.isAfter(dayjs()) ? resetAt.valueOf() : null
        return { reason: retryAt ? `${message} Try again after ${formatRetryAt(retryAt)}.` : message, retryAt }
    }
    return null
}

function formatRetryAt(retryAt: number): string {
    return dayjs(retryAt).format(dayjs(retryAt).isSame(dayjs(), 'day') ? 'h:mm A' : 'MMM D [at] h:mm A')
}

function compareByRecency(firstTimestamp: string | null, secondTimestamp: string | null): number {
    if (!firstTimestamp || !secondTimestamp) {
        return firstTimestamp === secondTimestamp ? 0 : firstTimestamp ? -1 : 1
    }
    return dayjs(secondTimestamp).valueOf() - dayjs(firstTimestamp).valueOf()
}

function isRecentlySystemPaused(config: SignalScoutConfig, evaluatedAt: Date): boolean {
    return Boolean(
        config.status === 'paused_by_system' &&
        config.status_changed_at &&
        dayjs(config.status_changed_at).isAfter(dayjs(evaluatedAt).subtract(SCOUT_ROSTER_WINDOW_HOURS, 'hours'))
    )
}

/** A setting's value as the config-change event carries it, with free text the team wrote reduced to its shape. */
function scoutConfigSettingForCapture(setting: string, value: unknown): unknown {
    // A pre-check query can name values from the team's own data, so only whether it is set is sent.
    if (setting === 'precheck_query') {
        return Boolean(value)
    }
    // Message routes hold the conditions the team wrote and who they message, so only how many is sent.
    if (setting === 'output_destinations' && value && typeof value === 'object' && 'messages' in value) {
        const { messages, ...rest } = value as { messages?: unknown[] }
        return { ...rest, message_route_count: messages?.length ?? 0 }
    }
    return value
}

/**
 * One `Scout config changed` per field the request carried. A schedule switch patches both
 * `run_interval_minutes` and `run_cron_schedule` at once, and collapsing those into a single event
 * would make the `setting` breakdown misreport which control the user actually moved.
 */
function captureScoutConfigUpdates(
    config: SignalScoutConfig | undefined,
    updates: SignalScoutConfigUpdate,
    success: boolean
): void {
    for (const [setting, newValue] of Object.entries(updates)) {
        const oldValue = config ? (config as unknown as Record<string, unknown>)[setting] : null
        captureScoutConfigChanged({
            skillName: config?.skill_name ?? '',
            scoutOrigin: config?.scout_origin ?? null,
            setting,
            oldValue: scoutConfigSettingForCapture(setting, oldValue),
            newValue: scoutConfigSettingForCapture(setting, newValue),
            success,
        })
    }
    if ('allowed_mcp_tools' in updates || 'tool_preset' in updates) {
        captureScoutToolsSaveResult({
            skillName: config?.skill_name ?? '',
            allTools: !updates.tool_preset && updates.allowed_mcp_tools === null,
            toolPreset: updates.tool_preset ?? null,
            toolCount: updates.allowed_mcp_tools?.length ?? null,
            success,
        })
    }
}

/**
 * Folds a later update into a queued one. A tool selection and `write_scopes` must never travel in
 * one request, because the API rejects that pair, so the later of the two replaces the earlier.
 */
export function mergeQueuedScoutConfigUpdates(
    queued: SignalScoutConfigUpdate | undefined,
    next: SignalScoutConfigUpdate
): SignalScoutConfigUpdate {
    const merged = { ...queued, ...next }
    if ('write_scopes' in next) {
        delete merged.allowed_mcp_tools
        delete merged.tool_preset
    }
    if ('allowed_mcp_tools' in next || 'tool_preset' in next) {
        delete merged.write_scopes
        if (!('tool_preset' in next)) {
            delete merged.tool_preset
        }
        if (!('allowed_mcp_tools' in next)) {
            delete merged.allowed_mcp_tools
        }
    }
    return merged
}

// A stop interrupts the agent and tears the sandbox down before the run turns terminal, so the page
// polls that one scout's runs until it does. Past the bound, the 60s fleet poll takes over.
const STOP_POLL_INTERVAL_MS = 5_000
const STOP_POLL_TIMEOUT_MS = 5 * 60_000

// Fleet runs are refetched on a slow cadence so "running now" / recent emissions
// stay live without hammering the capped runs endpoint (desktop: 60s).
const RUNS_REFETCH_INTERVAL_MS = 60_000
// The findings feed's fixed lookback: the runs endpoint caps each page at 100 rows newest-first, so
// covering the whole window means walking back page-by-page via a `date_to` cursor (the oldest run's
// `started_at`, as the backend documents). MAX_RUNS_PAGES bounds the walk so a pathologically busy
// fleet can't spin forever — hitting it flags the window truncated. Per-scout stats don't pay this:
// `loadScoutRuns` gets each scout's last N runs from one ranked query.
const RUNS_PAGE_LIMIT = 100
const MAX_RUNS_PAGES = 15
// Orders the fleet runs read and the single-scout runs read, which both write `scoutRuns`.
function nextRunsRequestSeq(cache: Record<string, any>): number {
    cache.runsRequestSeq = (cache.runsRequestSeq ?? 0) + 1
    return cache.runsRequestSeq
}

function byNewestCreated(a: SignalScoutRunSummary, b: SignalScoutRunSummary): number {
    return (b.created_at ?? '').localeCompare(a.created_at ?? '')
}

// Roster filter state also lives in the URL so a filtered view survives a refresh and is shareable.
// The search param is written on this debounce, so typing does not rewrite the URL per keystroke.
const ROSTER_SEARCH_DEBOUNCE_MS = 600

interface RosterFilterState {
    scoutSearch: string
    scoutEnabledFilter: ScoutEnabledFilter
    selectedScoutTags: string[]
    selectedScoutOwner: string | null
}

// Merge the roster filters into `base`, writing only params that differ from the default so the bare
// `/inbox/scouts` URL stays clean.
function rosterFilterSearchParams(base: Record<string, any>, filters: RosterFilterState): Record<string, any> {
    const params = { ...base }
    const search = filters.scoutSearch.trim()
    if (search) {
        params.scoutSearch = search
    } else {
        delete params.scoutSearch
    }
    if (filters.scoutEnabledFilter !== 'all') {
        params.scoutEnabled = filters.scoutEnabledFilter
    } else {
        delete params.scoutEnabled
    }
    if (filters.selectedScoutTags.length > 0) {
        params.scoutTags = filters.selectedScoutTags.join(',')
    } else {
        delete params.scoutTags
    }
    if (filters.selectedScoutOwner) {
        params.scoutOwner = filters.selectedScoutOwner
    } else {
        delete params.scoutOwner
    }
    return params
}

// kea-router parses `?scoutSearch=123` into a number and `?scoutSearch=true` into a boolean, so a
// string-only check would drop searches and tags that a person can type. Read a scalar back as the
// text it came from, and reject the array and object forms, which no roster param ever takes.
function readTextParam(value: unknown): string {
    if (typeof value === 'string') {
        return value
    }
    if (typeof value === 'number' || typeof value === 'boolean') {
        return String(value)
    }
    return ''
}

function parseRosterFilterSearchParams(searchParams: Record<string, any>): RosterFilterState {
    const tags = readTextParam(searchParams.scoutTags)
    return {
        scoutSearch: readTextParam(searchParams.scoutSearch),
        scoutEnabledFilter:
            searchParams.scoutEnabled === 'enabled' || searchParams.scoutEnabled === 'disabled'
                ? searchParams.scoutEnabled
                : 'all',
        selectedScoutTags: tags ? tags.split(',').filter(Boolean) : [],
        selectedScoutOwner: readTextParam(searchParams.scoutOwner) || null,
    }
}

// The URL mirrors what the tag and owner controls show, and those controls only list tags and owners
// the fleet still uses. Until the configs load there is nothing to check a selection against, so the
// raw selection stands and a shared link keeps what it carried.
function rosterFilterUrlState(values: scoutFleetLogicValues): RosterFilterState {
    const unresolvedFleet = values.scoutConfigs === null
    return {
        scoutSearch: values.scoutSearch,
        scoutEnabledFilter: values.scoutEnabledFilter,
        selectedScoutTags: unresolvedFleet ? values.selectedScoutTags : values.activeScoutTags,
        selectedScoutOwner: unresolvedFleet ? values.selectedScoutOwner : values.activeScoutOwner,
    }
}

function sameTags(a: string[], b: string[]): boolean {
    return a.length === b.length && a.every((tag, index) => tag === b[index])
}

/** What the publisher fills in. The scout's own settings are read from its config, not typed. */
export interface PublishScoutOptions {
    expected_skill_id: string
    expected_version: number
    expected_category: string
    display_name?: string
    tags?: string[]
    author_handle?: string
}

/**
 * The settings a published scout travels with, so it lands in another project on the same cadence
 * rather than as instructions somebody has to reschedule by hand. Deliberately not the whole config:
 * `network_access`, `model` and `mcp_gateway_server_ids` reach into this project's data and
 * services, and the catalog refuses them.
 */
function shareableScoutConfig(config: SignalScoutConfig): CommunitySkillScoutConfigApi {
    return {
        ...(config.run_cron_schedule
            ? { run_cron_schedule: config.run_cron_schedule }
            : { run_interval_minutes: config.run_interval_minutes }),
        emit: config.emit,
        ...(config.tags?.length ? { tags: config.tags } : {}),
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
/** What the person typed to open an authoring chat on, and the template it started from. */
export interface ScoutChatRequest {
    userPrompt: string
    templateId: string | null
    /** The Slack source and channels picked in the Slack channel scout form, for a chat that drafts a Slack scout. */
    slackChannels?: SlackScoutChatApi
    /** Where the chat was started. Defaults to the fleet list. */
    surface?: ScoutSurface
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scoutFleetLogicValues {
    dataProcessingAccepted: boolean // aiConsentLogic
    dataProcessingApprovalDisabledReason: string | null // aiConsentLogic
    activeScoutOwner: string | null
    activeScoutTags: string[]
    aiConsentDisabledReason: string | null
    customScoutCount: number
    deletingScoutIds: string[]
    emittedFindingsSummary: {
        authoredReportCount: number
        count: number
        editedReportCount: number
        latestAt: string | null
        runCount: number
        scoutCount: number
    }
    enabledCount: number
    fleetFindingsSummary: FleetFindingsSummaryApi | null
    fleetFindingsSummaryLoadedOnce: boolean
    fleetFindingsSummaryLoading: boolean
    fleetSummary: FleetSummary | null
    isStaff: boolean
    lastRunAt: string | null
    manualRunScoutIds: string[]
    pauseAttentionCounts: {
        pausingSoon: number
        recentlyPaused: number
    }
    publishingScoutIds: string[]
    rollups: Map<string, ScoutRollup>
    rosterEvaluatedAt: number
    rosterGroupCounts: Record<ScoutGroupKey, number>
    rosterScouts: ScoutRosterRow[]
    rosterScoutsBeforeSearch: ScoutRosterRow[]
    runNoteDrafts: Record<string, string>
    runNotePopoverConfigId: string | null
    runningChatType: ScoutChatType | null
    runsWindow: {
        complete: boolean
        runs: SignalScoutRunSummary[]
    }
    runsWindowLoadedOnce: boolean
    runsWindowLoading: boolean
    scoutBannerMessage: string | null
    scoutChatDisabledReason: string | null
    scoutChatRefusal: ScoutChatRefusal | null
    scoutConfigs: SignalScoutConfig[] | null
    scoutConfigsLoading: boolean
    scoutEnabledFilter: ScoutEnabledFilter
    scoutFleetSyncOutcome: ScoutFleetSyncOutcome
    scoutFleetSyncRequested: boolean
    scoutFleetSyncSurface: SignalsScoutConfigSyncSurface
    scoutFleetSynced: boolean
    scoutMetadata: ScoutMetadataApi | null
    scoutMetadataLoading: boolean
    scoutNamesBySkill: Record<string, string>
    scoutOwnerOptions: ScoutOwnerOption[]
    scoutRosterSort: ScoutRosterSort
    scoutRuns: SignalScoutRunSummary[]
    scoutRunsCoverFleet: boolean
    scoutRunsLoadedOnce: boolean
    scoutRunsLoading: boolean
    scoutSearch: string
    scoutTagOptions: ScoutTagOption[]
    selectedScoutOwner: string | null
    selectedScoutTags: string[]
    stoppingScoutRuns: Record<string, string | null>
    updatingScoutIds: string[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scoutFleetLogicActions {
    deleteScout: (
        configId: string,
        surface?: ScoutSurface,
        entryPoint?: ScoutDeleteEntryPoint | null
    ) => {
        configId: string
        entryPoint: ScoutDeleteEntryPoint | null
        surface: ScoutSurface
    }
    deleteScoutFinished: (configId: string) => {
        configId: string
    }
    hydrateRosterFilters: (
        search: string,
        filter: ScoutEnabledFilter,
        tags: string[],
        owner: string | null
    ) => {
        filter: ScoutEnabledFilter
        owner: string | null
        search: string
        tags: string[]
    }
    loadFleetFindingsSummary: () => any
    loadFleetFindingsSummaryFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadFleetFindingsSummarySuccess: (
        fleetFindingsSummary: FleetFindingsSummaryApi | null,
        payload?: any
    ) => {
        fleetFindingsSummary: FleetFindingsSummaryApi | null
        payload?: any
    }
    loadRunsWindow: (_: void) => void
    loadRunsWindowFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadRunsWindowSuccess: (
        runsWindow: {
            complete: boolean
            runs: SignalScoutRunSummary[]
        },
        payload?: void
    ) => {
        runsWindow: {
            complete: boolean
            runs: SignalScoutRunSummary[]
        }
        payload?: void
    }
    loadScoutConfigs: (_: void) => void
    loadScoutConfigsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutConfigsSuccess: (
        scoutConfigs: SignalScoutConfigApi[] | null,
        payload?: void
    ) => {
        scoutConfigs: SignalScoutConfigApi[] | null
        payload?: void
    }
    loadScoutMetadata: () => any
    loadScoutMetadataFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutMetadataSuccess: (
        scoutMetadata: ScoutMetadataApi | null,
        payload?: any
    ) => {
        scoutMetadata: ScoutMetadataApi | null
        payload?: any
    }
    loadScoutRuns: (_: void) => void
    loadScoutRunsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutRunsForSkill: (skillName: string) => string
    loadScoutRunsForSkillFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutRunsForSkillSuccess: (
        scoutRuns: SignalScoutRunSummary[],
        payload?: string
    ) => {
        scoutRuns: SignalScoutRunSummary[]
        payload?: string
    }
    loadScoutRunsSuccess: (
        scoutRuns: SignalScoutRunSummary[],
        payload?: void
    ) => {
        scoutRuns: SignalScoutRunSummary[]
        payload?: void
    }
    materializeScoutFleet: (surface?: SignalsScoutConfigSyncSurface) => {
        surface: SignalsScoutConfigSyncSurface
    }
    patchScoutConfigLocally: (
        configId: string,
        updates: Partial<SignalScoutConfig> | SignalScoutConfigUpdate
    ) => {
        configId: string
        updates: Partial<SignalScoutConfigApi> | PatchedSignalScoutConfigUpdateApi
    }
    publishScoutToCommunity: (
        configId: string,
        options: PublishScoutOptions
    ) => {
        configId: string
        options: PublishScoutOptions
    }
    publishScoutToCommunityFinished: (configId: string) => {
        configId: string
    }
    removeScoutConfigLocally: (configId: string) => {
        configId: string
    }
    runScoutNow: (
        configId: string,
        note?: string
    ) => {
        configId: string
        note: string | undefined
    }
    runScoutNowFinished: (configId: string) => {
        configId: string
    }
    runScoutNowSucceeded: (
        configId: string,
        hasNote: boolean
    ) => {
        configId: string
        hasNote: boolean
    }
    setRosterEvaluatedAt: (evaluatedAt: number) => {
        evaluatedAt: number
    }
    setRunNoteDraft: (
        configId: string,
        note: string
    ) => {
        configId: string
        note: string
    }
    setRunNotePopoverConfigId: (configId: string | null) => {
        configId: string | null
    }
    setScoutChatRefusal: (refusal: ScoutChatRefusal | null) => {
        refusal: ScoutChatRefusal | null
    }
    setScoutEnabledFilter: (filter: ScoutEnabledFilter) => {
        filter: ScoutEnabledFilter
    }
    setScoutFleetSyncOutcome: (outcome: ScoutFleetSyncOutcome) => {
        outcome: ScoutFleetSyncOutcome
    }
    setScoutOwnerFilter: (owner: string | null) => {
        owner: string | null
    }
    setScoutRosterSort: (sort: ScoutRosterSort) => {
        sort: ScoutRosterSort
    }
    setScoutSearch: (search: string) => {
        search: string
    }
    setScoutTagFilter: (tags: string[]) => {
        tags: string[]
    }
    settleStoppedRuns: () => {
        value: true
    }
    startRunsPolling: () => {
        value: true
    }
    startScoutChatTask: (
        chatType: ScoutChatType,
        taskLabel: string,
        suggestionId?: string,
        request?: ScoutChatRequest
    ) => {
        chatType: ScoutChatType
        request: ScoutChatRequest | undefined
        suggestionId: string | undefined
        taskLabel: string
    }
    startScoutChatTaskFailure: () => {
        value: true
    }
    startScoutChatTaskSuccess: () => {
        value: true
    }
    stopRunsPolling: () => {
        value: true
    }
    stopScoutRun: (configId: string) => {
        configId: string
    }
    stopScoutRunAccepted: (
        configId: string,
        runId: string
    ) => {
        configId: string
        runId: string
    }
    stopScoutRunFinished: (configId: string) => {
        configId: string
    }
    syncScoutFleet: (_: void) => void
    syncScoutFleetFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    syncScoutFleetSuccess: (
        scoutConfigs: SignalScoutConfigApi[] | null,
        payload?: void
    ) => {
        scoutConfigs: SignalScoutConfigApi[] | null
        payload?: void
    }
    updateScoutConfig: (
        configId: string,
        updates: SignalScoutConfigUpdate
    ) => {
        configId: string
        updates: PatchedSignalScoutConfigUpdateApi
    }
    updateScoutConfigFinished: (configId: string) => {
        configId: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scoutFleetLogicMeta {
    sharedListeners: {
        syncScoutFleetIfOwed: (
            payload: any,
            breakpoint: BreakPointFunction,
            action: {
                type: string
                payload: any
            },
            previousState: any
        ) => void | Promise<void>
    }
    __keaTypeGenInternalSelectorTypes: {
        aiConsentDisabledReason: (
            dataProcessingAccepted: boolean,
            dataProcessingApprovalDisabledReason: string | null
        ) => string | null
        scoutChatDisabledReason: (
            aiConsentDisabledReason: string | null,
            scoutChatRefusal: ScoutChatRefusal | null
        ) => string | null
        scoutNamesBySkill: (scoutConfigs: SignalScoutConfigApi[] | null) => Record<string, string>
        rollups: (scoutRuns: SignalScoutRunSummary[]) => Map<string, ScoutRollup>
        scoutRunsCoverFleet: (scoutConfigs: SignalScoutConfigApi[] | null) => boolean
        isStaff: (user: UserType | null) => boolean
        fleetSummary: (
            scoutConfigs: SignalScoutConfigApi[] | null,
            rollups: Map<string, ScoutRollup>
        ) => FleetSummary | null
        scoutBannerMessage: (scoutMetadata: ScoutMetadataApi | null) => string | null
        enabledCount: (scoutConfigs: SignalScoutConfigApi[] | null) => number
        lastRunAt: (scoutConfigs: SignalScoutConfigApi[] | null) => string | null
        scoutTagOptions: (scoutConfigs: SignalScoutConfigApi[] | null) => ScoutTagOption[]
        activeScoutTags: (selectedScoutTags: string[], scoutTagOptions: ScoutTagOption[]) => string[]
        scoutOwnerOptions: (scoutConfigs: SignalScoutConfigApi[] | null) => ScoutOwnerOption[]
        activeScoutOwner: (selectedScoutOwner: string | null, scoutOwnerOptions: ScoutOwnerOption[]) => string | null
        rosterScoutsBeforeSearch: (
            scoutConfigs: SignalScoutConfigApi[] | null,
            rollups: Map<string, ScoutRollup>,
            rosterEvaluatedAt: number,
            activeScoutTags: string[],
            activeScoutOwner: string | null,
            scoutEnabledFilter: ScoutEnabledFilter,
            scoutRosterSort: ScoutRosterSort
        ) => ScoutRosterRow[]
        rosterScouts: (rosterScoutsBeforeSearch: ScoutRosterRow[], scoutSearch: string) => ScoutRosterRow[]
        rosterGroupCounts: (
            scoutConfigs: SignalScoutConfigApi[] | null,
            rollups: Map<string, ScoutRollup>,
            rosterEvaluatedAt: number
        ) => Record<ScoutGroupKey, number>
        pauseAttentionCounts: (
            scoutConfigs: SignalScoutConfigApi[] | null,
            rosterEvaluatedAt: number
        ) => {
            pausingSoon: number
            recentlyPaused: number
        }
        emittedFindingsSummary: (fleetFindingsSummary: FleetFindingsSummaryApi | null) => {
            authoredReportCount: number
            count: number
            editedReportCount: number
            latestAt: string | null
            runCount: number
            scoutCount: number
        }
        customScoutCount: (scoutConfigs: SignalScoutConfigApi[] | null) => number
    }
}

export type scoutFleetLogicType = MakeLogicType<
    scoutFleetLogicValues,
    scoutFleetLogicActions,
    Record<string, any>,
    scoutFleetLogicMeta
>

/**
 * Cloud port of desktop's scouts fleet hooks (`useScoutConfigs`, `useScoutRuns`,
 * `useScoutConfigMutations`, `useScoutChatTask`). Owns:
 * - loaders for scout configs + the recent runs window
 * - optimistic config mutations (enable/disable, live/dry-run, cadence)
 * - the runs-window rollups + fleet summary selectors
 * - "Make a scout" / fleet-overview / recent-signals chat task-kickoffs
 */
export const scoutFleetLogic = kea<scoutFleetLogicType>([
    path(['scenes', 'inbox', 'logics', 'scoutFleetLogic']),

    connect({
        values: [aiConsentLogic, ['dataProcessingAccepted', 'dataProcessingApprovalDisabledReason']],
    }),

    actions({
        // Fired when the roster opens. The listener decides whether a sync is still owed, so the
        // caller never has to know whether one already ran.
        materializeScoutFleet: (surface: SignalsScoutConfigSyncSurface = 'roster') => ({ surface }),
        updateScoutConfig: (configId: string, updates: SignalScoutConfigUpdate) => ({ configId, updates }),
        updateScoutConfigFinished: (configId: string) => ({ configId }),
        // A full server config doubles as a local patch when reconciling optimistic edits.
        patchScoutConfigLocally: (configId: string, updates: SignalScoutConfigUpdate | Partial<SignalScoutConfig>) => ({
            configId,
            updates,
        }),
        deleteScout: (
            configId: string,
            surface: ScoutSurface = 'fleet_list',
            entryPoint: ScoutDeleteEntryPoint | null = null
        ) => ({ configId, surface, entryPoint }),
        deleteScoutFinished: (configId: string) => ({ configId }),
        removeScoutConfigLocally: (configId: string) => ({ configId }),
        setScoutTagFilter: (tags: string[]) => ({ tags }),
        setScoutSearch: (search: string) => ({ search }),
        setRosterEvaluatedAt: (evaluatedAt: number) => ({ evaluatedAt }),
        setScoutEnabledFilter: (filter: ScoutEnabledFilter) => ({ filter }),
        setScoutOwnerFilter: (owner: string | null) => ({ owner }),
        setScoutRosterSort: (sort: ScoutRosterSort) => ({ sort }),
        // Bulk-applies the roster filters from the URL. Kept out of `actionToUrl` so hydrating from a
        // link does not echo the same URL back as a fresh history entry.
        hydrateRosterFilters: (search: string, filter: ScoutEnabledFilter, tags: string[], owner: string | null) => ({
            search,
            filter,
            tags,
            owner,
        }),
        runScoutNow: (configId: string, note?: string) => ({ configId, note }),
        runScoutNowFinished: (configId: string) => ({ configId }),
        runScoutNowSucceeded: (configId: string, hasNote: boolean) => ({ configId, hasNote }),
        // Both runs reads land here, so a stop settles on whichever poll sees the run finish.
        settleStoppedRuns: true,
        stopScoutRun: (configId: string) => ({ configId }),
        stopScoutRunAccepted: (configId: string, runId: string) => ({ configId, runId }),
        stopScoutRunFinished: (configId: string) => ({ configId }),
        setRunNoteDraft: (configId: string, note: string) => ({ configId, note }),
        setRunNotePopoverConfigId: (configId: string | null) => ({ configId }),
        publishScoutToCommunity: (configId: string, options: PublishScoutOptions) => ({ configId, options }),
        publishScoutToCommunityFinished: (configId: string) => ({ configId }),
        // Started/stopped by the fleet-list component so the always-mounted setup widget
        // (which only reads configs) doesn't trigger the paginated runs-window polling.
        startRunsPolling: true,
        stopRunsPolling: true,
        startScoutChatTask: (
            chatType: ScoutChatType,
            taskLabel: string,
            suggestionId?: string,
            request?: ScoutChatRequest
        ) => ({
            chatType,
            taskLabel,
            suggestionId,
            request,
        }),
        startScoutChatTaskSuccess: true,
        startScoutChatTaskFailure: true,
        setScoutChatRefusal: (refusal: ScoutChatRefusal | null) => ({ refusal }),
        setScoutFleetSyncOutcome: (outcome: ScoutFleetSyncOutcome) => ({ outcome }),
    }),

    loaders(({ actions, values, cache }) => ({
        scoutConfigs: [
            null as SignalScoutConfig[] | null,
            {
                loadScoutConfigs: async (_: void, breakpoint) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return null
                    }
                    try {
                        const configs = await signalsScoutConfigList(String(teamId))
                        // The breakpoint must run before the `values` read below. The roster mounts from
                        // short-lived components, so the logic can unmount while this request is in
                        // flight. The reducer branch is then gone from the store, and the read throws.
                        breakpoint()
                        // The 60s poll refetches all configs every cycle. Reconcile against the previous
                        // list so an unchanged fleet keeps the same references — otherwise the whole
                        // roster re-renders on every poll even when nothing changed.
                        return reconcileById(
                            values.scoutConfigs ?? [],
                            configs.filter((config) => values.isStaff || config.skill_name !== FIRST_REPORT_SCOUT_NAME),
                            (config) => config.id
                        )
                    } catch (error) {
                        // A stale project id left in the URL by a project switch, or a member without
                        // access, are expected — degrade to the same null the no-team guard returns
                        // instead of reporting them. Anything else, notably a 5xx, still throws so a
                        // real backend failure keeps reaching error tracking.
                        if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
                            return null
                        }
                        throw error
                    }
                },
                // Materializing the fleet is what fills an empty roster: the endpoint seeds the
                // canonical `signals-scout-*` skills, registers a config for every scout missing
                // one, retires the ones no longer shipped, and answers with the whole fleet. A
                // project the Temporal coordinator never reached would otherwise show no scouts at
                // all, and one seeded before a scout shipped would never pick that scout up.
                // Answering with the fleet means the roster fills from this call alone.
                syncScoutFleet: async (_: void, breakpoint) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return values.scoutConfigs
                    }
                    try {
                        const configs = await signalsScoutConfigSync(String(teamId), {
                            surface: values.scoutFleetSyncSurface,
                        })
                        // Same unmount race as `loadScoutConfigs`: break before reading `values`.
                        breakpoint()
                        actions.setScoutFleetSyncOutcome('synced')
                        return reconcileById(
                            values.scoutConfigs ?? [],
                            configs.filter((config) => values.isStaff || config.skill_name !== FIRST_REPORT_SCOUT_NAME),
                            (config) => config.id
                        )
                    } catch (error) {
                        // Materializing is a write, so a member without write access gets a 403 —
                        // as does a stale project id (404). Keep whatever the list read returned
                        // rather than blanking the roster. Anything else, notably a 5xx, still
                        // throws so a real backend failure reaches error tracking.
                        if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
                            // Record which refusal it was. Both leave the roster on whatever the
                            // list read returned, so the `Scout fleet viewed` that follows would
                            // otherwise be indistinguishable from a project with no scouts.
                            actions.setScoutFleetSyncOutcome(error.status === 403 ? 'skipped_permission' : 'not_found')
                            return values.scoutConfigs
                        }
                        throw error
                    }
                },
            },
        ],
        // Cheap fleet-wide output tally for the "Scout findings" callout — one backend query over
        // runs that produced output (findings or report-channel activity), so the callout no longer
        // waits on the full paginated runs-window walk (which could take ~10s and was the reason the
        // callout appeared long after the modal opened).
        // Feeds the announcement banner: an operator-set notice on the `signals-scout` flag payload
        // (rollout, run-limit changes) that has to reach the roster without a frontend deploy.
        scoutMetadata: [
            null as ScoutMetadataApi | null,
            {
                loadScoutMetadata: async () => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return null
                    }
                    try {
                        return await signalsScoutMetadataGet(String(teamId))
                    } catch {
                        // Only the optional banner reads this, so a blip degrades to no banner.
                        return null
                    }
                },
            },
        ],
        fleetFindingsSummary: [
            null as FleetFindingsSummaryApi | null,
            {
                loadFleetFindingsSummary: async () => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return null
                    }
                    return await signalsScoutRunsFindingsSummary(String(teamId), {
                        window_hours: SCOUT_ROSTER_WINDOW_HOURS,
                    })
                },
            },
        ],
        // Each scout's most recent runs — what every per-scout stat (rollups, run history, fleet
        // success/emit rate) is computed over. One ranked query, so no page walk and no truncation:
        // the response is bounded by the fleet size, not by how often the fleet runs.
        scoutRuns: [
            [] as SignalScoutRunSummary[],
            {
                loadScoutRuns: async (_: void, breakpoint) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return values.scoutRuns
                    }
                    const requestSeq = nextRunsRequestSeq(cache)
                    const runs = await signalsScoutRunsRecentPerScout(String(teamId), {
                        per_scout_limit: SCOUT_RUNS_PER_SCOUT,
                    })
                    breakpoint()
                    const fleetSkills = new Set(runs.map((run) => run.skill_name))
                    cache.lastFleetRuns = { seq: requestSeq, skills: fleetSkills }
                    // A scout page's own read wins over this response when it started later, or when
                    // this response could not probe that scout at all. Otherwise a slow fleet read
                    // would put back older runs, or drop a history the fleet read never saw.
                    const scopedRunsSeq: Record<string, number> = cache.scopedRunsSeq ?? {}
                    const keptSkills = new Set(
                        Object.entries(scopedRunsSeq)
                            .filter(
                                ([skillName, scopedSeq]) =>
                                    scopedSeq > requestSeq ||
                                    (!values.scoutRunsCoverFleet && !fleetSkills.has(skillName))
                            )
                            .map(([skillName]) => skillName)
                    )
                    const nextRuns =
                        keptSkills.size === 0
                            ? runs
                            : [
                                  ...runs.filter((run) => !keptSkills.has(run.skill_name)),
                                  ...values.scoutRuns.filter((run) => keptSkills.has(run.skill_name)),
                              ].sort(byNewestCreated)
                    // Reuse prior references for unchanged runs so the 60s poll doesn't churn every
                    // run's identity and needlessly re-render the memoized run/emission rows. Live
                    // (running/queued) runs are never reused: their rows show a wall-clock duration
                    // that must keep advancing with each poll.
                    return reconcileById(
                        values.scoutRuns,
                        nextRuns.filter((run) => values.isStaff || run.skill_name !== FIRST_REPORT_SCOUT_NAME),
                        (run) => run.run_id,
                        isSettledRun
                    )
                },
                // One scout's runs, merged over that scout's slice of the window. A scout page loads
                // this first, so it does not wait on the probes of every other scout in the fleet.
                loadScoutRunsForSkill: async (skillName: string, breakpoint) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return values.scoutRuns
                    }
                    const requestSeq = nextRunsRequestSeq(cache)
                    cache.scopedRunsSeq = { ...cache.scopedRunsSeq, [skillName]: requestSeq }
                    const runs = await signalsScoutRunsRecentPerScout(String(teamId), {
                        per_scout_limit: SCOUT_RUNS_PER_SCOUT,
                        skill_name: skillName,
                    })
                    breakpoint()
                    // A fleet read that started later already put newer runs for this scout in place.
                    const lastFleetRuns: { seq: number; skills: Set<string> } | undefined = cache.lastFleetRuns
                    if (lastFleetRuns && lastFleetRuns.seq > requestSeq && lastFleetRuns.skills.has(skillName)) {
                        return values.scoutRuns
                    }
                    const merged = [...values.scoutRuns.filter((run) => run.skill_name !== skillName), ...runs].sort(
                        byNewestCreated
                    )
                    return reconcileById(values.scoutRuns, merged, (run) => run.run_id, isSettledRun)
                },
            },
        ],
        runsWindow: [
            { runs: [] as SignalScoutRunSummary[], complete: true } as {
                runs: SignalScoutRunSummary[]
                complete: boolean
            },
            {
                loadRunsWindow: async (_: void, breakpoint) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        return values.runsWindow
                    }
                    // Walk the full window newest→oldest, paginating via a `date_to` cursor so
                    // every scout shows its real run history (not just the fleet-wide newest 100).
                    const windowStart = dayjs().subtract(SCOUT_RUNS_WINDOW_HOURS, 'hours').toISOString()
                    const seen = new Set<string>()
                    const runs: SignalScoutRunSummary[] = []
                    let cursor: string | undefined
                    let complete = false

                    for (let page = 0; page < MAX_RUNS_PAGES; page++) {
                        const pageRuns = await signalsScoutRunsList(String(teamId), {
                            limit: RUNS_PAGE_LIMIT,
                            date_from: windowStart,
                            date_to: cursor,
                        })
                        breakpoint()
                        for (const run of pageRuns) {
                            // `date_to` is exclusive, so a boundary row can reappear on the next
                            // page — dedupe by run_id to be safe.
                            if (
                                !seen.has(run.run_id) &&
                                (values.isStaff || run.skill_name !== FIRST_REPORT_SCOUT_NAME)
                            ) {
                                seen.add(run.run_id)
                                runs.push(run)
                            }
                        }
                        // A short page means we reached the start of the window — nothing older left.
                        if (pageRuns.length < RUNS_PAGE_LIMIT) {
                            complete = true
                            break
                        }
                        // Cursor on `created_at` — the exact field the endpoint filters/orders on, so
                        // the walk can't skip runs (`started_at` is the TaskRun's time and can differ).
                        const oldest = pageRuns[pageRuns.length - 1]
                        // No usable cursor, or the cursor can't advance (a full page of identical
                        // timestamps): stop, but the page was full so the window is NOT complete.
                        if (!oldest.created_at || oldest.created_at === cursor) {
                            break
                        }
                        cursor = oldest.created_at
                    }

                    // Reuse prior references for unchanged runs so the 60s poll doesn't churn every
                    // run's identity and needlessly re-render the memoized run/emission rows. Live
                    // (running/queued) runs are never reused: their rows show a wall-clock duration
                    // that must keep advancing with each poll.
                    return {
                        runs: reconcileById(values.runsWindow.runs, runs, (run) => run.run_id, isSettledRun),
                        complete,
                    }
                },
            },
        ],
    })),

    reducers({
        // Tracks which CTA's chat-task kickoff is mid-flight, keyed by its chat type, so only the
        // pressed chip spins (the others merely disable). A shared boolean spun all three at once.
        runningChatType: [
            null as ScoutChatType | null,
            {
                startScoutChatTask: (_, { chatType }) => chatType,
                startScoutChatTaskSuccess: () => null,
                startScoutChatTaskFailure: () => null,
            },
        ],
        scoutChatRefusal: [
            null as ScoutChatRefusal | null,
            {
                setScoutChatRefusal: (_, { refusal }) => refusal,
            },
        ],
        // The enabled, tag, owner, and sort choices persist like the report list's filters, so a new
        // visit opens the roster as the user left it. Search does not persist, the same as the report list.
        selectedScoutTags: [
            [] as string[],
            { persist: true },
            {
                setScoutTagFilter: (_, { tags }) => tags,
                hydrateRosterFilters: (_, { tags }) => tags,
            },
        ],
        scoutSearch: [
            '',
            {
                setScoutSearch: (_, { search }) => search,
                hydrateRosterFilters: (_, { search }) => search,
            },
        ],
        scoutEnabledFilter: [
            'all' as ScoutEnabledFilter,
            { persist: true },
            {
                setScoutEnabledFilter: (_, { filter }) => filter,
                hydrateRosterFilters: (_, { filter }) => filter,
            },
        ],
        selectedScoutOwner: [
            null as string | null,
            { persist: true },
            {
                setScoutOwnerFilter: (_, { owner }) => owner,
                hydrateRosterFilters: (_, { owner }) => owner,
            },
        ],
        scoutRosterSort: [
            'name' as ScoutRosterSort,
            { persist: true },
            {
                setScoutRosterSort: (_, { sort }) => sort,
            },
        ],
        rosterEvaluatedAt: [
            0,
            {
                setRosterEvaluatedAt: (_, { evaluatedAt }) => evaluatedAt,
            },
        ],
        scoutConfigs: [
            null as SignalScoutConfig[] | null,
            {
                // Optimistic patch; the listener reconciles against the server response.
                patchScoutConfigLocally: (state, { configId, updates }) =>
                    state?.map((config) => (config.id === configId ? { ...config, ...updates } : config)) ?? state,
                // Drop a deleted row from the list once the backend confirms removal.
                removeScoutConfigLocally: (state, { configId }) =>
                    state?.filter((config) => config.id !== configId) ?? state,
            },
        ],
        // Set when the roster opens. Without it the retry on `loadScoutConfigsSuccess` would fire a
        // materialization for the always-mounted setup widget too, POSTing on every page load from
        // people who never opened the Scouts tab.
        scoutFleetSyncRequested: [
            false,
            {
                materializeScoutFleet: () => true,
            },
        ],
        scoutFleetSyncSurface: [
            'roster' as SignalsScoutConfigSyncSurface,
            { materializeScoutFleet: (_, { surface }) => surface },
        ],
        // Flips true once the fleet materialization settles, either way. It does double duty: the
        // listener reads it so one roster session syncs at most once, and the roster reads it to
        // tell "the fleet is still being materialized" from "this project genuinely has no scouts",
        // so nobody is shown an empty state over a fleet that is seconds from arriving. Set on
        // failure too — a roster that can never sync has to reach its empty state rather than
        // sit under a skeleton forever.
        scoutFleetSynced: [
            false,
            {
                syncScoutFleetSuccess: () => true,
                syncScoutFleetFailure: () => true,
            },
        ],
        // Why the roster looks the way it does, read by `Scout fleet viewed`. The sync loader
        // swallows the refusals it can't act on and answers with the previous list, so only the
        // loader knows which branch it took — hence the explicit set rather than a mapping off
        // success. `syncScoutFleetFailure` covers the branch that rethrows.
        scoutFleetSyncOutcome: [
            'not_attempted' as ScoutFleetSyncOutcome,
            {
                setScoutFleetSyncOutcome: (_, { outcome }) => outcome,
                syncScoutFleetFailure: () => 'failed' as ScoutFleetSyncOutcome,
            },
        ],
        // Scouts with a delete request in flight — drives the delete button's loading/disabled state
        // so a slow request can't be submitted twice from the still-visible row.
        deletingScoutIds: [
            [] as string[],
            {
                deleteScout: (state, { configId }) => (state.includes(configId) ? state : [...state, configId]),
                deleteScoutFinished: (state, { configId }) => state.filter((id) => id !== configId),
            },
        ],
        updatingScoutIds: [
            [] as string[],
            {
                updateScoutConfig: (state, { configId }) => (state.includes(configId) ? state : [...state, configId]),
                updateScoutConfigFinished: (state, { configId }) => state.filter((id) => id !== configId),
            },
        ],
        manualRunScoutIds: [
            [] as string[],
            {
                runScoutNow: (state, { configId }) => (state.includes(configId) ? state : [...state, configId]),
                runScoutNowFinished: (state, { configId }) => state.filter((id) => id !== configId),
            },
        ],
        // Config id to the run being stopped. Null while the stop request is in flight.
        stoppingScoutRuns: [
            {} as Record<string, string | null>,
            {
                stopScoutRun: (state, { configId }) => ({ ...state, [configId]: state[configId] ?? null }),
                stopScoutRunAccepted: (state, { configId, runId }) => ({ ...state, [configId]: runId }),
                stopScoutRunFinished: (state, { configId }) => {
                    const { [configId]: _, ...rest } = state
                    return rest
                },
            },
        ],
        // A failed run keeps its note, so the person can retry without typing it again.
        runNoteDrafts: [
            {} as Record<string, string>,
            {
                setRunNoteDraft: (state, { configId, note }) => ({ ...state, [configId]: note }),
                runScoutNowSucceeded: (state, { configId, hasNote }) => {
                    if (!hasNote) {
                        return state
                    }
                    const { [configId]: _, ...rest } = state
                    return rest
                },
            },
        ],
        runNotePopoverConfigId: [
            null as string | null,
            {
                setRunNotePopoverConfigId: (_, { configId }) => configId,
                runScoutNowSucceeded: (state, { hasNote }) => (hasNote ? null : state),
            },
        ],
        publishingScoutIds: [
            [] as string[],
            {
                publishScoutToCommunity: (state, { configId }) =>
                    state.includes(configId) ? state : [...state, configId],
                publishScoutToCommunityFinished: (state, { configId }) => state.filter((id) => id !== configId),
            },
        ],
        // Flips true the first time the runs window loads *successfully* and stays true across the
        // 60s polls. Consumers (e.g. the scout detail Signals section) use it to tell "not loaded
        // yet" from "loaded, genuinely empty" without flickering a skeleton on polls. Deliberately
        // NOT set on failure: a failed first load must keep showing loading (the poll retries),
        // not latch and let a consumer render a false "no signals" empty state over no data.
        runsWindowLoadedOnce: [
            false,
            {
                loadRunsWindowSuccess: () => true,
            },
        ],
        // Same "loaded once, never on failure" contract as `runsWindowLoadedOnce`, for the per-scout
        // surfaces: it's what lets the scout detail sections tell "not loaded yet" from "loaded,
        // genuinely empty" without flashing a skeleton on every poll.
        scoutRunsLoadedOnce: [
            false,
            {
                loadScoutRunsSuccess: () => true,
            },
        ],
        // Flips true once the cheap findings summary lands, so the callout can tell "not loaded yet"
        // from "loaded, genuinely zero" without the full runs window. Like `runsWindowLoadedOnce`,
        // deliberately NOT set on failure: a failed load keeps the callout hidden, not falsely empty.
        fleetFindingsSummaryLoadedOnce: [
            false,
            {
                loadFleetFindingsSummarySuccess: () => true,
            },
        ],
    }),

    selectors({
        aiConsentDisabledReason: [
            (s) => [s.dataProcessingAccepted, s.dataProcessingApprovalDisabledReason],
            (dataProcessingAccepted: boolean, dataProcessingApprovalDisabledReason: string | null): string | null =>
                aiConsentDisabledReason(dataProcessingAccepted, dataProcessingApprovalDisabledReason),
        ],
        // Every scout chat entry point shares the daily cap and the team's usage limits, so one
        // refusal disables them all.
        scoutChatDisabledReason: [
            (s) => [s.aiConsentDisabledReason, s.scoutChatRefusal],
            (aiConsentDisabledReason: string | null, scoutChatRefusal: ScoutChatRefusal | null): string | null =>
                aiConsentDisabledReason ?? scoutChatRefusal?.reason ?? null,
        ],
        // For surfaces that hold only a skill name, such as a report's scout or a signal's source.
        scoutNamesBySkill: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): Record<string, string> => scoutNamesBySkill(scoutConfigs),
        ],
        rollups: [
            (s) => [s.scoutRuns],
            (scoutRuns: SignalScoutRunSummary[]): Map<string, ScoutRollup> => computeScoutRollups(scoutRuns),
        ],
        // Whether `scoutRuns` speaks for the whole fleet. The endpoint probes a bounded number of
        // scouts, so past that bound an empty rollup means "not read", not "never ran" - and a
        // surface that cannot tell the two apart reports lost history as a scout that never worked.
        scoutRunsCoverFleet: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): boolean => runResponseCoversFleet(scoutConfigs?.length ?? 0),
        ],
        isStaff: [
            () => [userLogic.selectors.user],
            (user: null | import('~/types').UserType): boolean => user?.is_staff ?? false,
        ],
        fleetSummary: [
            (s) => [s.scoutConfigs, s.rollups],
            (scoutConfigs: SignalScoutConfig[] | null, rollups: Map<string, ScoutRollup>): FleetSummary | null =>
                scoutConfigs ? computeFleetSummary(scoutConfigs, rollups) : null,
        ],
        scoutBannerMessage: [
            (s) => [s.scoutMetadata],
            (scoutMetadata: ScoutMetadataApi | null): string | null => scoutMetadata?.banner_message ?? null,
        ],
        enabledCount: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): number =>
                scoutConfigs?.filter((config) => config.enabled).length ?? 0,
        ],
        lastRunAt: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): string | null => {
                let latest: string | null = null
                for (const config of scoutConfigs ?? []) {
                    if (config.last_run_at && (!latest || config.last_run_at > latest)) {
                        latest = config.last_run_at
                    }
                }
                return latest
            },
        ],
        scoutTagOptions: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): ScoutTagOption[] => listScoutTagOptions(scoutConfigs ?? []),
        ],
        activeScoutTags: [
            (s) => [s.selectedScoutTags, s.scoutTagOptions],
            (selectedScoutTags: string[], scoutTagOptions: ScoutTagOption[]): string[] =>
                selectedScoutTags.filter((tag) => scoutTagOptions.some((option) => option.tag === tag)),
        ],
        scoutOwnerOptions: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): ScoutOwnerOption[] => listScoutOwnerOptions(scoutConfigs ?? []),
        ],
        // Same rule as `activeScoutTags`: a selection the control no longer offers stops narrowing the
        // roster, so handing a scout over leaves a visibly unfiltered list rather than an empty one.
        activeScoutOwner: [
            (s) => [s.selectedScoutOwner, s.scoutOwnerOptions],
            (selectedScoutOwner: string | null, scoutOwnerOptions: ScoutOwnerOption[]): string | null =>
                scoutOwnerOptions.some((option) => option.uuid === selectedScoutOwner) ? selectedScoutOwner : null,
        ],
        /**
         * The roster as one sorted list, each row tagged with its lifecycle group and narrowed by
         * every piece of the roster's chrome except search: the tag, owner, and on/off filters.
         * `rosterEvaluatedAt` advances only when time changes a lifecycle group, so settled polls keep
         * this selector's output stable.
         * Search sits in `rosterScouts` on top of this, so a keystroke only re-runs a name match:
         * the sort does not run again, and every row that still matches keeps its object identity.
         */
        rosterScoutsBeforeSearch: [
            (s) => [
                s.scoutConfigs,
                s.rollups,
                s.rosterEvaluatedAt,
                s.activeScoutTags,
                s.activeScoutOwner,
                s.scoutEnabledFilter,
                s.scoutRosterSort,
            ],
            (
                scoutConfigs: SignalScoutConfig[] | null,
                rollups: Map<string, ScoutRollup>,
                rosterEvaluatedAt: number,
                activeScoutTags: string[],
                activeScoutOwner: string | null,
                scoutEnabledFilter: ScoutEnabledFilter,
                scoutRosterSort: ScoutRosterSort
            ): ScoutRosterRow[] => {
                const now = new Date(rosterEvaluatedAt)
                const rows = [...(scoutConfigs ?? [])]
                    .filter((config) => configMatchesScoutTags(config, activeScoutTags))
                    .filter((config) => configMatchesScoutOwner(config, activeScoutOwner))
                    .filter(
                        (config) =>
                            scoutEnabledFilter === 'all' || config.enabled === (scoutEnabledFilter === 'enabled')
                    )
                    .sort(compareScoutsByName)
                    .map((config) => ({ config, group: scoutGroup(config, rollups.get(config.skill_name), now) }))
                // Both re-sorts are stable: rows are already A to Z, so equal keys keep their name order.
                if (scoutRosterSort === 'status') {
                    rows.sort((a, b) => SCOUT_GROUP_ORDER.indexOf(a.group) - SCOUT_GROUP_ORDER.indexOf(b.group))
                } else if (scoutRosterSort !== 'name') {
                    const timestampOf = SCOUT_RECENCY_TIMESTAMPS[scoutRosterSort]
                    rows.sort((a, b) => compareByRecency(timestampOf(a.config), timestampOf(b.config)))
                }
                return rows
            },
        ],
        /**
         * The roster the list renders: the filtered rows narrowed by the search box.
         * Search matches the name on the card and nothing else. A scout whose `skill_name` or
         * description holds the query, while its card reads something different, is not a match. A
         * returned card whose name misses the query reads as a broken search.
         */
        rosterScouts: [
            (s) => [s.rosterScoutsBeforeSearch, s.scoutSearch],
            (rosterScoutsBeforeSearch: ScoutRosterRow[], scoutSearch: string): ScoutRosterRow[] => {
                const query = scoutSearch.trim().toLowerCase()
                if (!query) {
                    return rosterScoutsBeforeSearch
                }
                return rosterScoutsBeforeSearch.filter((row) =>
                    scoutDisplayName(row.config).toLowerCase().includes(query)
                )
            },
        ],
        /**
         * Group sizes over the whole fleet, unnarrowed by search — the roster stats state how many
         * scouts need a decision, and that number must not move as you type into the search box.
         */
        rosterGroupCounts: [
            (s) => [s.scoutConfigs, s.rollups, s.rosterEvaluatedAt],
            (
                scoutConfigs: SignalScoutConfig[] | null,
                rollups: Map<string, ScoutRollup>,
                rosterEvaluatedAt: number
            ): Record<ScoutGroupKey, number> => {
                const now = new Date(rosterEvaluatedAt)
                const counts: Record<ScoutGroupKey, number> = {
                    needs_you: 0,
                    working: 0,
                    watching: 0,
                    dry_run: 0,
                    settling_in: 0,
                    off: 0,
                }
                for (const config of scoutConfigs ?? []) {
                    counts[scoutGroup(config, rollups.get(config.skill_name), now)] += 1
                }
                return counts
            },
        ],
        /**
         * The two scheduler states the stats call out separately: a warned scout still runs and can
         * be kept, a system-paused one has stopped and needs turning back on. Whole fleet,
         * unnarrowed by search, for the same reason as `rosterGroupCounts`.
         */
        pauseAttentionCounts: [
            (s) => [s.scoutConfigs, s.rosterEvaluatedAt],
            (
                scoutConfigs: SignalScoutConfig[] | null,
                rosterEvaluatedAt: number
            ): { pausingSoon: number; recentlyPaused: number } => {
                let pausingSoon = 0
                let recentlyPaused = 0
                const evaluatedAt = new Date(rosterEvaluatedAt)
                for (const config of scoutConfigs ?? []) {
                    if (config.status === 'pending_pause' && config.pause_reason === 'ignored') {
                        pausingSoon += 1
                    } else if (isRecentlySystemPaused(config, evaluatedAt)) {
                        recentlyPaused += 1
                    }
                }
                return { pausingSoon, recentlyPaused }
            },
        ],
        // Fleet-wide output tally for the "Scout findings" callout, read from the cheap backend
        // summary rather than the paginated runs window. Covers both emit channels — legacy findings
        // and reports authored/edited via the report channel — over the same capped set the findings
        // page renders (most recent 120 output runs in the window), so the callout can't
        // over-advertise. Zeroed until the summary loads.
        emittedFindingsSummary: [
            (s) => [s.fleetFindingsSummary],
            (
                fleetFindingsSummary: FleetFindingsSummaryApi | null
            ): {
                count: number
                scoutCount: number
                authoredReportCount: number
                editedReportCount: number
                runCount: number
                latestAt: string | null
            } => ({
                count: fleetFindingsSummary?.count ?? 0,
                scoutCount: fleetFindingsSummary?.scout_count ?? 0,
                authoredReportCount: fleetFindingsSummary?.authored_report_count ?? 0,
                editedReportCount: fleetFindingsSummary?.edited_report_count ?? 0,
                runCount: fleetFindingsSummary?.run_count ?? 0,
                latestAt: fleetFindingsSummary?.latest_at ?? null,
            }),
        ],
        customScoutCount: [
            (s) => [s.scoutConfigs],
            (scoutConfigs: SignalScoutConfig[] | null): number =>
                scoutConfigs?.filter((config) => config.scout_origin === 'custom').length ?? 0,
        ],
    }),

    sharedListeners(({ actions, values }) => ({
        // Materialize the fleet once the roster has asked for it and nothing is reading configs.
        // Once per roster session is the whole debounce: the canonical fleet only changes on a
        // deploy, and a scout the person creates lands in the roster on its own, so re-running the
        // reconcile every time they flip back to the tab buys nothing.
        syncScoutFleetIfOwed: () => {
            if (!values.scoutFleetSyncRequested || values.scoutFleetSynced || values.scoutConfigsLoading) {
                return
            }
            actions.syncScoutFleet()
        },
    })),

    listeners(({ actions, values, cache, sharedListeners }) => ({
        loadScoutRunsForSkillSuccess: () => {
            actions.settleStoppedRuns()
        },
        loadScoutRunsSuccess: () => {
            actions.settleStoppedRuns()
            const spendLogic = selfDrivingSpendLogic({ teamId: teamLogic.values.currentTeamId ?? 0 })
            if (spendLogic.isMounted()) {
                spendLogic.actions.loadOverview()
            }
            const evaluatedAt = new Date(values.rosterEvaluatedAt)
            const now = new Date()
            const groupChanged = (values.scoutConfigs ?? []).some((config) => {
                const rollup = values.rollups.get(config.skill_name)
                return scoutGroup(config, rollup, evaluatedAt) !== scoutGroup(config, rollup, now)
            })
            const pauseRecencyChanged = (values.scoutConfigs ?? []).some(
                (config) => isRecentlySystemPaused(config, evaluatedAt) !== isRecentlySystemPaused(config, now)
            )
            if (groupChanged || pauseRecencyChanged) {
                actions.setRosterEvaluatedAt(now.valueOf())
            }
        },
        setScoutTagFilter: ({ tags }) => {
            captureScoutAction({
                actionType: 'filter_tags',
                surface: 'fleet_list',
                extra: {
                    tags,
                    filter_match_count: tags.length
                        ? (values.scoutConfigs ?? []).filter((config) => configMatchesScoutTags(config, tags)).length
                        : undefined,
                },
            })
        },
        setScoutEnabledFilter: ({ filter }) => {
            captureScoutAction({
                actionType: 'filter_enabled',
                surface: 'fleet_list',
                // `filter_match_count`: rows still shown after every filter.
                extra: { filter, filter_match_count: values.rosterScouts.length },
            })
        },
        setScoutRosterSort: ({ sort }) => {
            captureScoutAction({
                actionType: 'sort_roster',
                surface: 'fleet_list',
                extra: { sort, filter_match_count: values.rosterScouts.length },
            })
        },
        // The owner's identity stays out of the payload: which teammate was picked answers no product
        // question, and whether the filter is used at all does.
        setScoutOwnerFilter: ({ owner }) => {
            captureScoutAction({
                actionType: 'filter_owner',
                surface: 'fleet_list',
                extra: { filter: owner ? 'owner' : 'all', filter_match_count: values.rosterScouts.length },
            })
        },
        // Debounced so a burst of keystrokes settles once, on pause. The URL is rewritten through
        // `replace`, so Back does not step through every partial query. Analytics ride the same pause:
        // a typed query reports once, clearing reports nothing. The event payload carries only the
        // length, not the term. That is no longer a privacy boundary: the term is in the URL, so
        // `$current_url` carries it on this event and on every later one from the same page.
        setScoutSearch: async ({ search }, breakpoint) => {
            const searchedPathname = router.values.location.pathname
            await breakpoint(ROSTER_SEARCH_DEBOUNCE_MS)
            // Hydrating from the URL replaces the search without aborting this breakpoint, so the
            // typed query can be stale by now. Drop it: the hydrated search owns the URL, and
            // reporting the abandoned query here would pair its length with the new match count.
            if (values.scoutSearch !== search) {
                return
            }
            // The logic stays mounted across a master-detail navigation, so the breakpoint does not
            // abort on a same-scene route change. Only write the roster filter if the user is still on
            // the route they searched from — otherwise the delayed write lands a roster param on a
            // route it does not own (e.g. an open scout's detail URL).
            if (router.values.location.pathname === searchedPathname) {
                router.actions.replace(
                    router.values.location.pathname,
                    rosterFilterSearchParams(router.values.searchParams, rosterFilterUrlState(values)),
                    router.values.hashParams
                )
            }
            const query = search.trim()
            if (!query) {
                return
            }
            captureScoutAction({
                actionType: 'search_scouts',
                surface: 'fleet_list',
                extra: { search_length: query.length, filter_match_count: values.rosterScouts.length },
            })
        },
        runScoutNow: async ({ configId, note }) => {
            const teamId = teamLogic.values.currentTeamId
            if (!teamId) {
                actions.runScoutNowFinished(configId)
                return
            }
            const config = values.scoutConfigs?.find((candidate) => candidate.id === configId)
            const trimmedNote = note?.trim()
            try {
                await signalsScoutConfigRun(String(teamId), configId, trimmedNote ? { note: trimmedNote } : undefined)
                captureScoutAction({
                    actionType: 'run_now',
                    surface: 'scout_detail',
                    skillName: config?.skill_name ?? null,
                    extra: { has_note: !!trimmedNote },
                })
                actions.runScoutNowSucceeded(configId, !!trimmedNote)
                lemonToast.success('Run started. It shows up in this scout’s runs when it finishes.')
                // The run row appears on the next poll; pull once now so the page reacts immediately.
                if (config) {
                    actions.loadScoutRunsForSkill(config.skill_name)
                } else {
                    actions.loadScoutRuns()
                }
            } catch (error: any) {
                // The endpoint refuses deliberately in several ordinary cases — already running,
                // over the daily budget — so the backend's own message is the useful one.
                lemonToast.error(error?.detail || error?.message || 'Could not start a run')
                // A scout that reached its spend limit since the page loaded is refused with a 429, so
                // reload the configs for the page to show the limit and disable Run now.
                if (error?.status === 429) {
                    actions.loadScoutConfigs()
                }
            } finally {
                actions.runScoutNowFinished(configId)
            }
        },
        stopScoutRun: async ({ configId }) => {
            const teamId = teamLogic.values.currentTeamId
            const config = values.scoutConfigs?.find((candidate) => candidate.id === configId)
            if (!teamId || !config) {
                actions.stopScoutRunFinished(configId)
                return
            }
            const captureStop = (outcome: string): void =>
                captureScoutAction({
                    actionType: 'stop_run',
                    surface: 'scout_detail',
                    skillName: config.skill_name,
                    extra: { outcome },
                })
            try {
                const run = await signalsScoutConfigStop(String(teamId), configId)
                const status = normalizeRunStatus(run.status)
                if (status === 'running' || status === 'queued') {
                    captureStop('stopping')
                    actions.stopScoutRunAccepted(configId, run.run_id)
                    cache.disposables.add(() => {
                        const startedAt = Date.now()
                        const interval = setInterval(() => {
                            if (Date.now() - startedAt > STOP_POLL_TIMEOUT_MS) {
                                actions.stopScoutRunFinished(configId)
                                lemonToast.info('The run is still stopping. Check its status again in a few minutes.')
                                return
                            }
                            actions.loadScoutRunsForSkill(config.skill_name)
                        }, STOP_POLL_INTERVAL_MS)
                        return () => clearInterval(interval)
                    }, `stopPoll:${configId}`)
                } else {
                    // A run that had not started yet is cancelled before the response returns.
                    const stopped = run.status === 'cancelled'
                    captureStop(stopped ? 'stopped' : 'already_finished')
                    actions.stopScoutRunFinished(configId)
                    if (stopped) {
                        lemonToast.success('Run stopped. You can start a new run now.')
                    } else {
                        lemonToast.info('This run already finished.')
                    }
                }
                actions.loadScoutRunsForSkill(config.skill_name)
            } catch (error: any) {
                actions.stopScoutRunFinished(configId)
                if (error?.status === 404) {
                    // The run finished between the last poll and the click.
                    captureStop('already_finished')
                    lemonToast.info('This run already finished.')
                    actions.loadScoutRunsForSkill(config.skill_name)
                    return
                }
                captureStop('error')
                lemonToast.error(error?.detail || error?.message || 'Could not stop the run. Try again.')
            }
        },
        stopScoutRunFinished: ({ configId }) => {
            cache.disposables.dispose(`stopPoll:${configId}`)
        },
        settleStoppedRuns: () => {
            for (const [configId, runId] of Object.entries(values.stoppingScoutRuns)) {
                // oxlint-disable-next-line react-doctor/js-index-maps
                const run = runId ? values.scoutRuns.find((candidate) => candidate.run_id === runId) : undefined
                if (run && isSettledRun(run)) {
                    actions.stopScoutRunFinished(configId)
                    lemonToast.success('Run stopped. You can start a new run now.')
                }
            }
        },
        // Publishing goes through the skills endpoint because that owns the community repo. It reads
        // the scout's cadence, emit posture and tags off its config, so the published scout carries
        // the settings the person publishing it can already see here.
        publishScoutToCommunity: async ({ configId, options }) => {
            const teamId = teamLogic.values.currentProjectId
            const config = values.scoutConfigs?.find((candidate) => candidate.id === configId)
            if (!teamId || !config) {
                actions.publishScoutToCommunityFinished(configId)
                return
            }
            try {
                const result = await llmSkillsNamePublishCommunityCreate(String(teamId), config.skill_name, {
                    ...options,
                    tags: options.tags ?? config.tags,
                    scout_config: shareableScoutConfig(config),
                })
                lemonToast.success('Opened a community pull request. A maintainer will review it.', {
                    button: { label: 'View PR', action: () => window.open(result.pr_url, '_blank', 'noopener') },
                })
            } catch (error: any) {
                lemonToast.error(
                    error?.status === 503
                        ? 'Publishing to the community is not available on this instance yet.'
                        : error?.detail || error?.message || 'Could not publish this scout'
                )
            } finally {
                actions.publishScoutToCommunityFinished(configId)
            }
        },
        updateScoutConfig: async ({ configId, updates }) => {
            const inFlight: Set<string> = (cache.updatingScoutIds ??= new Set())
            const pendingUpdates: Map<string, SignalScoutConfigUpdate> = (cache.pendingScoutConfigUpdates ??= new Map())

            if (inFlight.has(configId)) {
                actions.patchScoutConfigLocally(configId, updates)
                pendingUpdates.set(configId, mergeQueuedScoutConfigUpdates(pendingUpdates.get(configId), updates))
                return
            }

            const teamId = teamLogic.values.currentTeamId
            if (!teamId) {
                actions.updateScoutConfigFinished(configId)
                return
            }

            let confirmedConfig = values.scoutConfigs?.find((config) => config.id === configId)
            let updatesToSend: SignalScoutConfigUpdate | undefined = updates
            let queuedUpdatesAfterFailure: SignalScoutConfigUpdate | undefined
            inFlight.add(configId)
            actions.patchScoutConfigLocally(configId, updates)

            try {
                while (updatesToSend) {
                    const previousCronSchedule = confirmedConfig?.run_cron_schedule
                    const previousConfig = confirmedConfig
                    const updated = await signalsScoutConfigUpdate(String(teamId), configId, updatesToSend)
                    captureScoutConfigUpdates(previousConfig, updatesToSend, true)
                    confirmedConfig = updated

                    if (updatesToSend.run_cron_schedule === null && previousCronSchedule) {
                        lemonToast.info('Scheduled run time cleared. The scout is back on its rolling interval.')
                    }

                    const queuedUpdates = pendingUpdates.get(configId)
                    if (!queuedUpdates) {
                        actions.patchScoutConfigLocally(configId, updated)
                        updatesToSend = undefined
                        continue
                    }

                    pendingUpdates.delete(configId)
                    // Keep queued optimistic changes visible while their follow-up request runs.
                    actions.patchScoutConfigLocally(configId, { ...updated, ...queuedUpdates })
                    updatesToSend = queuedUpdates
                }
            } catch (error: any) {
                queuedUpdatesAfterFailure = pendingUpdates.get(configId)
                if (updatesToSend) {
                    captureScoutConfigUpdates(confirmedConfig, updatesToSend, false)
                }
                if (confirmedConfig) {
                    actions.patchScoutConfigLocally(configId, confirmedConfig)
                }
                lemonToast.error(error?.detail || error?.message || 'Failed to update scout config')
            } finally {
                inFlight.delete(configId)
                pendingUpdates.delete(configId)
                actions.updateScoutConfigFinished(configId)
                if (queuedUpdatesAfterFailure) {
                    actions.updateScoutConfig(configId, queuedUpdatesAfterFailure)
                }
            }
        },
        deleteScout: async ({ configId, surface, entryPoint }) => {
            // The reducer above already flags this id, but that value is reactive (for the button)
            // and can't tell a fresh submit from a duplicate. The cache Set is the non-reactive guard:
            // a second submit while the first is in flight bails before issuing another request.
            const inFlight: Set<string> = (cache.deletingScoutIds ??= new Set())
            if (inFlight.has(configId)) {
                return
            }
            inFlight.add(configId)
            try {
                const config = values.scoutConfigs?.find((c) => c.id === configId)
                if (!config) {
                    return
                }
                const displayName = scoutDisplayName(config)
                // Scout skills are seeded under the canonical (parent/root) team, and the coordinator's
                // `register_missing_configs` only scans skill rows there — so archive against the canonical
                // project id, not the raw child-environment team id. Archiving the child team would 404 (the
                // skill lives on the parent), get swallowed as "already archived" below, and leave a live
                // skill the coordinator re-seeds. `currentProjectId` mirrors the backend `_canonical_team_id`
                // (parent_team_id or team_id); it's '@current' until the team loads, which we reject.
                const canonicalProjectId = teamLogic.values.currentProjectId
                try {
                    // Archiving the skill is the permanent off switch: the coordinator won't re-seed a
                    // tombstoned skill or re-create its config. Only custom scouts are deletable — the UI
                    // offers canonical ones disable instead, since a deleted canonical scout can't be re-added.
                    if (config.scout_origin === 'custom') {
                        // A custom scout's config must never be dropped without first archiving its skill —
                        // otherwise the coordinator re-seeds the config and the scout runs again. If the
                        // project can't be resolved to archive, fail here instead of half-deleting (the outer
                        // catch surfaces the error and reloads, leaving the row intact).
                        if (typeof canonicalProjectId !== 'number') {
                            throw new Error('Could not resolve the active project to archive the scout')
                        }
                        try {
                            await llmSkillsNameArchiveCreate(String(canonicalProjectId), config.skill_name)
                        } catch (error: any) {
                            // Already archived (e.g. retrying after a partial failure) — fall through to
                            // clear the leftover config rather than dead-ending on a 404.
                            if (error?.status !== 404) {
                                throw error
                            }
                        }
                    }
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId) {
                        throw new Error('Could not resolve the active project')
                    }
                    await signalsScoutConfigDestroy(String(teamId), configId)
                    // Remove only after the backend confirms — deletion is irreversible, so no optimistic
                    // drop that would have to be re-inserted (and re-sorted) on failure.
                    actions.removeScoutConfigLocally(configId)
                    captureScoutAction({
                        actionType: 'delete_scout',
                        surface,
                        skillName: config.skill_name,
                        extra: { scout_origin: config.scout_origin, success: true, entry_point: entryPoint },
                    })
                    lemonToast.success(`Deleted ${displayName}`)
                    // The scout's own page (and any finding deep link under it) has nothing left to show
                    // once it is gone.
                    const scoutPath = urls.inboxScout(config.skill_name)
                    const { pathname } = router.values.location
                    if (pathname.endsWith(scoutPath) || pathname.includes(`${scoutPath}/`)) {
                        router.actions.push(urls.inbox('scouts'))
                    }
                } catch (error: any) {
                    captureScoutAction({
                        actionType: 'delete_scout',
                        surface,
                        skillName: config.skill_name,
                        extra: { scout_origin: config.scout_origin, success: false, entry_point: entryPoint },
                    })
                    lemonToast.error(error?.detail || error?.message || 'Failed to delete scout')
                    // A partial failure (skill archived but config delete failed) could desync the list
                    // from the backend — reload the truth so the row reflects reality.
                    actions.loadScoutConfigs()
                }
            } finally {
                inFlight.delete(configId)
                actions.deleteScoutFinished(configId)
            }
        },
        startScoutChatTask: async ({ chatType, taskLabel, suggestionId, request }) => {
            // Task-kickoff, mirroring inboxTaskKickoffLogic: start a cloud task from a fixed
            // template, then navigate to it. Not a live chat.
            // The CTAs carry this as a `disabledReason`; this backstops the paths that don't go
            // through a button press, since the endpoint enforces no consent of its own.
            if (values.scoutChatDisabledReason) {
                lemonToast.error(values.scoutChatDisabledReason)
                actions.startScoutChatTaskFailure()
                return
            }
            // `runningChatType` is reactive (for the buttons) and can't tell a fresh submit from a
            // duplicate, so this non-reactive flag is what stops a second press minting a second
            // paid task while the first request is in flight.
            if (cache.chatTaskStarting) {
                return
            }
            cache.chatTaskStarting = true
            const surface = request?.surface ?? 'fleet_list'
            captureScoutChatStarted({
                chatType,
                surface,
                hasUserPrompt: !!request?.userPrompt,
                templateId: request?.templateId ?? null,
            })
            const teamId = teamLogic.values.currentTeamId
            if (!teamId) {
                cache.chatTaskStarting = false
                actions.startScoutChatTaskFailure()
                return
            }
            try {
                // The server owns the prompt template, creates the task repo-less with the
                // reserved signals_chat origin (which exempts it from the Desktop access gate
                // on the task run endpoints) and starts its interactive run in one call.
                const task = await signalsScoutChatTasksCreate(String(teamId), {
                    chat_type: chatType,
                    suggestion_id: suggestionId,
                    user_prompt: request?.userPrompt || undefined,
                    slack_channels: request?.slackChannels,
                })
                actions.startScoutChatTaskSuccess()
                router.actions.push(urls.taskDetail(task.task_id))
            } catch (error: any) {
                const refusal = scoutChatRefusalFromError(error)
                captureScoutChatStartFailed({
                    chatType,
                    surface,
                    status: error?.status ?? null,
                    code: error?.code ?? null,
                    limited: refusal !== null,
                })
                if (refusal) {
                    lemonToast.error(refusal.reason)
                    actions.setScoutChatRefusal(refusal)
                    const { retryAt } = refusal
                    if (retryAt !== null && retryAt - Date.now() <= MAX_TIMEOUT_MS) {
                        cache.disposables.add(() => {
                            const timeout = setTimeout(() => actions.setScoutChatRefusal(null), retryAt - Date.now())
                            return () => clearTimeout(timeout)
                        }, 'scoutChatRetry')
                    }
                } else {
                    lemonToast.error(error?.detail || error?.message || `Failed to start ${taskLabel}`)
                }
                actions.startScoutChatTaskFailure()
            } finally {
                cache.chatTaskStarting = false
            }
        },
        materializeScoutFleet: sharedListeners.syncScoutFleetIfOwed,
        // The roster can open while the first config read is still in flight. Syncing on top of it
        // would let the older read land last and blank the roster again, so the sync waits for the
        // read to settle and starts from here instead.
        loadScoutConfigsSuccess: sharedListeners.syncScoutFleetIfOwed,
        loadScoutConfigsFailure: sharedListeners.syncScoutFleetIfOwed,
        startRunsPolling: () => {
            // Fetch once immediately, then a slow poll keeps "running now" + recent emissions
            // fresh. The keyed disposable is torn down on stopRunsPolling / unmount / tab hide.
            // The cheap findings summary rides the same cadence so the roster headline fills in on
            // its own fast query. The fleet list needs only the per-scout runs; the paginated
            // window is the findings page's own source and is polled there.
            //
            // Reference-counted: the roster stays mounted (hidden) under a scout page, and both
            // subscribe. Without the count the page's unmount would stop the roster's poll.
            cache.runsPollSubscribers = (cache.runsPollSubscribers ?? 0) + 1
            actions.loadScoutRuns()
            actions.loadFleetFindingsSummary()
            if (values.scoutMetadata === null) {
                actions.loadScoutMetadata()
            }
            if (cache.runsPollSubscribers > 1) {
                return
            }
            cache.disposables.add(() => {
                const interval = setInterval(() => {
                    actions.loadScoutRuns()
                    actions.loadFleetFindingsSummary()
                    // The coordinator stamps `last_run_at` on dispatch, and the next-run labels derive from
                    // it, so a page left open across a scheduled run would otherwise read "Due now" forever.
                    actions.loadScoutConfigs()
                }, RUNS_REFETCH_INTERVAL_MS)
                return () => clearInterval(interval)
            }, 'runsPoll')
        },
        stopRunsPolling: () => {
            cache.runsPollSubscribers = Math.max(0, (cache.runsPollSubscribers ?? 0) - 1)
            if (cache.runsPollSubscribers === 0) {
                cache.disposables.dispose('runsPoll')
            }
        },
    })),

    // Enabled, tag, and owner filters push, so Back and Forward step through them. Search is written
    // by its own debounced listener via `replace`, so it is not registered here.
    actionToUrl(({ values }) => {
        const toUrl = (): [string, Record<string, any>, Record<string, any>, { replace: boolean }] => [
            router.values.location.pathname,
            rosterFilterSearchParams(router.values.searchParams, rosterFilterUrlState(values)),
            router.values.hashParams,
            { replace: false },
        ]
        return {
            setScoutEnabledFilter: toUrl,
            setScoutTagFilter: toUrl,
            setScoutOwnerFilter: toUrl,
        }
    }),

    urlToAction(({ actions, values }) => {
        const applyFromUrl = (
            _: unknown,
            searchParams: Record<string, any>,
            __: unknown,
            { method, initial }: { method: 'PUSH' | 'REPLACE' | 'POP'; initial?: boolean }
        ): void => {
            const hasRosterParams =
                'scoutSearch' in searchParams ||
                'scoutEnabled' in searchParams ||
                'scoutTags' in searchParams ||
                'scoutOwner' in searchParams
            if (!hasRosterParams) {
                // Back or Forward onto a bare roster URL asks for the default, unfiltered view: reset
                // the filters and leave the URL bare so a second Back can still reach the entries
                // beneath it. Reflecting the persisted filters back here would undo the navigation.
                // kea-router also reports the location at mount as a POP, flagged `initial`. That is a
                // fresh visit, not a Back, so it keeps the persisted filters.
                if (method === 'POP' && !initial) {
                    if (
                        values.scoutSearch !== '' ||
                        values.scoutEnabledFilter !== 'all' ||
                        values.selectedScoutTags.length > 0 ||
                        values.selectedScoutOwner !== null
                    ) {
                        actions.hydrateRosterFilters('', 'all', [], null)
                    }
                    return
                }
                // Only a fresh navigation reflects the persisted filters back, so the current view
                // is immediately shareable. A replace is not a navigation: a sibling inbox logic
                // replaces the bare URL to restore its own params while a Back is still being
                // handled, and writing the roster filters there would leave the URL filtered after
                // that Back resets the controls.
                if (method !== 'PUSH' && !initial) {
                    return
                }
                const desired = rosterFilterSearchParams({}, rosterFilterUrlState(values))
                if (Object.keys(desired).length > 0) {
                    router.actions.replace(
                        router.values.location.pathname,
                        { ...router.values.searchParams, ...desired },
                        router.values.hashParams
                    )
                }
                return
            }
            // A shared link is authoritative: apply what it carries and reset the rest to defaults.
            // Guarded so plain navigation onto the roster does not re-dispatch an unchanged state.
            // The URL holds the trimmed search, so compare trimmed text. Otherwise the debounced
            // write of "checkout " hydrates the box back to "checkout" while the user still types.
            const parsed = parseRosterFilterSearchParams(searchParams)
            if (
                parsed.scoutSearch.trim() === values.scoutSearch.trim() &&
                parsed.scoutEnabledFilter === values.scoutEnabledFilter &&
                sameTags(parsed.selectedScoutTags, values.selectedScoutTags) &&
                parsed.selectedScoutOwner === values.selectedScoutOwner
            ) {
                return
            }
            actions.hydrateRosterFilters(
                parsed.scoutSearch,
                parsed.scoutEnabledFilter,
                parsed.selectedScoutTags,
                parsed.selectedScoutOwner
            )
        }
        return {
            [urls.inbox('scouts')]: applyFromUrl,
        }
    }),

    events(({ actions }) => ({
        afterMount: () => {
            // Configs are cheap and the always-mounted setup widget needs them. The paginated
            // runs window is loaded + polled only while the fleet list is open (startRunsPolling).
            actions.setRosterEvaluatedAt(Date.now())
            actions.loadScoutConfigs()
        },
    })),
])
