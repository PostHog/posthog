import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { actionToUrl, router, urlToAction } from 'kea-router'

import { lemonToast } from '@posthog/lemon-ui'

import { loadAppMetricsTotals } from 'lib/components/AppMetrics/appMetricsLogic'
import { dayjs } from 'lib/dayjs'
import { buildUserScopedPersistenceConfig } from 'lib/logic/persistence'
import { objectsEqual } from 'lib/utils/objects'
import { projectLogic } from 'scenes/projectLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { TeamPublicType, TeamType } from '~/types'

import {
    hogFlowsBatchJobsList,
    hogFlowsBulkUpdateTagsCreate,
    hogFlowsList,
    hogFlowsSchedulesList,
} from 'products/workflows/frontend/generated/api'
import type {
    HogFlowApi,
    HogFlowBatchJobApi,
    HogFlowScheduleApi,
    PaginatedHogFlowMinimalListApi,
} from 'products/workflows/frontend/generated/api.schemas'

import {
    ManagedBroadcast,
    confirmArchiveBroadcast,
    confirmDeleteBroadcast,
    manageDisabledReason,
    restoreBroadcast,
} from './broadcastLifecycle'

export type BroadcastStatus =
    | 'draft'
    | 'scheduled'
    | 'sending'
    | 'sent'
    | 'partially_failed'
    | 'failed'
    | 'archived'
    | 'unknown'

export type BroadcastRunStatus = Exclude<BroadcastStatus, 'draft' | 'scheduled' | 'archived' | 'unknown'> | 'cancelled'

export interface BroadcastSendCounts {
    sent: number
    notSent: number
}

export interface BroadcastRowDetails {
    latestBatchJob: HogFlowBatchJobApi | null
    totals: Record<string, number> | null
    hasPendingSchedule?: boolean
    batchJobStatuses?: (string | null | undefined)[]
}

export const BROADCASTS_PAGE_SIZE = 30

export type BroadcastsStatusFilter = 'all' | Exclude<BroadcastStatus, 'unknown'>
const BROADCASTS_STATUS_FILTERS: BroadcastsStatusFilter[] = [
    'all',
    'draft',
    'scheduled',
    'sending',
    'sent',
    'partially_failed',
    'failed',
    'archived',
]

export interface BroadcastsFilters {
    search: string
    status: BroadcastsStatusFilter
    createdBy: string | null
    tags: string[]
    page: number
}

const DEFAULT_FILTERS: BroadcastsFilters = { search: '', status: 'all', createdBy: null, tags: [], page: 1 }

const FILTER_URL_PARAMS = ['search', 'status', 'created_by', 'tags', 'page']

type FlowStep = { id?: string; type?: string; config?: Record<string, any> }

export function isBroadcastShaped(actions: FlowStep[] | null | undefined): boolean {
    const steps = actions ?? []
    return (
        steps.some((step) => step.type === 'trigger' && step.config?.type === 'batch') &&
        steps.filter((step) => step.type === 'function_email').length === 1 &&
        steps.every((step) => ['trigger', 'function_email', 'exit'].includes(step.type ?? ''))
    )
}

export function opensAsBroadcast(broadcast: Pick<HogFlowApi, 'origin_product' | 'actions'>): boolean {
    if (broadcast.origin_product === 'broadcasts') {
        return true
    }
    return !broadcast.origin_product && isBroadcastShaped(broadcast.actions as FlowStep[])
}

type FlowEdge = { from?: string; to?: string }

export type BroadcastChannel = 'email' | 'push'

export const BROADCAST_MESSAGE_ACTION_TYPES: Record<BroadcastChannel, string> = {
    email: 'function_email',
    push: 'function_push',
}

const MESSAGE_TYPES = Object.values(BROADCAST_MESSAGE_ACTION_TYPES)

export function getBroadcastChannel(actions: FlowStep[] | null | undefined): BroadcastChannel {
    return (actions ?? []).some((step) => step.type === BROADCAST_MESSAGE_ACTION_TYPES.push) ? 'push' : 'email'
}

export function canEditInWizard(actions: FlowStep[] | null | undefined, edges: FlowEdge[] | null | undefined): boolean {
    const steps = actions ?? []
    const trigger = steps.filter((step) => step.type === 'trigger')
    const message = steps.filter((step) => MESSAGE_TYPES.includes(step.type ?? ''))
    const exit = steps.filter((step) => step.type === 'exit')
    if (steps.length !== 3 || trigger.length !== 1 || message.length !== 1 || exit.length !== 1) {
        return false
    }
    const paths = new Set((edges ?? []).map((edge) => `${edge.from}->${edge.to}`))
    return (
        trigger[0].config?.filters?.audience_type !== 'accounts' &&
        paths.size === 2 &&
        paths.has(`${trigger[0].id}->${message[0].id}`) &&
        paths.has(`${message[0].id}->${exit[0].id}`)
    )
}

export function opensInWizard(broadcast: HogFlowApi): boolean {
    return (
        broadcast.status === 'draft' &&
        !manageDisabledReason(broadcast.user_access_level) &&
        canEditInWizard(broadcast.actions as FlowStep[], broadcast.edges as FlowEdge[])
    )
}

export interface StoppableBroadcast {
    status?: HogFlowApi['status']
    actions?: FlowStep[] | null
    edges?: FlowEdge[] | null
    schedules?: Pick<HogFlowScheduleApi, 'status'>[]
}

export function canMoveToDraft(
    broadcast: StoppableBroadcast | null,
    batchJobs: Pick<HogFlowBatchJobApi, 'status'>[] | null
): boolean {
    const schedules = broadcast?.schedules ?? []
    const neverSent = batchJobs?.length === 0
    return (
        broadcast?.status === 'active' &&
        schedules.length <= 1 &&
        (neverSent || (schedules.length === 1 && schedules[0].status !== 'completed')) &&
        batchJobs !== null &&
        !batchJobs.some((job) => ['waiting', 'queued', 'active'].includes(job.status ?? '')) &&
        canEditInWizard(broadcast.actions, broadcast.edges)
    )
}

const RUN_STATUS: Record<string, BroadcastRunStatus> = {
    waiting: 'sending',
    queued: 'sending',
    active: 'sending',
    completed: 'sent',
    partially_failed: 'partially_failed',
    failed: 'failed',
    cancelled: 'cancelled',
}

export function getRunStatus(jobStatus: string | null | undefined): BroadcastRunStatus {
    return RUN_STATUS[jobStatus ?? 'waiting'] ?? 'failed'
}

export function getSendCounts(
    totals: Record<string, number> | null | undefined,
    channel: BroadcastChannel = 'email'
): BroadcastSendCounts | null {
    if (!totals) {
        return null
    }
    return {
        sent: totals[channel === 'push' ? 'push_sent' : 'email_sent'] ?? 0,
        notSent: totals.failed ?? 0,
    }
}

function toServerStatusFilter(status: BroadcastsStatusFilter): string | undefined {
    if (status === 'all') {
        return undefined
    }
    return status === 'partially_failed' ? 'partially_sent' : status
}

export function getBroadcastStatus(
    broadcast: { status?: string | null; origin_product?: string | null },
    details: BroadcastRowDetails | undefined
): BroadcastStatus {
    if (broadcast.status === 'draft') {
        return 'draft'
    }
    if (broadcast.status === 'archived') {
        return 'archived'
    }
    if (!details) {
        return 'unknown'
    }
    const latestJob = details.latestBatchJob
    if (latestJob) {
        const runStatus = getRunStatus(latestJob.status)
        if (runStatus === 'sending') {
            return runStatus
        }
        if (runStatus === 'sent' || runStatus === 'partially_failed') {
            if (details.hasPendingSchedule === undefined) {
                return 'unknown'
            }
            return details.hasPendingSchedule ? 'scheduled' : runStatus
        }
        return 'failed'
    }
    if (details.hasPendingSchedule === false && broadcast.origin_product === 'broadcasts') {
        return 'failed'
    }
    return 'scheduled'
}

export async function loadRunMetricTotals(job: HogFlowBatchJobApi, timezone: string): Promise<Record<string, number>> {
    const created = dayjs(job.created_at)
    const response = await loadAppMetricsTotals(
        {
            appSource: 'hog_flow',
            appSourceId: job.id,
            breakdownBy: ['metric_name'],
            dateFrom: created.subtract(1, 'hour').toISOString(),
            dateTo: dayjs().add(1, 'hour').toISOString(),
        },
        timezone
    )
    return Object.fromEntries(Object.entries(response).map(([metricName, { total }]) => [metricName, total]))
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastsLogicValues {
    currentProjectId: number | null // projectLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    broadcasts: PaginatedHogFlowMinimalListApi
    broadcastsLoading: boolean
    filters: BroadcastsFilters
    filtersPending: boolean
    hasLoadedBroadcasts: boolean
    listGeneration: number
    loadFailed: boolean
    loadedFilters: BroadcastsFilters | null
    rowDetailsById: Record<string, BroadcastRowDetails>
    savingTagsFor: string | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastsLogicActions {
    archiveBroadcast: (broadcast: ManagedBroadcast) => {
        broadcast: ManagedBroadcast
    }
    broadcastTagsChanged: (
        id: string,
        tags: string[]
    ) => {
        id: string
        tags: string[]
    }
    broadcastTagsSaved: (
        id: string,
        tags: string[] | null
    ) => {
        id: string
        tags: string[] | null
    }
    clearRowDetails: (id: string) => {
        id: string
    }
    deleteBroadcast: (broadcast: ManagedBroadcast) => {
        broadcast: ManagedBroadcast
    }
    fillMissingFilters: () => {
        value: true
    }
    loadBroadcasts: () => {
        value: true
    }
    loadBroadcastsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadBroadcastsSuccess: (
        broadcasts: PaginatedHogFlowMinimalListApi,
        payload?: {
            value: true
        }
    ) => {
        broadcasts: PaginatedHogFlowMinimalListApi
        payload?: {
            value: true
        }
    }
    restoreBroadcast: (broadcast: ManagedBroadcast) => {
        broadcast: ManagedBroadcast
    }
    saveBroadcastTags: (
        id: string,
        tags: string[]
    ) => {
        id: string
        tags: string[]
    }
    setFilters: (filters: Partial<BroadcastsFilters>) => {
        filters: Partial<BroadcastsFilters>
    }
    setFiltersFromUrl: (filters: BroadcastsFilters) => {
        filters: BroadcastsFilters
    }
    setLoadedFilters: (filters: BroadcastsFilters) => {
        filters: BroadcastsFilters
    }
    setRowDetails: (
        id: string,
        details: BroadcastRowDetails
    ) => {
        details: BroadcastRowDetails
        id: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastsLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        filtersPending: (filters: BroadcastsFilters, loadedFilters: BroadcastsFilters | null) => boolean
    }
}

export type broadcastsLogicType = MakeLogicType<
    broadcastsLogicValues,
    broadcastsLogicActions,
    Record<string, any>,
    broadcastsLogicMeta
>

export const broadcastsLogic = kea<broadcastsLogicType>([
    path(['products', 'workflows', 'frontend', 'Broadcasts', 'broadcastsLogic']),
    connect(() => ({
        values: [projectLogic, ['currentProjectId'], teamLogic, ['currentTeam']],
    })),
    actions({
        loadBroadcasts: true,
        setFilters: (filters: Partial<BroadcastsFilters>) => ({ filters }),
        setFiltersFromUrl: (filters: BroadcastsFilters) => ({ filters }),
        fillMissingFilters: true,
        setRowDetails: (id: string, details: BroadcastRowDetails) => ({ id, details }),
        clearRowDetails: (id: string) => ({ id }),
        setLoadedFilters: (filters: BroadcastsFilters) => ({ filters }),
        saveBroadcastTags: (id: string, tags: string[]) => ({ id, tags }),
        broadcastTagsChanged: (id: string, tags: string[]) => ({ id, tags }),
        broadcastTagsSaved: (id: string, tags: string[] | null) => ({ id, tags }),
        archiveBroadcast: (broadcast: ManagedBroadcast) => ({ broadcast }),
        restoreBroadcast: (broadcast: ManagedBroadcast) => ({ broadcast }),
        deleteBroadcast: (broadcast: ManagedBroadcast) => ({ broadcast }),
    }),
    loaders(({ actions, values }) => ({
        broadcasts: [
            { results: [], count: 0 } as PaginatedHogFlowMinimalListApi,
            {
                loadBroadcasts: async (_, breakpoint) => {
                    if (!values.currentProjectId) {
                        return values.broadcasts
                    }
                    const requested = values.filters
                    const response = await hogFlowsList(String(values.currentProjectId), {
                        type: 'broadcast',
                        search: values.filters.search || undefined,
                        broadcast_status: toServerStatusFilter(values.filters.status),
                        created_by: values.filters.createdBy || undefined,
                        tags: values.filters.tags.length ? JSON.stringify(values.filters.tags) : undefined,
                        limit: BROADCASTS_PAGE_SIZE,
                        offset: (values.filters.page - 1) * BROADCASTS_PAGE_SIZE,
                    })
                    breakpoint()
                    actions.setLoadedFilters(requested)
                    return response
                },
            },
        ],
    })),
    reducers(() => ({
        broadcasts: [
            { results: [], count: 0 } as PaginatedHogFlowMinimalListApi,
            {
                broadcastTagsChanged: (state, { id, tags }) => ({
                    ...state,
                    results: (state.results ?? []).map((broadcast) =>
                        broadcast.id === id ? { ...broadcast, tags } : broadcast
                    ),
                }),
                broadcastTagsSaved: (state, { id, tags }) =>
                    tags === null
                        ? state
                        : {
                              ...state,
                              results: (state.results ?? []).map((broadcast) =>
                                  broadcast.id === id ? { ...broadcast, tags } : broadcast
                              ),
                          },
            },
        ],
        savingTagsFor: [
            null as string | null,
            {
                saveBroadcastTags: (_, { id }) => id,
                broadcastTagsSaved: () => null,
            },
        ],
        rowDetailsById: [
            {} as Record<string, BroadcastRowDetails>,
            {
                setRowDetails: (state, { id, details }) => ({ ...state, [id]: details }),
                loadBroadcasts: (state) =>
                    Object.fromEntries(
                        Object.entries(state).map(([id, { batchJobStatuses: _, ...details }]) => [id, details])
                    ),
                clearRowDetails: (state, { id }) => {
                    const { [id]: _, ...rest } = state
                    return rest
                },
            },
        ],
        loadedFilters: [
            null as BroadcastsFilters | null,
            {
                setLoadedFilters: (_, { filters }) => filters,
            },
        ],
        loadFailed: [
            false,
            {
                loadBroadcasts: () => false,
                loadBroadcastsFailure: () => true,
            },
        ],
        listGeneration: [
            0,
            {
                loadBroadcastsSuccess: (state) => state + 1,
            },
        ],
        hasLoadedBroadcasts: [
            false as boolean,
            {
                loadBroadcastsSuccess: () => true,
            },
        ],
        filters: [
            DEFAULT_FILTERS,
            buildUserScopedPersistenceConfig('broadcasts_list_filters__'),
            {
                setFilters: (state, { filters }) => ({ ...state, page: 1, ...filters }),
                setFiltersFromUrl: (_, { filters }) => filters,
                fillMissingFilters: (state) => ({ ...DEFAULT_FILTERS, ...state }),
            },
        ],
    })),
    afterMount(({ actions }) => {
        actions.fillMissingFilters()
    }),
    selectors({
        filtersPending: [
            (s) => [s.filters, s.loadedFilters],
            (filters: BroadcastsFilters, loadedFilters: BroadcastsFilters | null): boolean =>
                !objectsEqual(filters, loadedFilters),
        ],
    }),
    listeners(({ actions, values, cache }) => ({
        archiveBroadcast: ({ broadcast }) => {
            if (values.currentProjectId) {
                confirmArchiveBroadcast(String(values.currentProjectId), broadcast, actions.loadBroadcasts)
            }
        },
        restoreBroadcast: async ({ broadcast }) => {
            if (values.currentProjectId) {
                await restoreBroadcast(String(values.currentProjectId), broadcast, actions.loadBroadcasts)
            }
        },
        deleteBroadcast: ({ broadcast }) => {
            if (values.currentProjectId) {
                confirmDeleteBroadcast(String(values.currentProjectId), broadcast, actions.loadBroadcasts)
            }
        },
        loadBroadcastsSuccess: ({ broadcasts }) => {
            const projectId = values.currentProjectId
            if (!projectId) {
                return
            }
            const lastPage = Math.max(1, Math.ceil(broadcasts.count / BROADCASTS_PAGE_SIZE))
            if (values.filters.page > lastPage) {
                actions.setFilters({ page: lastPage })
                return
            }
            const { disposables } = cache
            const generation = values.listGeneration
            const isCurrent = (): boolean => !disposables.isDisposed && values.listGeneration === generation
            for (const broadcast of broadcasts.results ?? []) {
                void (async () => {
                    let latestBatchJob: HogFlowBatchJobApi | null
                    let batchJobStatuses: (string | null | undefined)[]
                    let hasPendingSchedule: boolean | undefined
                    try {
                        const [batchJobs, schedules] =
                            broadcast.status === 'draft'
                                ? [[] as HogFlowBatchJobApi[], undefined]
                                : await Promise.all([
                                      hogFlowsBatchJobsList(String(projectId), broadcast.id),
                                      hogFlowsSchedulesList(String(projectId), broadcast.id).catch(() => undefined),
                                  ])
                        latestBatchJob = batchJobs[0] ?? null
                        batchJobStatuses = batchJobs.map((job) => job.status)
                        hasPendingSchedule = schedules?.some((schedule) => schedule.status === 'active')
                    } catch {
                        if (isCurrent()) {
                            actions.clearRowDetails(broadcast.id)
                        }
                        return
                    }
                    if (!isCurrent()) {
                        return
                    }
                    actions.setRowDetails(broadcast.id, {
                        latestBatchJob,
                        totals: latestBatchJob ? null : {},
                        hasPendingSchedule,
                        batchJobStatuses,
                    })
                    if (!latestBatchJob) {
                        return
                    }
                    try {
                        const totals = await loadRunMetricTotals(latestBatchJob, values.currentTeam?.timezone ?? 'UTC')
                        if (isCurrent()) {
                            actions.setRowDetails(broadcast.id, {
                                latestBatchJob,
                                totals,
                                hasPendingSchedule,
                                batchJobStatuses,
                            })
                        }
                    } catch {}
                })()
            }
        },
        setFilters: async (_, breakpoint) => {
            await breakpoint(300)
            actions.loadBroadcasts()
        },
        setFiltersFromUrl: () => {
            actions.loadBroadcasts()
        },
        loadBroadcastsFailure: () => {
            lemonToast.error("Couldn't load broadcasts. Refresh the page to try again.")
        },
        saveBroadcastTags: async ({ id, tags }, breakpoint) => {
            const projectId = values.currentProjectId
            if (!projectId) {
                return
            }
            actions.broadcastTagsChanged(id, tags)
            await breakpoint(300)
            try {
                const response = await hogFlowsBulkUpdateTagsCreate(String(projectId), {
                    ids: [id],
                    action: 'set',
                    tags,
                })
                const updated = response.updated[0]
                if (!updated) {
                    throw new Error(response.skipped[0]?.reason ?? "You don't have access to edit this broadcast.")
                }
                actions.broadcastTagsSaved(id, updated.tags)
                if (values.filters.tags.length) {
                    actions.loadBroadcasts()
                }
            } catch (error: any) {
                actions.broadcastTagsSaved(id, null)
                lemonToast.error(`Couldn't save tags: ${error?.detail || error?.message || 'unknown error'}`)
                actions.loadBroadcasts()
            }
        },
    })),
    actionToUrl(({ values }) => ({
        setFilters: () => {
            const { search, status, createdBy, tags, page } = values.filters
            const searchParams = {
                ...router.values.searchParams,
                search: search || undefined,
                status: status !== 'all' ? status : undefined,
                created_by: createdBy || undefined,
                tags: tags.length ? tags : undefined,
                page: page > 1 ? page : undefined,
            }
            return [router.values.location.pathname, searchParams, router.values.hashParams, { replace: true }]
        },
    })),
    urlToAction(({ actions, values }) => ({
        [urls.broadcasts()]: (_, searchParams) => {
            if (!FILTER_URL_PARAMS.some((param) => param in searchParams)) {
                if (!objectsEqual(values.filters, DEFAULT_FILTERS)) {
                    actions.setFilters(values.filters)
                }
                return
            }
            const status = searchParams['status']
            const rawTags = searchParams['tags']
            const parsed: BroadcastsFilters = {
                search: searchParams['search'] ? String(searchParams['search']).slice(0, 200) : '',
                status: BROADCASTS_STATUS_FILTERS.includes(status) ? status : 'all',
                createdBy: searchParams['created_by'] ? String(searchParams['created_by']) : null,
                tags: Array.isArray(rawTags)
                    ? rawTags.map(String)
                    : typeof rawTags === 'string' && rawTags
                      ? [rawTags]
                      : [],
                page: Math.max(1, parseInt(String(searchParams['page'])) || 1),
            }
            if (!objectsEqual(parsed, values.filters)) {
                actions.setFiltersFromUrl(parsed)
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.loadBroadcasts()
    }),
])
