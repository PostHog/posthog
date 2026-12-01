import { DateTime } from 'luxon'
import { Message } from 'node-rdkafka'
import { Pool } from 'pg'
import { Counter, Gauge, Histogram } from 'prom-client'

import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'
import { PendingWakeEntry } from '~/cdp/services/cyclotron-v2/types'
import {
    WaitMatchEvent,
    counterWaitWakeByTriggerEventIgnored,
    matchNotFromTrigger,
} from '~/cdp/services/hogflows/pending-wake'
import {
    StepResume,
    WorkflowStepResumeSchema,
    counterStepResume,
    processStepResumes,
} from '~/cdp/services/hogflows/step-resume.service'
import { parseWorkflowStepDispatchKey } from '~/cdp/utils/workflow-step-dispatch-key'
import {
    KAFKA_CDP_INTERNAL_EVENTS,
    KAFKA_COHORT_MEMBERSHIP_CHANGED,
    KAFKA_EVENTS_JSON,
    KAFKA_PERSON,
    KAFKA_PERSON_DISTINCT_ID,
} from '~/common/config/kafka-topics'
import { KafkaConsumerInterface, START_AT_LATEST, createKafkaConsumer } from '~/common/kafka/consumer'
import { instrumentFn, instrumented } from '~/common/tracing/tracing-utils'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { sanitizeJsonbValue } from '~/common/utils/db/utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'
import { isValidTeamId } from '~/common/utils/team-manager'
import { UUIDT } from '~/common/utils/utils'

import {
    ClickHousePerson,
    ClickHousePersonDistinctId2,
    HealthCheckResult,
    PluginsServerConfig,
    RawClickHouseEvent,
    Team,
} from '../../types'
import { CdpInternalEventSchema } from '../schema'
import { COHORT_MEMBERSHIP_CHANGED_EVENT } from '../services/cohorts/cohort-membership-repository'
import { decodeJobState } from '../services/cyclotron-v2/job-codec'
import { createCyclotronPool } from '../services/cyclotron-v2/pg-pool'
import { MAX_CONVERSION_WINDOW_MINUTES, pinConversionGoal } from '../services/hogflows/conversion-watcher'
import {
    hasEventOrActionTarget,
    matchesWaitUntilCondition,
    runFilterBytecode,
} from '../services/hogflows/hogflow-utils'
import {
    CyclotronPerson,
    HogFlowInvocationContext,
    HogFunctionInvocationGlobals,
    MinimalAppMetric,
    PinnedConversionGoal,
} from '../types'
import {
    convertInternalEventToHogFunctionInvocationGlobals,
    convertToHogFunctionInvocationGlobals,
    getPersonDisplayName,
} from '../utils'
import { BatchCoalescer } from '../utils/batch-coalescer'
import { convertToHogFunctionFilterGlobal, rejectsEventName } from '../utils/hog-function-filtering'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'
import { convertCohortMembershipChangeToGlobals } from './cdp-cohort-membership-trigger.consumer'
import { CohortMembershipChangeSchema, isCohortMembershipControlRecord } from './cdp-cohort-membership.consumer'
import { ParseBatchOptions, parseBatch, readTeamIdHeader, skipIfMalformed } from './message-parsing'
import { counterTeamIdHeaderMismatch, counterTeamIdSource } from './metrics'

const startAtLatest = START_AT_LATEST

const WATCHER_TEAMS_REFRESH_INTERVAL_MS = 5 * 60 * 1000
const WATCHER_TEAMS_REFRESH_RETRY_MS = 30_000
const PINNED_GOAL_CACHE_LAG_MS = 60 * 60 * 1000
const PINNED_GOALS_MAX_READ_AGE_MS = 5 * 60 * 1000
const PINNED_GOALS_WINDOW_MARGIN_MS = 24 * 60 * 60 * 1000
const PINNED_GOALS_CHANGE_WINDOW_MS = 2 * 60 * 1000
const PINNED_GOALS_READ_TIMEOUT_MS = 20_000
const PINNED_GOALS_MAX_PER_TEAM = 500

const counterHogflowMatcherCandidatesEvaluated = new Counter({
    name: 'cdp_hogflow_matcher_candidates_evaluated',
    help: 'Parked hogflow jobs the matcher loaded from cyclotron and evaluated against a batch.',
})

const counterHogflowMatcherJobsWoken = new Counter({
    name: 'cdp_hogflow_matcher_jobs_woken',
    help: 'Parked hogflow jobs the matcher woke because an incoming event matched.',
})

const counterHogflowMatcherConversionsCounted = new Counter({
    name: 'cdp_hogflow_matcher_conversions_counted',
    help: "Conversions counted by claiming a run's watcher row. Deleting the row is the claim, so a run counts at most once however many matching events arrive.",
})

const counterHogflowMatcherPendingWakesRecorded = new Counter({
    name: 'cdp_hogflow_matcher_pending_wakes_recorded_total',
    help: 'Wait wakes recorded on jobs a worker held, so the worker wakes the job when it parks.',
})

const counterHogflowMatcherJobsRekeyedOnMove = new Counter({
    name: 'cdp_hogflow_matcher_jobs_rekeyed_on_distinct_id_move',
    help: 'Parked wait_until_condition jobs re-keyed to the surviving person after a distinct_id was repointed by a merge.',
})

const counterHogflowMatcherFirstMapping = new Counter({
    name: 'cdp_hogflow_matcher_first_mapping_total',
    help: 'distinct_id first mappings processed for parked waits with no person anchor, by outcome.',
    labelNames: ['outcome'],
})

const counterHogflowMatcherWatchersRekeyed = new Counter({
    name: 'cdp_hogflow_matcher_watchers_rekeyed',
    help: 'Conversion watchers repointed onto a merge survivor. Without this they would be addressed to a person no update will ever mention again.',
})

const counterHogflowMatcherConversionEventSkipped = new Counter({
    name: 'cdp_hogflow_matcher_conversion_event_skipped',
    help: 'Conversions counted as a metric but not emitted as $workflows_conversion, because the run had no distinct_id to attribute a capture event to.',
})

const counterHogflowMatcherWatchersSkipped = new Counter({
    name: 'cdp_hogflow_matcher_watchers_skipped',
    help: 'Watcher rows skipped because their pinned goal was missing or unreadable. Each one is a run that can never record a conversion.',
})

const counterHogflowMatcherWatchersEvaluated = new Counter({
    name: 'cdp_hogflow_matcher_watchers_evaluated',
    help: 'Conversion watcher rows loaded and evaluated against a batch.',
})

const gaugeHogflowMatcherTeamsWithWatchers = new Gauge({
    name: 'cdp_hogflow_matcher_teams_with_live_watchers',
    help: 'Teams admitted through the parse gate purely because they still have unexpired conversion watchers.',
})

const gaugeHogflowMatcherPinnedGoalsInUse = new Gauge({
    name: 'cdp_hogflow_matcher_pinned_goals_in_use',
    help: '1 while the goal lookups are gated on fresh conversion goals, 0 otherwise.',
})

const counterHogflowMatcherWatcherEventsSkipped = new Counter({
    name: 'cdp_hogflow_matcher_watcher_events_skipped',
    help: 'Events left out of the conversion_watchers lookup because no conversion goal of their team can match their name.',
})

const counterHogflowMatcherFilterFirstEvents = new Counter({
    name: 'cdp_hogflow_matcher_filter_first_events',
    help: 'Events checked against the workflow filters before a lookup, by whether they pass and are looked up.',
    labelNames: ['lookup', 'result'],
})

const counterHogflowMatcherFilterFirstMissed = new Counter({
    name: 'cdp_hogflow_matcher_filter_first_missed',
    help: 'Wakes or conversions caused by an event that failed the filter check. Must stay at zero before the check skips lookups.',
    labelNames: ['lookup'],
})

const histogramHogflowMatcherFindWatchers = new Histogram({
    name: 'cdp_hogflow_matcher_find_watchers_seconds',
    help: 'Duration of the conversion_watchers lookup.',
    buckets: [0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5],
})

const histogramHogflowMatcherFindParkedJobs = new Histogram({
    name: 'cdp_hogflow_matcher_find_parked_jobs_seconds',
    help: 'Duration of the findParkedJobs cyclotron query.',
    labelNames: ['stream'],
    buckets: [0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5],
})

type WakeSource = 'events' | 'person' | 'internal_events' | 'cohort_membership'

type FilterFirstMode = 'off' | 'shadow' | 'on'

type PinnedGoalEntry = { functionId: string; goal: PinnedConversionGoal; key: string; eventNames: Set<string> | null }

const WATCHER_LOOKUP_SQL = `SELECT id, team_id, function_id, run_id, parent_run_id, distinct_id, person_id, flow_version, goal, created_at, expires_at
    FROM conversion_watchers
    WHERE expires_at > $5
      AND (team_id, distinct_id) IN (SELECT * FROM unnest($1::int[], $2::text[]))
    UNION
    SELECT id, team_id, function_id, run_id, parent_run_id, distinct_id, person_id, flow_version, goal, created_at, expires_at
    FROM conversion_watchers
    WHERE expires_at > $5
      AND (team_id, person_id) IN (SELECT * FROM unnest($3::int[], $4::text[]))`

const PARKED_LOOKUP_SQL = `SELECT id, team_id, function_id, parent_run_id, action_id, distinct_id, person_id, scheduled, status
    FROM cyclotron_jobs
    WHERE ((status = 'available' AND scheduled > $6) OR status = 'running')
      AND function_id = ANY($5::uuid[])
      AND (team_id, distinct_id) IN (SELECT * FROM unnest($1::int[], $2::text[]))
    UNION
    SELECT id, team_id, function_id, parent_run_id, action_id, distinct_id, person_id, scheduled, status
    FROM cyclotron_jobs
    WHERE ((status = 'available' AND scheduled > $6) OR status = 'running')
      AND function_id = ANY($5::uuid[])
      AND (team_id, person_id) IN (SELECT * FROM unnest($3::int[], $4::text[]))`

function shiftPlaceholders(sql: string, by: number): string {
    return sql.replace(/\$(\d+)/g, (_, n) => `$${Number(n) + by}`)
}

const FILTER_FIRST_BUDGET_MS = 50

function callsRandom(bytecode: unknown): boolean {
    return Array.isArray(bytecode) && (bytecode.includes('randomFloat') || bytecode.includes('generateUUIDv4'))
}

function parseFilterFirstMode(
    value: string,
    setting = 'CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST'
): FilterFirstMode {
    if (value === 'off' || value === 'shadow' || value === 'on') {
        return value
    }
    throw new Error(`${setting} must be off, shadow or on, got "${value}"`)
}

export const counterHogflowMatcherEventSkipped = new Counter({
    name: 'cdp_hogflow_matcher_event_skipped',
    help: 'An incoming event was dropped before matching: no identifiers (distinct_id or person_id), an invalid team id, unknown team, a backfilled cohort membership change, or a captured event that uses the reserved cohort membership event name.',
    labelNames: ['reason'],
})

type ParkedCandidate = {
    id: string
    teamId: number
    functionId: string
    parentRunId: string | null
    actionId: string | null
    distinctId: string | null
    personId: string | null
    scheduledAt: number
    status: 'available' | 'running'
}

type PendingWakeWrite = {
    id: string
    wakes: Record<string, Omit<PendingWakeEntry, 'at'>>
}

type PersonDistinctIdMove = {
    teamId: number
    distinctId: string
    newPersonId: string
    version: number
}

const PERSON_INDEPENDENT_FILTER_TYPES = new Set([
    'event',
    'event_metadata',
    'meta',
    'element',
    'feature',
    'session',
    'workflow_variable',
    'group',
])

function conditionNeedsRunGlobals(action: Extract<HogFlowAction, { type: 'wait_until_condition' }>): boolean {
    const filters = action.config.condition?.filters
    const properties = Array.isArray(filters?.properties) ? filters.properties : []
    const selectsEvent = [filters?.events, filters?.actions].some((list) => Array.isArray(list) && list.length > 0)
    const types: (string | undefined)[] = properties.map((p: { type?: string }) => p?.type)
    return (
        (selectsEvent || types.some((t) => t !== 'person')) &&
        types.some((t) => !PERSON_INDEPENDENT_FILTER_TYPES.has(t ?? ''))
    )
}

type MatchedJob = {
    id: string
    actionId: string | null
    teamId: number
    functionId: string
    parentRunId: string | null
    stepMatched: boolean
    recheckMatched: boolean
    conversionMatched: boolean
    exitsOnConversion: boolean
    eventName?: string
    eventUuid?: string
    eventTimestamp?: string
    nextMatch?: WaitMatchEvent
    conversionDistinctId?: string
    conversionEventName?: string
    conversionEventUuid?: string
}

type FilterGlobals = ReturnType<typeof convertToHogFunctionFilterGlobal>

export const WORKFLOW_STEP_RESUME_EVENT = '$workflow_step_resume'

export class CdpHogflowSubscriptionMatcherConsumer<
    TConfig extends PluginsServerConfig = PluginsServerConfig,
> extends CdpConsumerBase<TConfig> {
    protected name = 'CdpHogflowSubscriptionMatcherConsumer'
    protected kafkaConsumer: KafkaConsumerInterface
    private personKafkaConsumer: KafkaConsumerInterface
    private internalEventsKafkaConsumer: KafkaConsumerInterface
    private personDistinctIdKafkaConsumer: KafkaConsumerInterface
    private realtimeOnlyEventsKafkaConsumer?: KafkaConsumerInterface
    private cohortMembershipKafkaConsumer: KafkaConsumerInterface
    private cyclotronPool: Pool
    private watcherTeamsRefreshTimer: NodeJS.Timeout | null = null
    private liveWatcherFlowsByTeam: Map<number, Map<string, number>> = new Map()
    private teamsWithChangedFlows: Map<number, { refreshNumber: number; at: number }> = new Map()
    private watcherRefreshNumber = 0
    private watcherRefreshedAt = 0
    private pinnedGoalsMode: FilterFirstMode
    private postgres: PostgresRouter
    private pinnedGoalsByTeam: Map<number, Map<string, PinnedGoalEntry>> = new Map()
    private pinnedGoalsRead: Promise<void> | null = null
    private watcherScan: Promise<void> | null = null
    private teamsOverGoalCap: Set<number> = new Set()
    private pinnedGoalsReadAt = 0
    private pinnedGoalChanges: Map<number, number> = new Map()
    private usingPinnedGoals = false
    private eventWakes: BatchCoalescer<HogFunctionInvocationGlobals>
    private eventArrivals = new WeakMap<HogFunctionInvocationGlobals, Date>()
    private filterFirst: FilterFirstMode
    private combinedLookup: boolean
    private preparedLookups: boolean

    constructor(config: TConfig, deps: CdpConsumerBaseDeps) {
        super(config, deps)
        this.combinedLookup = config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_COMBINED_LOOKUP
        this.preparedLookups = config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PREPARED_LOOKUPS
        this.filterFirst = parseFilterFirstMode(config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST)
        this.postgres = deps.postgres
        this.pinnedGoalsMode = parseFilterFirstMode(
            config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS,
            'CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS'
        )
        this.eventWakes = new BatchCoalescer(
            (globals, batches) => this.processBatch(globals, 'events', (g) => this.eventArrivals.get(g), batches),
            config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS,
            config.CONSUMER_MAX_BACKGROUND_TASKS
        )
        deps.pubSub.on<{ teamId: number }>('reload-hog-flows', ({ teamId }) => {
            if (!this.usingPinnedGoals) {
                this.teamsWithChangedFlows.set(teamId, { refreshNumber: this.watcherRefreshNumber, at: Date.now() })
            }
            if (this.pinnedGoalsMode !== 'off') {
                this.pinnedGoalChanges.set(teamId, Date.now())
            }
        })
        this.kafkaConsumer = createKafkaConsumer(
            {
                groupId: 'cdp-hogflow-subscription-matcher-consumer',
                topic: KAFKA_EVENTS_JSON,
            },
            startAtLatest
        )
        this.personKafkaConsumer = createKafkaConsumer(
            {
                groupId: 'cdp-hogflow-subscription-matcher-person-consumer',
                topic: KAFKA_PERSON,
            },
            startAtLatest
        )
        this.internalEventsKafkaConsumer = createKafkaConsumer(
            {
                groupId: 'cdp-hogflow-subscription-matcher-internal-events-consumer',
                topic: KAFKA_CDP_INTERNAL_EVENTS,
            },
            {
                ...startAtLatest,
                ...(config.CDP_INTERNAL_EVENTS_CONSUMER_METADATA_BROKER_LIST
                    ? { 'metadata.broker.list': config.CDP_INTERNAL_EVENTS_CONSUMER_METADATA_BROKER_LIST }
                    : {}),
            }
        )
        this.personDistinctIdKafkaConsumer = createKafkaConsumer(
            {
                groupId: 'cdp-hogflow-subscription-matcher-person-distinct-id-consumer',
                topic: KAFKA_PERSON_DISTINCT_ID,
            },
            startAtLatest
        )
        this.cohortMembershipKafkaConsumer = createKafkaConsumer(
            {
                groupId: 'cdp-hogflow-subscription-matcher-cohort-membership-consumer',
                topic: KAFKA_COHORT_MEMBERSHIP_CHANGED,
            },
            startAtLatest
        )
        if (config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_REALTIME_ONLY_EVENTS_TOPIC) {
            this.realtimeOnlyEventsKafkaConsumer = createKafkaConsumer(
                {
                    groupId: 'cdp-hogflow-subscription-matcher-realtime-only-events-consumer',
                    topic: config.CDP_HOGFLOW_SUBSCRIPTION_MATCHER_REALTIME_ONLY_EVENTS_TOPIC,
                },
                startAtLatest
            )
        }

        if (!config.CYCLOTRON_NODE_DATABASE_URL) {
            throw new Error('CdpHogflowSubscriptionMatcherConsumer requires CYCLOTRON_NODE_DATABASE_URL')
        }
        this.cyclotronPool = createCyclotronPool('subscription_matcher', {
            connectionString: config.CYCLOTRON_NODE_DATABASE_URL,
            max: config.CYCLOTRON_NODE_MAX_CONNECTIONS,
        })
    }

    public async processBatch(
        invocationGlobals: HogFunctionInvocationGlobals[],
        source: WakeSource = 'events',
        arrivalOf?: (globals: HogFunctionInvocationGlobals) => Date | undefined,
        batches = 1
    ): Promise<void> {
        if (!invocationGlobals.length) {
            return
        }
        try {
            const now = new Date()
            await this.wakeMatchingWorkflows(invocationGlobals, source, (g) => arrivalOf?.(g) ?? now, batches)
        } finally {
            await instrumentFn({ key: 'cdp.background_task.monitoring_flush', sendException: false }, async () => {
                try {
                    await Promise.all([
                        this.hogFunctionMonitoringService.flush(),
                        this.invocationResultsService.capturedEventsService.flush(),
                    ])
                } catch (err) {
                    logger.error('⚠️', 'Failed to flush hogflow matcher app metrics/events', { err })
                    captureException(err)
                }
            })
        }
    }

    @instrumented('cdpHogflowSubscriptionMatcher.wakeMatchingWorkflows')
    private async wakeMatchingWorkflows(
        invocationGlobals: HogFunctionInvocationGlobals[],
        source: WakeSource,
        arrivedAt: (globals: HogFunctionInvocationGlobals) => Date,
        batches: number
    ): Promise<void> {
        const filterBudgetMs = FILTER_FIRST_BUDGET_MS * batches
        const earliestArrival = new Date(Math.min(...invocationGlobals.map((g) => arrivedAt(g).getTime())))
        const indexed = indexBatch(invocationGlobals)
        const { teamIds } = indexed
        if (indexed.byDistinctId.size === 0 && indexed.byPersonId.size === 0) {
            return
        }

        const filterGlobalsByEvent = new Map<HogFunctionInvocationGlobals, FilterGlobals>()
        const filterGlobalsFor = (g: HogFunctionInvocationGlobals): FilterGlobals => {
            let fg = filterGlobalsByEvent.get(g)
            if (!fg) {
                fg = convertToHogFunctionFilterGlobal(g)
                filterGlobalsByEvent.set(g, fg)
            }
            return fg
        }

        const eventsOnly = source === 'cohort_membership'
        const hogFlowsByTeam = await this.hogFlowManager.getHogFlowsForTeams(teamIds)

        const usePinnedGoals = this.usingPinnedGoals
        const shadowPinnedGoals = !usePinnedGoals && this.pinnedGoalsMode !== 'off' && this.pinnedGoalsFresh()
        const goalFlowsByTeam = new Map<number, HogFlow[] | 'any'>()
        const pinnedGoalsByTeam = new Map<number, PinnedGoalEntry[] | 'any'>()
        for (const teamId of teamIds) {
            const flows = hogFlowsByTeam[teamId] ?? []
            if (!(this.mayHaveLiveWatchers(teamId) || flows.some(hasConversionGoal))) {
                continue
            }
            if (!usePinnedGoals) {
                goalFlowsByTeam.set(teamId, this.goalFlowsForWatchers(teamId, flows))
            }
            if (usePinnedGoals || shadowPinnedGoals) {
                pinnedGoalsByTeam.set(teamId, this.pinnedGoalsForTeam(teamId, flows))
            }
        }
        const watcherGlobals = usePinnedGoals
            ? invocationGlobals.filter((globals) => pinnedGoalsByTeam.has(globals.project.id))
            : invocationGlobals.filter((globals) => {
                  const goalFlows = goalFlowsByTeam.get(globals.project.id)
                  return (
                      goalFlows === 'any' || goalFlows?.some((flow) => goalAdmitsEventName(flow, globals.event.event))
                  )
              })
        counterHogflowMatcherWatcherEventsSkipped.inc(
            invocationGlobals.filter((globals) =>
                (usePinnedGoals ? pinnedGoalsByTeam : goalFlowsByTeam).has(globals.project.id)
            ).length - watcherGlobals.length
        )
        const couldMeetPinnedGoal = (
            globals: HogFunctionInvocationGlobals,
            spent: () => boolean
        ): boolean | Promise<boolean> => {
            const entries = pinnedGoalsByTeam.get(globals.project.id)
            return (
                entries === 'any' ||
                couldMatchPinnedGoals(entries ?? [], globals.event.event, filterGlobalsFor(globals), eventsOnly, spent)
            )
        }
        const filterFirst = source === 'events' ? this.filterFirst : 'off'
        let watcherCheck
        if (usePinnedGoals) {
            watcherCheck = await this.checkFilters(
                'on',
                'watcher_goals',
                watcherGlobals,
                filterBudgetMs,
                couldMeetPinnedGoal
            )
        } else {
            const flowCheck = await this.checkFilters(
                filterFirst,
                'watchers',
                watcherGlobals,
                filterBudgetMs,
                (globals, spent) => {
                    const goalFlows = goalFlowsByTeam.get(globals.project.id)
                    return goalFlows === 'any' || couldConvert(goalFlows ?? [], filterGlobalsFor(globals), spent)
                }
            )
            watcherCheck = flowCheck
            if (shadowPinnedGoals) {
                const shadowCheck = await this.checkFilters(
                    'shadow',
                    'watcher_goals',
                    flowCheck.lookup,
                    filterBudgetMs,
                    couldMeetPinnedGoal
                )
                watcherCheck = {
                    lookup: flowCheck.lookup,
                    noteMatch: (globals: HogFunctionInvocationGlobals) => {
                        flowCheck.noteMatch(globals)
                        shadowCheck.noteMatch(globals)
                    },
                }
            }
        }
        const hogflows: Record<string, HogFlow> = {}
        for (const flows of Object.values(hogFlowsByTeam)) {
            for (const flow of flows) {
                if (hasWaitUntilOrConversion(flow)) {
                    hogflows[flow.id] = flow
                }
            }
        }

        const actionableFlowsByTeam = new Map<number, HogFlow[]>()
        const actionableFlowsOf = (teamId: number): HogFlow[] => {
            let flows = actionableFlowsByTeam.get(teamId)
            if (!flows) {
                flows = (hogFlowsByTeam[teamId] ?? []).filter(hasWaitUntilOrConversion)
                actionableFlowsByTeam.set(teamId, flows)
            }
            return flows
        }
        const parkedCheck =
            Object.keys(hogflows).length > 0
                ? await this.checkFilters(filterFirst, 'parked', invocationGlobals, filterBudgetMs, (globals, spent) =>
                      this.couldMoveRun(actionableFlowsOf(globals.project.id), filterGlobalsFor(globals), spent)
                  )
                : null

        const watcherIndexed = watcherCheck.lookup.length > 0 ? indexBatch(watcherCheck.lookup) : null
        const parkedIndexed =
            parkedCheck && parkedCheck.lookup.length > 0
                ? parkedCheck.lookup === invocationGlobals
                    ? indexed
                    : indexBatch(parkedCheck.lookup)
                : null
        if (!watcherIndexed && !parkedIndexed) {
            return
        }
        const { watcherRows, parkedCandidates: candidates } = await this.lookUpCandidates(
            watcherIndexed,
            parkedIndexed ? { indexed: parkedIndexed, functionIds: Object.keys(hogflows) } : null,
            source,
            earliestArrival
        )

        if (watcherIndexed) {
            const conversionsCounted = await this.claimConversionWatchers(
                watcherIndexed,
                watcherRows,
                filterGlobalsFor,
                eventsOnly,
                arrivedAt,
                watcherCheck.noteMatch
            )
            counterHogflowMatcherConversionsCounted.inc(conversionsCounted)
        }

        if (!parkedCheck || !parkedIndexed || candidates.length === 0) {
            return
        }
        const { byDistinctId, byPersonId } = parkedIndexed
        counterHogflowMatcherCandidatesEvaluated.inc(candidates.length)

        const matchedJobs: MatchedJob[] = []
        const pendingWakes: PendingWakeWrite[] = []
        const waitWakes = new Map<string, Promise<PendingWakeWrite['wakes'][string] | null>>()
        for (const candidate of candidates) {
            const hogflow = hogflows[candidate.functionId]
            if (!hogflow) {
                continue
            }

            const candidateGlobals = collectCandidateGlobals(candidate, byDistinctId, byPersonId).filter(
                (globals) => candidate.status === 'running' || arrivedAt(globals).getTime() < candidate.scheduledAt
            )
            if (candidateGlobals.length === 0) {
                continue
            }

            if (candidate.status === 'running') {
                const wakes: PendingWakeWrite['wakes'] = Object.create(null)
                for (const wait of hogflow.actions) {
                    if (wait.type !== 'wait_until_condition') {
                        continue
                    }
                    const key = `${hogflow.id}:${wait.id}:${candidate.teamId}:${candidate.distinctId ?? ''}:${candidate.personId ?? ''}`
                    let pending = waitWakes.get(key)
                    if (!pending) {
                        pending = evaluateWaitWake(
                            eventsOnly ? eventsOnlyWait(wait) : wait,
                            candidateGlobals,
                            filterGlobalsFor,
                            source,
                            hogflow.id
                        )
                        waitWakes.set(key, pending)
                    }
                    const wake = await pending
                    if (wake) {
                        wakes[wait.id] = wake
                    }
                }
                if (Object.keys(wakes).length > 0) {
                    pendingWakes.push({ id: candidate.id, wakes })
                }
                continue
            }

            const parkedOn = candidate.actionId
                ? hogflow.actions.find((a: HogFlowAction) => a.id === candidate.actionId)
                : undefined
            const action = eventsOnly && parkedOn?.type === 'wait_until_condition' ? eventsOnlyWait(parkedOn) : parkedOn

            const stepMatches: WaitMatchEvent[] = []
            let recheckMatched = false
            let conversionMatched = false
            let conversionDistinctId: string | undefined
            let conversionEventName: string | undefined
            let conversionEventUuid: string | undefined
            for (const globals of candidateGlobals) {
                const filterGlobals = filterGlobalsFor(globals)
                if (stepMatches.length < 2 && !recheckMatched && action?.type === 'wait_until_condition') {
                    if (source === 'person' && conditionNeedsRunGlobals(action)) {
                        recheckMatched = true
                    } else if (
                        await matchesWaitUntilCondition(action, filterGlobals, {
                            hogFlowId: hogflow.id,
                            actionId: action.id,
                        })
                    ) {
                        parkedCheck.noteMatch(globals)
                        if (stepMatches[0]?.eventUuid !== globals.event.uuid) {
                            stepMatches.push(waitMatchEvent(globals))
                        }
                    }
                }
                if (!conversionMatched && (await this.evaluateConversionEvents(hogflow, filterGlobals, eventsOnly))) {
                    conversionMatched = true
                    parkedCheck.noteMatch(globals)
                    conversionDistinctId = globals.event.distinct_id
                    conversionEventName = globals.event.event
                    conversionEventUuid = globals.event.uuid
                }
                if (stepMatches.length === 2 && conversionMatched) {
                    break
                }
            }
            const stepMatched = stepMatches.length > 0

            if (stepMatched || recheckMatched || conversionMatched) {
                matchedJobs.push({
                    id: candidate.id,
                    actionId: candidate.actionId,
                    teamId: candidate.teamId,
                    functionId: candidate.functionId,
                    parentRunId: candidate.parentRunId,
                    stepMatched,
                    recheckMatched,
                    conversionMatched,
                    exitsOnConversion: exitsOnConversion(hogflow),
                    ...stepMatches[0],
                    nextMatch: stepMatches[1],
                    conversionDistinctId,
                    conversionEventName,
                    conversionEventUuid,
                })
            }
        }

        if (matchedJobs.length > 0) {
            const { woken, inFlight } = await this.processMatchedJobs(matchedJobs)
            counterHogflowMatcherJobsWoken.inc(woken)
            logger.info('⚡', 'Processed waiting workflows from event match', {
                evaluated: candidates.length,
                matched: matchedJobs.length,
                woken,
            })
            for (const m of inFlight) {
                if (!m.actionId || !(m.stepMatched || m.recheckMatched)) {
                    continue
                }
                pendingWakes.push({
                    id: m.id,
                    wakes: {
                        [m.actionId]: m.stepMatched
                            ? {
                                  kind: 'match',
                                  eventName: m.eventName,
                                  eventUuid: m.eventUuid,
                                  eventTimestamp: m.eventTimestamp,
                                  next: m.nextMatch ?? null,
                              }
                            : { kind: 'recheck' },
                    },
                })
            }
        }

        if (pendingWakes.length > 0) {
            await this.recordPendingWakes(pendingWakes)
        }
    }

    private async recordPendingWakes(writes: PendingWakeWrite[]): Promise<void> {
        const wakesById = new Map<string, PendingWakeWrite['wakes']>()
        for (const w of writes) {
            const merged: PendingWakeWrite['wakes'] = Object.assign(Object.create(null), wakesById.get(w.id))
            for (const [actionId, wake] of Object.entries(w.wakes)) {
                const kept = merged[actionId]
                merged[actionId] = kept?.kind === 'match' ? (withNextMatch(kept, wake) ?? kept) : wake
            }
            wakesById.set(w.id, merged)
        }
        const ids = [...wakesById.keys()].sort()
        const client = await this.cyclotronPool.connect()
        try {
            await client.query('BEGIN')
            const locked = await client.query(
                `SELECT id, status, action_id, CASE WHEN status = 'available' THEN state END AS state, pending_wake, last_transition
                 FROM cyclotron_jobs WHERE id = ANY($1::uuid[]) AND status IN ('available', 'running')
                 ORDER BY id FOR UPDATE`,
                [ids]
            )
            const updateIds: string[] = []
            const updateWakes: string[] = []
            const updateWakeNow: boolean[] = []
            for (const row of locked.rows) {
                const existing = (row.pending_wake ?? {}) as Record<string, PendingWakeEntry>
                const dequeuedAt = new Date(row.last_transition).getTime()
                const changed: PendingWakeWrite['wakes'] = Object.create(null)
                for (const [actionId, wake] of Object.entries(wakesById.get(row.id) ?? {})) {
                    const current = Object.hasOwn(existing, actionId) ? existing[actionId] : undefined
                    const fresh =
                        current && (row.status === 'available' || new Date(current.at).getTime() >= dequeuedAt)
                    if (fresh && (current.kind === 'match' || wake.kind === 'recheck')) {
                        const extended = current.kind === 'match' ? withNextMatch(current, wake) : undefined
                        if (extended) {
                            changed[actionId] = extended
                        }
                        continue
                    }
                    changed[actionId] = wake
                }
                if (Object.keys(changed).length === 0) {
                    continue
                }
                updateIds.push(row.id)
                updateWakes.push(sanitizeJsonbValue(changed))
                updateWakeNow.push(
                    row.status === 'available' &&
                        Object.hasOwn(changed, row.action_id) &&
                        !decodeJobState(row).state?.currentAction?.cohortLookupAttempts
                )
            }
            const result = await client.query(
                `UPDATE cyclotron_jobs cj
                 SET pending_wake = COALESCE(cj.pending_wake, '{}'::jsonb) || (
                         SELECT jsonb_object_agg(w.key, w.value || jsonb_build_object('at', clock_timestamp()))
                         FROM jsonb_each(u.wakes) w
                     ),
                     scheduled = CASE WHEN u.wake_now THEN LEAST(cj.scheduled, NOW()) ELSE cj.scheduled END
                 FROM (SELECT unnest($1::uuid[]) AS id, unnest($2::jsonb[]) AS wakes, unnest($3::boolean[]) AS wake_now) u
                 WHERE cj.id = u.id`,
                [updateIds, updateWakes, updateWakeNow]
            )
            await client.query('COMMIT')
            counterHogflowMatcherPendingWakesRecorded.inc(result.rowCount ?? 0)
        } catch (err) {
            await client.query('ROLLBACK').catch(() => {})
            throw err
        } finally {
            client.release()
        }
    }

    private async checkFilters(
        mode: FilterFirstMode,
        lookup: 'parked' | 'watchers' | 'watcher_goals',
        invocationGlobals: HogFunctionInvocationGlobals[],
        budgetMs: number,
        passes: (globals: HogFunctionInvocationGlobals, spent: () => boolean) => boolean | Promise<boolean>
    ): Promise<{
        lookup: HogFunctionInvocationGlobals[]
        noteMatch: (globals: HogFunctionInvocationGlobals) => void
    }> {
        if (mode === 'off') {
            return { lookup: invocationGlobals, noteMatch: () => {} }
        }
        const failed = new Set<HogFunctionInvocationGlobals>()
        const startedAt = performance.now()
        const spent = (): boolean => performance.now() - startedAt > budgetMs
        let unchecked = 0
        for (const globals of invocationGlobals) {
            if (!(await passes(globals, spent))) {
                failed.add(globals)
            } else if (spent()) {
                unchecked++
            }
        }
        counterHogflowMatcherFilterFirstEvents
            .labels({ lookup, result: 'pass' })
            .inc(invocationGlobals.length - failed.size - unchecked)
        counterHogflowMatcherFilterFirstEvents.labels({ lookup, result: 'fail' }).inc(failed.size)
        counterHogflowMatcherFilterFirstEvents.labels({ lookup, result: 'over_budget' }).inc(unchecked)
        return {
            lookup: mode === 'on' ? invocationGlobals.filter((globals) => !failed.has(globals)) : invocationGlobals,
            noteMatch: (globals) => {
                if (failed.has(globals)) {
                    counterHogflowMatcherFilterFirstMissed.labels({ lookup }).inc()
                }
            },
        }
    }

    private async couldMoveRun(flows: HogFlow[], filterGlobals: FilterGlobals, spent: () => boolean): Promise<boolean> {
        for (const flow of flows) {
            if (spent() || flowCallsRandom(flow)) {
                return true
            }
            for (const action of flow.actions) {
                if (spent()) {
                    return true
                }
                if (
                    action.type === 'wait_until_condition' &&
                    (await matchesWaitUntilCondition(action, filterGlobals, {
                        hogFlowId: flow.id,
                        actionId: action.id,
                    }))
                ) {
                    return true
                }
            }
            if (spent() || (await this.evaluateConversionEvents(flow, filterGlobals, false))) {
                return true
            }
        }
        return false
    }

    private async evaluateConversionEvents(
        hogflow: HogFlow,
        filterGlobals: FilterGlobals,
        eventsOnly: boolean
    ): Promise<boolean> {
        const conversionEvents = hogflow.conversion?.events ?? []
        const context = { hogFlowId: hogflow.id }
        for (const eventConfig of conversionEvents) {
            if (!hasEventOrActionTarget(eventConfig)) {
                continue
            }
            if (eventsOnly && readsPerson(eventConfig.filters?.bytecode)) {
                continue
            }
            if (await runFilterBytecode(eventConfig.filters?.bytecode, filterGlobals, context)) {
                return true
            }
        }
        return false
    }

    private async lookUpCandidates(
        watchers: IndexedBatch | null,
        parked: { indexed: IndexedBatch; functionIds: string[] } | null,
        source: WakeSource,
        earliestArrival: Date
    ): Promise<{ watcherRows: any[]; parkedCandidates: ParkedCandidate[] }> {
        const watcherParams = watchers
            ? [
                  watchers.distinctTeamIds,
                  watchers.distinctIds,
                  watchers.personTeamIds,
                  watchers.personIds,
                  earliestArrival,
              ]
            : []
        const parkedParams = parked
            ? [
                  parked.indexed.distinctTeamIds,
                  parked.indexed.distinctIds,
                  parked.indexed.personTeamIds,
                  parked.indexed.personIds,
                  parked.functionIds,
                  earliestArrival,
              ]
            : []
        let watcherRows: any[] = []
        let parkedRows: any[] = []
        if (watchers && parked && this.combinedLookup) {
            const stopWatcherTimer = histogramHogflowMatcherFindWatchers.startTimer()
            const stopParkedTimer = histogramHogflowMatcherFindParkedJobs.startTimer({ stream: source })
            let rows: any[]
            try {
                rows = await this.runLookup(
                    'hogflow-matcher-watchers-and-parked',
                    `SELECT 'watcher' AS source, id, team_id, function_id, run_id, parent_run_id::text AS parent_run_id,
                        NULL::text AS action_id, distinct_id, person_id, flow_version, goal, created_at, expires_at,
                        NULL::timestamptz AS scheduled, NULL::text AS status
                     FROM (${WATCHER_LOOKUP_SQL}) w
                     UNION ALL
                     SELECT 'parked' AS source, id, team_id, function_id, NULL::uuid, parent_run_id, action_id, distinct_id,
                        person_id, NULL::int, NULL::jsonb, NULL::timestamptz, NULL::timestamptz, scheduled, status::text
                     FROM (${shiftPlaceholders(PARKED_LOOKUP_SQL, watcherParams.length)}) p`,
                    [...watcherParams, ...parkedParams]
                )
            } finally {
                stopWatcherTimer()
                stopParkedTimer()
            }
            watcherRows = rows.filter((row) => row.source === 'watcher')
            parkedRows = rows.filter((row) => row.source === 'parked')
        } else {
            if (watchers) {
                const stopTimer = histogramHogflowMatcherFindWatchers.startTimer()
                try {
                    watcherRows = await this.runLookup('hogflow-matcher-watchers', WATCHER_LOOKUP_SQL, watcherParams)
                } finally {
                    stopTimer()
                }
            }
            if (parked) {
                const stopTimer = histogramHogflowMatcherFindParkedJobs.startTimer({ stream: source })
                try {
                    parkedRows = await this.runLookup('hogflow-matcher-parked', PARKED_LOOKUP_SQL, parkedParams)
                } finally {
                    stopTimer()
                }
            }
        }

        const parkedCandidates: ParkedCandidate[] = parkedRows.map((row) => ({
            id: row.id,
            teamId: row.team_id,
            functionId: row.function_id,
            parentRunId: row.parent_run_id,
            actionId: row.action_id,
            distinctId: row.distinct_id,
            personId: row.person_id,
            scheduledAt: new Date(row.scheduled).getTime(),
            status: row.status,
        }))
        return { watcherRows, parkedCandidates }
    }

    private async runLookup(name: string, text: string, values: unknown[]): Promise<any[]> {
        const query = this.preparedLookups ? { name, text, values } : { text, values }
        return (await this.cyclotronPool.query(query)).rows
    }

    private async processMatchedJobs(matched: MatchedJob[]): Promise<{ woken: number; inFlight: MatchedJob[] }> {
        if (matched.length === 0) {
            return { woken: 0, inFlight: [] }
        }

        const ids = matched.map((m) => m.id)
        const client = await this.cyclotronPool.connect()
        try {
            await client.query('BEGIN')

            const stateRows = await client.query(
                `SELECT id, state FROM cyclotron_jobs
                 WHERE id = ANY($1::uuid[]) AND status = 'available'
                 ORDER BY id
                 FOR UPDATE`,
                [ids]
            )

            const matchedById = new Map(matched.map((m) => [m.id, m]))
            const wakeUpdates: { id: string; state: Buffer }[] = []
            const stateOnlyUpdates: { id: string; state: Buffer }[] = []
            for (const row of stateRows.rows) {
                if (!row.state) {
                    continue
                }
                const m = matchedById.get(row.id)
                if (!m) {
                    continue
                }
                const outcome = applyMatchToState(row.state, m)
                if (!outcome) {
                    continue
                }
                if (outcome.wake) {
                    wakeUpdates.push({ id: row.id, state: outcome.state })
                } else {
                    stateOnlyUpdates.push({ id: row.id, state: outcome.state })
                }
            }

            let woken = 0
            if (wakeUpdates.length > 0) {
                const result = await client.query(
                    `UPDATE cyclotron_jobs cj
                     SET scheduled = NOW(), state = u.state
                     FROM (
                         SELECT unnest($1::uuid[]) AS id, unnest($2::bytea[]) AS state
                     ) u
                     WHERE cj.id = u.id AND cj.status = 'available'`,
                    [wakeUpdates.map((u) => u.id), wakeUpdates.map((u) => u.state)]
                )
                woken = result.rowCount ?? 0
            }
            if (stateOnlyUpdates.length > 0) {
                await client.query(
                    `UPDATE cyclotron_jobs cj
                     SET state = u.state
                     FROM (
                         SELECT unnest($1::uuid[]) AS id, unnest($2::bytea[]) AS state
                     ) u
                     WHERE cj.id = u.id AND cj.status = 'available'`,
                    [stateOnlyUpdates.map((u) => u.id), stateOnlyUpdates.map((u) => u.state)]
                )
            }
            await client.query('COMMIT')

            const parked = new Set(stateRows.rows.map((row) => row.id))
            return { woken, inFlight: matched.filter((m) => !parked.has(m.id)) }
        } catch (err) {
            await client.query('ROLLBACK').catch(() => {})
            throw err
        } finally {
            client.release()
        }
    }

    private async claimConversionWatchers(
        indexed: IndexedBatch,
        rows: any[],
        filterGlobalsFor: (globals: HogFunctionInvocationGlobals) => FilterGlobals,
        eventsOnly: boolean,
        arrivedAt: (globals: HogFunctionInvocationGlobals) => Date,
        noteMatch: (globals: HogFunctionInvocationGlobals) => void = () => {}
    ): Promise<number> {
        const { byDistinctId, byPersonId } = indexed

        if (rows.length === 0) {
            return 0
        }
        counterHogflowMatcherWatchersEvaluated.inc(rows.length)

        const converted: {
            row: any
            distinctId?: string
            conversionType: 'property' | 'event'
            eventName?: string
            eventUuid?: string
        }[] = []
        for (const row of rows) {
            if (!row.goal || typeof row.goal !== 'object') {
                counterHogflowMatcherWatchersSkipped.inc()
                continue
            }
            const candidateGlobals = collectCandidateGlobals(
                { teamId: row.team_id, distinctId: row.distinct_id, personId: row.person_id },
                byDistinctId,
                byPersonId
            ).filter((globals) => arrivedAt(globals).getTime() < new Date(row.expires_at).getTime())
            const goal: PinnedConversionGoal = eventsOnly
                ? { events: row.goal.events?.filter((bytecode: unknown) => !readsPerson(bytecode)) }
                : row.goal
            for (const globals of candidateGlobals) {
                const conversionType = await matchesPinnedGoal(goal, filterGlobalsFor(globals), row.function_id)
                if (conversionType) {
                    noteMatch(globals)
                    converted.push({
                        row,
                        distinctId: globals.event.distinct_id || row.distinct_id || undefined,
                        conversionType,
                        eventName: conversionType === 'event' ? globals.event.event : undefined,
                        eventUuid: conversionType === 'event' ? globals.event.uuid : undefined,
                    })
                    break
                }
            }
        }
        if (converted.length === 0) {
            return 0
        }

        const claimed = await this.cyclotronPool.query(
            `DELETE FROM conversion_watchers WHERE id = ANY($1::uuid[]) RETURNING id`,
            [converted.map((c) => c.row.id)]
        )
        const claimedIds = new Set(claimed.rows.map((r) => r.id))

        for (const { row, distinctId, conversionType, eventName, eventUuid } of converted) {
            if (!claimedIds.has(row.id)) {
                continue
            }
            const conversionMetric: MinimalAppMetric = {
                team_id: row.team_id,
                app_source_id: row.parent_run_id ?? row.function_id,
                instance_id: row.function_id,
                metric_kind: 'other',
                metric_name: 'conversion',
                count: 1,
                app_source_version:
                    row.flow_version !== null ? { id: row.function_id, version: row.flow_version } : undefined,
            }
            this.hogFunctionMonitoringService.queueAppMetric(conversionMetric, 'hog_flow')
            this.hogFunctionMonitoringService.queueAppMetric(
                {
                    ...conversionMetric,
                    metric_name: 'conversion_by_start',
                    timestamp: DateTime.fromJSDate(new Date(row.created_at)),
                },
                'hog_flow'
            )
            if (!distinctId) {
                counterHogflowMatcherConversionEventSkipped.inc()
            }
            if (distinctId) {
                await this.invocationResultsService.capturedEventsService.queueEvent({
                    team_id: row.team_id,
                    event: '$workflows_conversion',
                    distinct_id: distinctId,
                    timestamp: new Date().toISOString(),
                    properties: {
                        $workflow_id: row.function_id,
                        $workflow_run_id: row.run_id,
                        $workflow_version: row.flow_version ?? undefined,
                        $workflow_conversion_type: conversionType,
                        $workflow_conversion_event: eventName,
                        $workflow_conversion_event_uuid: eventUuid,
                    },
                })
            }
        }
        return claimedIds.size
    }

    private async teamIsActionable(teamId: number): Promise<boolean> {
        const teamHogFlows = await this.hogFlowManager.getHogFlowsForTeam(teamId)
        if (teamHogFlows.some(hasWaitUntilOrConversion)) {
            return true
        }
        return this.mayHaveLiveWatchers(teamId)
    }

    private mayHaveLiveWatchers(teamId: number): boolean {
        if (this.usingPinnedGoals) {
            return (
                this.pinnedGoalsByTeam.has(teamId) ||
                this.teamsOverGoalCap.has(teamId) ||
                this.pinnedGoalChanges.has(teamId)
            )
        }
        return this.liveWatcherFlowsByTeam.has(teamId) || this.teamsWithChangedFlows.has(teamId)
    }

    private pinnedGoalsForTeam(teamId: number, flows: HogFlow[]): PinnedGoalEntry[] | 'any' {
        if (!this.pinnedGoalsFresh() || this.pinnedGoalChanges.has(teamId)) {
            return 'any'
        }
        if (this.teamsOverGoalCap.has(teamId)) {
            return 'any'
        }
        const stored = this.pinnedGoalsByTeam.get(teamId)
        const entries = [...(stored?.values() ?? [])]
        for (const flow of flows.filter(hasConversionGoal)) {
            const entry = currentGoalEntry(flow)
            if (entry && !stored?.has(entry.key)) {
                entries.push(entry)
            }
        }
        return entries
    }

    private pinnedGoalsFresh(): boolean {
        return Date.now() - this.pinnedGoalsReadAt < PINNED_GOALS_MAX_READ_AGE_MS
    }

    private async refreshPinnedGoals(): Promise<void> {
        const startedAt = Date.now()
        const windowStart = startedAt - MAX_CONVERSION_WINDOW_MINUTES * 60_000 - PINNED_GOALS_WINDOW_MARGIN_MS
        const goalsRead = {
            text: `/* nodejs:hogflowMatcherPinnedGoals */ SELECT team_id, hog_flow_id, goal, event_names FROM (
                 SELECT team_id, hog_flow_id, goal, event_names,
                        row_number() OVER (PARTITION BY team_id ORDER BY last_live_at DESC) AS team_row
                 FROM workflows_hogflowconversiongoal
                 WHERE last_live_at > $1
             ) goals
             WHERE team_row <= $2`,
            query_timeout: PINNED_GOALS_READ_TIMEOUT_MS,
        }
        const result = await this.postgres.query<{
            team_id: number
            hog_flow_id: string
            goal: PinnedConversionGoal
            event_names: string[] | null
        }>(
            PostgresUse.COMMON_READ,
            goalsRead,
            [new Date(windowStart), PINNED_GOALS_MAX_PER_TEAM + 1],
            'hogflowMatcherPinnedGoals'
        )
        const pinnedGoalsByTeam = new Map<number, Map<string, PinnedGoalEntry>>()
        const rowsPerTeam = new Map<number, number>()
        for (const row of result.rows) {
            rowsPerTeam.set(row.team_id, (rowsPerTeam.get(row.team_id) ?? 0) + 1)
            if (!row.goal || typeof row.goal !== 'object') {
                continue
            }
            const entry: PinnedGoalEntry = {
                functionId: row.hog_flow_id,
                goal: row.goal,
                key: stableStringify(row.goal),
                eventNames: Array.isArray(row.event_names) ? new Set(row.event_names) : null,
            }
            let entries = pinnedGoalsByTeam.get(row.team_id)
            if (!entries) {
                entries = new Map()
                pinnedGoalsByTeam.set(row.team_id, entries)
            }
            const existing = entries.get(entry.key)
            if (!existing || (existing.eventNames && entry.eventNames === null)) {
                entries.set(entry.key, entry)
            }
        }
        const teamsOverGoalCap = new Set<number>()
        for (const [teamId, count] of rowsPerTeam) {
            if (count > PINNED_GOALS_MAX_PER_TEAM) {
                teamsOverGoalCap.add(teamId)
                pinnedGoalsByTeam.delete(teamId)
            }
        }
        this.pinnedGoalsByTeam = pinnedGoalsByTeam
        this.teamsOverGoalCap = teamsOverGoalCap
        this.pinnedGoalsReadAt = startedAt
        for (const [teamId, changedAt] of this.pinnedGoalChanges) {
            if (startedAt - changedAt > PINNED_GOALS_CHANGE_WINDOW_MS) {
                this.pinnedGoalChanges.delete(teamId)
            }
        }
    }

    private async refreshWatcherState(): Promise<void> {
        if (this.pinnedGoalsMode !== 'off') {
            if (!this.pinnedGoalsRead) {
                this.pinnedGoalsRead = this.refreshPinnedGoals()
                    .catch((err) => {
                        logger.error('⚠️', 'Failed to read conversion goals', { err })
                        captureException(err)
                    })
                    .finally(() => {
                        this.pinnedGoalsRead = null
                    })
            }
            let timer: NodeJS.Timeout | undefined
            await Promise.race([
                this.pinnedGoalsRead,
                new Promise<void>((resolve) => {
                    timer = setTimeout(resolve, PINNED_GOALS_READ_TIMEOUT_MS)
                    timer.unref?.()
                }),
            ])
            clearTimeout(timer)
        }
        this.usingPinnedGoals = this.pinnedGoalsMode === 'on' && this.pinnedGoalsReadAt > 0
        gaugeHogflowMatcherPinnedGoalsInUse.set(this.usingPinnedGoals && this.pinnedGoalsFresh() ? 1 : 0)
        if (this.usingPinnedGoals) {
            this.teamsWithChangedFlows.clear()
            gaugeHogflowMatcherTeamsWithWatchers.set(0)
        } else if (Date.now() - this.watcherRefreshedAt >= WATCHER_TEAMS_REFRESH_INTERVAL_MS) {
            if (!this.watcherScan) {
                this.watcherScan = this.refreshTeamsWithLiveWatchers().finally(() => {
                    this.watcherScan = null
                })
            }
            await this.watcherScan
        }
    }

    private goalFlowsForWatchers(teamId: number, flows: HogFlow[]): HogFlow[] | 'any' {
        if (this.teamsWithChangedFlows.has(teamId)) {
            return 'any'
        }
        for (const [functionId, oldestCreatedAt] of this.liveWatcherFlowsByTeam.get(teamId) ?? []) {
            const flow = flows.find((f) => f.id === functionId)
            const updatedAt = flow ? toMillis(flow.updated_at) : null
            if (updatedAt === null || oldestCreatedAt <= updatedAt + PINNED_GOAL_CACHE_LAG_MS) {
                return 'any'
            }
        }
        return flows.filter(hasConversionGoal)
    }

    private async refreshTeamsWithLiveWatchers(): Promise<void> {
        const refreshNumber = ++this.watcherRefreshNumber
        const result = await this.cyclotronPool.query(
            `SELECT team_id, function_id, MIN(created_at) AS oldest_created_at
             FROM conversion_watchers
             WHERE expires_at > NOW()
             GROUP BY team_id, function_id`
        )
        const liveWatcherFlowsByTeam = new Map<number, Map<string, number>>()
        for (const row of result.rows) {
            let flows = liveWatcherFlowsByTeam.get(row.team_id)
            if (!flows) {
                flows = new Map()
                liveWatcherFlowsByTeam.set(row.team_id, flows)
            }
            flows.set(row.function_id, new Date(row.oldest_created_at).getTime())
        }
        this.liveWatcherFlowsByTeam = liveWatcherFlowsByTeam
        for (const [teamId, change] of this.teamsWithChangedFlows) {
            if (change.refreshNumber < refreshNumber && Date.now() - change.at > PINNED_GOAL_CACHE_LAG_MS) {
                this.teamsWithChangedFlows.delete(teamId)
            }
        }
        this.watcherRefreshedAt = Date.now()
        gaugeHogflowMatcherTeamsWithWatchers.set(this.liveWatcherFlowsByTeam.size)
    }

    @instrumented('cdpHogflowSubscriptionMatcher.parseKafkaMessages')
    public async _parseKafkaBatch(messages: Message[]): Promise<HogFunctionInvocationGlobals[]> {
        const buildGlobals = (team: Team, clickHouseEvent: RawClickHouseEvent): HogFunctionInvocationGlobals =>
            convertToHogFunctionInvocationGlobals(clickHouseEvent, team, this.config.SITE_URL)
        return await this.parseMatcherBatch(messages, 'Error parsing message', (message) => {
            const headerTeamId = readTeamIdHeader(message)
            if (headerTeamId !== null) {
                counterTeamIdSource.labels({ source: 'header' }).inc()
                return {
                    teamId: headerTeamId,
                    toGlobals: (team) => {
                        const clickHouseEvent = parseEvent(message)
                        if (clickHouseEvent.team_id !== headerTeamId) {
                            counterTeamIdHeaderMismatch.inc()
                            throw new Error('team_id_header_mismatch')
                        }
                        return isMatchableEvent(clickHouseEvent) ? buildGlobals(team, clickHouseEvent) : null
                    },
                }
            }

            counterTeamIdSource.labels({ source: 'body' }).inc()
            const clickHouseEvent = parseEvent(message)
            if (!isMatchableEvent(clickHouseEvent)) {
                return null
            }
            return { teamId: clickHouseEvent.team_id, toGlobals: (team) => buildGlobals(team, clickHouseEvent) }
        })
    }

    @instrumented('cdpHogflowSubscriptionMatcher.parseCohortMembershipMessages')
    public async _parseCohortMembershipBatch(messages: Message[]): Promise<HogFunctionInvocationGlobals[]> {
        return await this.parseMatcherBatch(messages, 'Error parsing cohort membership change', (message) => {
            const parsed = parseJSON(message.value!.toString())
            if (isCohortMembershipControlRecord(parsed)) {
                return null
            }
            const change = CohortMembershipChangeSchema.parse(parsed)
            if (change.origin) {
                counterHogflowMatcherEventSkipped.labels({ reason: 'cohort_membership_backfill' }).inc()
                return null
            }
            return {
                teamId: change.team_id,
                toGlobals: (team) => convertCohortMembershipChangeToGlobals(change, team, this.config.SITE_URL),
            }
        })
    }

    @instrumented('cdpHogflowSubscriptionMatcher.parsePersonMessages')
    public async _parsePersonBatch(messages: Message[]): Promise<HogFunctionInvocationGlobals[]> {
        return await this.parseMatcherBatch(messages, 'Error parsing person message', (message) => {
            const data = parseJSON(message.value!.toString()) as ClickHousePerson
            if (data.is_deleted) {
                return null
            }
            if (!data.id) {
                counterHogflowMatcherEventSkipped.labels({ reason: 'no_identifiers' }).inc()
                return null
            }
            return {
                teamId: data.team_id,
                toGlobals: (team) => convertClickhousePersonToWakeGlobals(data, team, this.config.SITE_URL),
            }
        })
    }

    private async parseMatcherBatch(
        messages: Message[],
        errorLog: string,
        parse: ParseBatchOptions['parse']
    ): Promise<HogFunctionInvocationGlobals[]> {
        const teams = new Map<number, Promise<Team | 'no_actionable_flow' | 'no_team'>>()
        const skipped = { no_actionable_flow: 0, no_team: 0 }
        const lookUp = async (teamId: number): Promise<Team | 'no_actionable_flow' | 'no_team'> => {
            if (!(await this.teamIsActionable(teamId))) {
                return 'no_actionable_flow'
            }
            return (await this.deps.teamManager.getTeam(teamId)) ?? 'no_team'
        }
        try {
            return await parseBatch(messages, {
                errorLog,
                parse,
                onInvalidTeamId: () => counterHogflowMatcherEventSkipped.labels({ reason: 'invalid_team_id' }).inc(),
                loadTeam: async (teamId) => {
                    let team = teams.get(teamId)
                    if (!team) {
                        team = lookUp(teamId)
                        teams.set(teamId, team)
                    }
                    const result = await team
                    if (typeof result === 'string') {
                        skipped[result]++
                        return null
                    }
                    return result
                },
            })
        } finally {
            for (const [reason, count] of Object.entries(skipped)) {
                if (count > 0) {
                    counterHogflowMatcherEventSkipped.labels({ reason }).inc(count)
                }
            }
        }
    }

    public _splitStepResumes(messages: Message[]): { resumes: StepResume[]; rest: Message[] } {
        const resumes: StepResume[] = []
        const rest: Message[] = []
        for (const message of messages) {
            let parsed
            try {
                parsed = CdpInternalEventSchema.parse(parseJSON(message.value!.toString()))
            } catch {
                rest.push(message)
                continue
            }
            if (parsed.event.event !== WORKFLOW_STEP_RESUME_EVENT) {
                rest.push(message)
                continue
            }
            const props = WorkflowStepResumeSchema.safeParse(parsed.event.properties)
            const key = props.success ? parseWorkflowStepDispatchKey(props.data.origin_key) : null
            if (!props.success || !key) {
                counterStepResume.labels({ outcome: 'parse_error' }).inc()
                continue
            }
            resumes.push({ ...props.data, ...key })
        }
        return { resumes, rest }
    }

    @instrumented('cdpHogflowSubscriptionMatcher.processStepResumes')
    public async processStepResumes(resumes: StepResume[]): Promise<void> {
        await processStepResumes(this.cyclotronPool, resumes)
    }

    @instrumented('cdpHogflowSubscriptionMatcher.parseInternalEventMessages')
    public async _parseInternalEventsBatch(messages: Message[]): Promise<HogFunctionInvocationGlobals[]> {
        return await this.parseMatcherBatch(messages, 'Error parsing internal event message', (message) => {
            const parsed = CdpInternalEventSchema.parse(parseJSON(message.value!.toString()))
            if (!parsed.event.distinct_id && !parsed.person?.id) {
                counterHogflowMatcherEventSkipped.labels({ reason: 'no_identifiers' }).inc()
                return null
            }
            return {
                teamId: parsed.team_id,
                toGlobals: (team) =>
                    convertInternalEventToHogFunctionInvocationGlobals(parsed, team, this.config.SITE_URL),
            }
        })
    }

    public _parsePersonDistinctIdBatch(messages: Message[]): PersonDistinctIdMove[] {
        const moves: PersonDistinctIdMove[] = []
        for (const message of messages) {
            const move = skipIfMalformed(
                'Error parsing person distinct id message',
                (): PersonDistinctIdMove | null => {
                    const data = parseJSON(message.value!.toString()) as ClickHousePersonDistinctId2
                    if (data.version === undefined || data.version === null || data.version < 0) {
                        return null
                    }
                    if (data.is_deleted) {
                        return null
                    }
                    if (!data.distinct_id || !data.person_id) {
                        counterHogflowMatcherEventSkipped.labels({ reason: 'no_identifiers' }).inc()
                        return null
                    }
                    if (!isValidTeamId(data.team_id)) {
                        counterHogflowMatcherEventSkipped.labels({ reason: 'invalid_team_id' }).inc()
                        return null
                    }
                    return {
                        teamId: data.team_id,
                        distinctId: data.distinct_id,
                        newPersonId: data.person_id,
                        version: data.version,
                    }
                }
            )
            if (move) {
                moves.push(move)
            }
        }
        return moves
    }

    public async processMoveBatch(moves: PersonDistinctIdMove[]): Promise<void> {
        if (moves.length === 0) {
            return
        }

        const repoints = moves.filter((m) => m.version > 0)
        const firstMappings = moves.filter((m) => m.version === 0)

        if (repoints.length > 0) {
            await this.applyMoves(repoints, false)
        }
        await this.rekeyWatchers(moves)
        if (firstMappings.length > 0) {
            counterHogflowMatcherFirstMapping.labels({ outcome: 'seen' }).inc(firstMappings.length)
            await this.applyMoves(firstMappings, true)
        }
    }

    private async rekeyWatchers(moves: PersonDistinctIdMove[]): Promise<void> {
        const survivorByKey = new Map<string, { personId: string; version: number }>()
        for (const move of moves) {
            const key = `${move.teamId}:${move.distinctId}`
            const existing = survivorByKey.get(key)
            if (!existing || move.version > existing.version) {
                survivorByKey.set(key, { personId: move.newPersonId, version: move.version })
            }
        }
        const teamIds: number[] = []
        const distinctIds: string[] = []
        const personIds: string[] = []
        const versions: number[] = []
        for (const [key, survivor] of survivorByKey) {
            const [teamId, ...distinctIdParts] = key.split(':')
            teamIds.push(Number(teamId))
            distinctIds.push(distinctIdParts.join(':'))
            personIds.push(survivor.personId)
            versions.push(survivor.version)
        }

        const result = await this.cyclotronPool.query(
            `UPDATE conversion_watchers w
             SET person_id = u.person_id, person_version = u.version
             FROM (
                 SELECT unnest($1::int[]) AS team_id, unnest($2::text[]) AS distinct_id, unnest($3::text[]) AS person_id, unnest($4::int[]) AS version
             ) u
             WHERE w.team_id = u.team_id AND w.distinct_id = u.distinct_id AND w.person_id IS DISTINCT FROM u.person_id
               -- Ordering within a batch is handled above; this is the cross-batch half. A repoint that
               -- arrives after a higher-versioned one would otherwise rewind the anchor to an
               -- intermediate person, leaving the watcher unreachable by person_id until it expires.
               AND u.version > w.person_version
               -- A first mapping (version 0) only says "this distinct_id now has a person"; it may fill
               -- an empty anchor but must not overwrite one a merge already set, mirroring the
               -- onlyNullAnchor scope applyMoves uses. Repoints (version > 0) may repoint any anchor.
               AND (u.version > 0 OR w.person_id IS NULL)`,
            [teamIds, distinctIds, personIds, versions]
        )
        counterHogflowMatcherWatchersRekeyed.inc(result.rowCount ?? 0)
    }

    private async applyMoves(moves: PersonDistinctIdMove[], onlyNullAnchor: boolean): Promise<void> {
        const teamIds = [...new Set(moves.map((m) => m.teamId))]
        const hogFlowsByTeam = await this.hogFlowManager.getHogFlowsForTeams(teamIds)
        const hogflows: Record<string, HogFlow> = {}
        for (const flows of Object.values(hogFlowsByTeam)) {
            for (const flow of flows) {
                if (flow.actions.some((a: HogFlowAction) => a.type === 'wait_until_condition')) {
                    hogflows[flow.id] = flow
                }
            }
        }
        const functionIds = Object.keys(hogflows)
        if (functionIds.length === 0) {
            return
        }

        const newPersonByKey = new Map<string, { personId: string; version: number }>()
        for (const move of moves) {
            const key = `${move.teamId}:${move.distinctId}`
            const existing = newPersonByKey.get(key)
            if (!existing || move.version > existing.version) {
                newPersonByKey.set(key, { personId: move.newPersonId, version: move.version })
            }
        }
        const moveTeamIds = moves.map((m) => m.teamId)
        const moveDistinctIds = moves.map((m) => m.distinctId)

        const waitActionIds = Object.values(hogflows).flatMap((flow) =>
            flow.actions.filter((a: HogFlowAction) => a.type === 'wait_until_condition').map((a) => a.id)
        )

        let updatedCount = 0
        const pendingWakes: PendingWakeWrite[] = []
        const client = await this.cyclotronPool.connect()
        try {
            await client.query('BEGIN')
            const rows = await client.query(
                `SELECT id, team_id, distinct_id, function_id, action_id, state, status
                 FROM cyclotron_jobs
                 WHERE function_id = ANY($3::uuid[])
                   AND (team_id, distinct_id) IN (SELECT * FROM unnest($1::int[], $2::text[]))
                   AND (status = 'running' OR (
                       status = 'available'
                       AND action_id = ANY($4::text[])
                       ${onlyNullAnchor ? 'AND person_id IS NULL' : ''}
                   ))
                 ORDER BY id
                 FOR UPDATE`,
                [moveTeamIds, moveDistinctIds, functionIds, waitActionIds]
            )

            const updates: { id: string; personId: string; state: Buffer }[] = []
            for (const row of rows.rows) {
                if (row.status === 'running') {
                    const waits = hogflows[row.function_id].actions.filter(
                        (a: HogFlowAction) => a.type === 'wait_until_condition'
                    )
                    pendingWakes.push({
                        id: row.id,
                        wakes: Object.fromEntries(waits.map((a) => [a.id, { kind: 'recheck' as const }])),
                    })
                    continue
                }
                const action = row.action_id
                    ? hogflows[row.function_id]?.actions.find((a: HogFlowAction) => a.id === row.action_id)
                    : undefined
                if (action?.type !== 'wait_until_condition') {
                    continue
                }
                const newPerson = newPersonByKey.get(`${row.team_id}:${row.distinct_id}`)
                if (!newPerson || !row.state) {
                    continue
                }
                const newState = rewriteStatePersonId(
                    row.state,
                    newPerson.personId,
                    newPerson.version,
                    row.id,
                    onlyNullAnchor
                )
                if (!newState) {
                    continue
                }
                updates.push({ id: row.id, personId: newPerson.personId, state: newState })
            }

            if (updates.length > 0) {
                const result = await client.query(
                    `UPDATE cyclotron_jobs cj
                     SET person_id = u.person_id, state = u.state, scheduled = NOW()
                     FROM (
                         SELECT unnest($1::uuid[]) AS id, unnest($2::text[]) AS person_id, unnest($3::bytea[]) AS state
                     ) u
                     WHERE cj.id = u.id AND cj.status = 'available'`,
                    [updates.map((u) => u.id), updates.map((u) => u.personId), updates.map((u) => u.state)]
                )
                updatedCount = result.rowCount ?? 0
            }
            await client.query('COMMIT')
            if (updatedCount > 0) {
                if (onlyNullAnchor) {
                    counterHogflowMatcherFirstMapping.labels({ outcome: 'filled' }).inc(updatedCount)
                } else {
                    counterHogflowMatcherJobsRekeyedOnMove.inc(updatedCount)
                }
            }
        } catch (err) {
            await client.query('ROLLBACK').catch(() => {})
            throw err
        } finally {
            client.release()
        }
        if (pendingWakes.length > 0) {
            await this.recordPendingWakes(pendingWakes)
        }
    }

    public override async start(): Promise<void> {
        await super.start()
        await this.refreshWatcherState().catch((err) => {
            logger.error('⚠️', 'Initial conversion-watcher team refresh failed; gating on flows alone', { err })
            captureException(err)
        })
        this.watcherTeamsRefreshTimer = setInterval(() => {
            void this.refreshWatcherState().catch((err) => {
                logger.error('⚠️', 'Failed to refresh teams with live conversion watchers', { err })
                captureException(err)
            })
        }, WATCHER_TEAMS_REFRESH_RETRY_MS)
        this.watcherTeamsRefreshTimer.unref()
        await Promise.all([
            this.kafkaConsumer.connect(this.eventsBatchHandler('cdpHogflowSubscriptionMatcher.handleEachBatch')),
            this.personKafkaConsumer.connect(async (messages) => {
                return await instrumentFn('cdpHogflowSubscriptionMatcher.handlePersonBatch', async () => {
                    return { backgroundTask: this.processBatch(await this._parsePersonBatch(messages), 'person') }
                })
            }),
            this.internalEventsKafkaConsumer.connect(async (messages) => {
                return await instrumentFn('cdpHogflowSubscriptionMatcher.handleInternalEventsBatch', async () => {
                    const { resumes, rest } = this._splitStepResumes(messages)
                    const events = await this._parseInternalEventsBatch(rest)
                    return {
                        backgroundTask: Promise.all([
                            this.processBatch(events, 'internal_events'),
                            this.processStepResumes(resumes),
                        ]).then(() => undefined),
                    }
                })
            }),
            this.personDistinctIdKafkaConsumer.connect(async (messages) => {
                return await instrumentFn('cdpHogflowSubscriptionMatcher.handlePersonDistinctIdBatch', () =>
                    Promise.resolve({
                        backgroundTask: this.processMoveBatch(this._parsePersonDistinctIdBatch(messages)),
                    })
                )
            }),
            this.realtimeOnlyEventsKafkaConsumer?.connect(
                this.eventsBatchHandler('cdpHogflowSubscriptionMatcher.handleRealtimeOnlyEventsBatch')
            ),
            this.cohortMembershipKafkaConsumer.connect(async (messages) => {
                return await instrumentFn('cdpHogflowSubscriptionMatcher.handleCohortMembershipBatch', async () => ({
                    backgroundTask: this.processBatch(
                        await this._parseCohortMembershipBatch(messages),
                        'cohort_membership'
                    ),
                }))
            }),
        ])
    }

    private eventsBatchHandler(
        instrumentKey: string
    ): (messages: Message[]) => Promise<{ backgroundTask: Promise<void> }> {
        return async (messages) =>
            await instrumentFn(instrumentKey, async () => ({
                backgroundTask: this.eventWakes.add(this.stampArrival(await this._parseKafkaBatch(messages))),
            }))
    }

    private stampArrival(invocationGlobals: HogFunctionInvocationGlobals[]): HogFunctionInvocationGlobals[] {
        const arrivedAt = new Date(Date.now())
        for (const globals of invocationGlobals) {
            this.eventArrivals.set(globals, arrivedAt)
        }
        return invocationGlobals
    }

    public override async stop(): Promise<void> {
        logger.info('💤', `Stopping ${this.name}...`)
        if (this.watcherTeamsRefreshTimer) {
            clearInterval(this.watcherTeamsRefreshTimer)
        }
        this.eventWakes.flush()
        await Promise.all([
            this.kafkaConsumer.disconnect(),
            this.personKafkaConsumer.disconnect(),
            this.internalEventsKafkaConsumer.disconnect(),
            this.personDistinctIdKafkaConsumer.disconnect(),
            this.realtimeOnlyEventsKafkaConsumer?.disconnect(),
            this.cohortMembershipKafkaConsumer.disconnect(),
        ])
        await this.cyclotronPool.end()
        await super.stop()
        logger.info('💤', `${this.name} stopped!`)
    }

    public isHealthy(): HealthCheckResult {
        const results = [
            this.kafkaConsumer.isHealthy(),
            this.personKafkaConsumer.isHealthy(),
            this.internalEventsKafkaConsumer.isHealthy(),
            this.personDistinctIdKafkaConsumer.isHealthy(),
            ...(this.realtimeOnlyEventsKafkaConsumer ? [this.realtimeOnlyEventsKafkaConsumer.isHealthy()] : []),
            this.cohortMembershipKafkaConsumer.isHealthy(),
        ]
        return results.find((r) => r.status !== 'ok') ?? results[0]
    }
}

function parseEvent(message: Message): RawClickHouseEvent {
    return parseJSON(message.value!.toString()) as RawClickHouseEvent
}

function isMatchableEvent(clickHouseEvent: RawClickHouseEvent): boolean {
    if (!clickHouseEvent.person_id && !clickHouseEvent.distinct_id) {
        counterHogflowMatcherEventSkipped.labels({ reason: 'no_identifiers' }).inc()
        return false
    }
    if (clickHouseEvent.event === COHORT_MEMBERSHIP_CHANGED_EVENT) {
        counterHogflowMatcherEventSkipped.labels({ reason: 'reserved_event_name' }).inc()
        return false
    }
    return true
}

function convertClickhousePersonToWakeGlobals(
    data: ClickHousePerson,
    team: Team,
    siteUrl: string
): HogFunctionInvocationGlobals {
    const projectUrl = `${siteUrl}/project/${team.id}`
    const properties = parseJSON(data.properties) as Record<string, any>
    const person: CyclotronPerson = {
        id: data.id,
        properties,
        name: getPersonDisplayName(team, data.id, properties),
        url: `${projectUrl}/person/${encodeURIComponent(data.id)}`,
    }
    return {
        project: { id: team.id, name: team.name, url: projectUrl },
        event: {
            uuid: new UUIDT().toString(),
            event: '$person_updated',
            distinct_id: '',
            properties: {},
            timestamp: data.timestamp,
            url: person.url,
            elements_chain: '',
        },
        person,
    }
}

type IndexedBatch = {
    teamIds: number[]
    distinctTeamIds: number[]
    distinctIds: string[]
    personTeamIds: number[]
    personIds: string[]
    byDistinctId: Map<string, HogFunctionInvocationGlobals[]>
    byPersonId: Map<string, HogFunctionInvocationGlobals[]>
}

function exitsOnConversion(hogflow: HogFlow): boolean {
    return (
        hogflow.exit_condition === 'exit_on_conversion' ||
        hogflow.exit_condition === 'exit_on_trigger_not_matched_or_conversion'
    )
}

const actionableFlows = new WeakMap<HogFlow, boolean>()

function hasWaitUntilOrConversion(hogflow: HogFlow): boolean {
    let actionable = actionableFlows.get(hogflow)
    if (actionable === undefined) {
        actionable =
            hogflow.actions.some((a: HogFlowAction) => a.type === 'wait_until_condition') || hasConversionGoal(hogflow)
        actionableFlows.set(hogflow, actionable)
    }
    return actionable
}

function hasConversionGoal(hogflow: HogFlow): boolean {
    if (hogflow.conversion?.filters?.length) {
        return true
    }
    const conversionEvents = hogflow.conversion?.events
    return Array.isArray(conversionEvents) && conversionEvents.length > 0
}

function goalAdmitsEventName(hogflow: HogFlow, eventName: string): boolean {
    if (hogflow.conversion?.filters?.length) {
        return true
    }
    return (hogflow.conversion?.events ?? [])
        .filter(hasEventOrActionTarget)
        .some((eventConfig) => !rejectsEventName(eventConfig.filters, eventName))
}

function toMillis(value: HogFlow['updated_at']): number | null {
    if (value === undefined || value === null) {
        return null
    }
    const millis = value instanceof Date ? value.getTime() : typeof value === 'number' ? value : Date.parse(value)
    return Number.isFinite(millis) ? millis : null
}

function readsPerson(bytecode: unknown): boolean {
    return Array.isArray(bytecode) && bytecode.includes('person')
}

function flowCallsRandom(flow: HogFlow): boolean {
    const waits = flow.actions.flatMap((action: HogFlowAction) =>
        action.type === 'wait_until_condition'
            ? [
                  action.config.condition?.filters?.bytecode,
                  ...(action.config.events ?? []).map((entry) => entry.filters?.bytecode),
              ]
            : []
    )
    const goals = (flow.conversion?.events ?? []).map((entry) => entry.filters?.bytecode)
    return [...waits, ...goals, flow.conversion?.bytecode].some(callsRandom)
}

async function couldConvert(flows: HogFlow[], filterGlobals: FilterGlobals, spent: () => boolean): Promise<boolean> {
    for (const flow of flows) {
        const goal = pinConversionGoal(flow)
        if (spent() || (goal && [goal.properties, ...(goal.events ?? [])].some(callsRandom))) {
            return true
        }
        if (goal && (await matchesPinnedGoal(goal, filterGlobals, flow.id))) {
            return true
        }
    }
    return false
}

async function couldMatchPinnedGoals(
    entries: PinnedGoalEntry[],
    eventName: string,
    filterGlobals: FilterGlobals,
    eventsOnly: boolean,
    spent: () => boolean
): Promise<boolean> {
    for (const entry of entries) {
        if (spent()) {
            return true
        }
        if (entry.eventNames && !entry.eventNames.has(eventName)) {
            continue
        }
        if ([entry.goal.properties, ...(entry.goal.events ?? [])].some(callsRandom)) {
            return true
        }
        const goal: PinnedConversionGoal = eventsOnly
            ? { events: entry.goal.events?.filter((bytecode: unknown) => !readsPerson(bytecode)) }
            : entry.goal
        if (await matchesPinnedGoal(goal, filterGlobals, entry.functionId)) {
            return true
        }
    }
    return false
}

const currentGoalEntries = new WeakMap<HogFlow, PinnedGoalEntry | null>()

function currentGoalEntry(flow: HogFlow): PinnedGoalEntry | null {
    let entry = currentGoalEntries.get(flow)
    if (entry === undefined) {
        const goal = pinConversionGoal(flow)
        entry = goal
            ? { functionId: flow.id, goal, key: stableStringify(goal), eventNames: goalEventNames(flow) }
            : null
        currentGoalEntries.set(flow, entry)
    }
    return entry
}

function goalEventNames(flow: HogFlow): Set<string> | null {
    if (flow.conversion?.filters?.length) {
        return null
    }
    const names = new Set<string>()
    for (const eventConfig of (flow.conversion?.events ?? []).filter(hasEventOrActionTarget)) {
        const bytecode = eventConfig.filters?.bytecode
        if (!Array.isArray(bytecode) || bytecode.length === 0) {
            continue
        }
        if (eventConfig.filters?.actions?.length || !Array.isArray(eventConfig.filters?.events)) {
            return null
        }
        for (const eventFilter of eventConfig.filters.events) {
            if (eventFilter.type !== 'events' || eventFilter.id == null) {
                return null
            }
            names.add(String(eventFilter.id))
        }
    }
    return names
}

function stableStringify(value: unknown): string {
    if (Array.isArray(value)) {
        return `[${value.map(stableStringify).join(',')}]`
    }
    if (value && typeof value === 'object') {
        const object = value as Record<string, unknown>
        return `{${Object.keys(object)
            .sort()
            .map((key) => `${JSON.stringify(key)}:${stableStringify(object[key])}`)
            .join(',')}}`
    }
    return JSON.stringify(value) ?? 'null'
}

async function matchesPinnedGoal(
    goal: PinnedConversionGoal,
    filterGlobals: FilterGlobals,
    hogFlowId: string
): Promise<'property' | 'event' | null> {
    const context = { hogFlowId }
    if (goal.properties?.length && (await runFilterBytecode(goal.properties, filterGlobals, context))) {
        return 'property'
    }
    for (const bytecode of goal.events ?? []) {
        if (await runFilterBytecode(bytecode, filterGlobals, context)) {
            return 'event'
        }
    }
    return null
}

function indexBatch(invocationGlobals: HogFunctionInvocationGlobals[]): IndexedBatch {
    const teamIds = new Set<number>()
    const distinctTeamIds: number[] = []
    const distinctIds: string[] = []
    const personTeamIds: number[] = []
    const personIds: string[] = []
    const byDistinctId = new Map<string, HogFunctionInvocationGlobals[]>()
    const byPersonId = new Map<string, HogFunctionInvocationGlobals[]>()

    for (const globals of invocationGlobals) {
        const teamId = globals.project.id
        teamIds.add(teamId)

        const distinctId = globals.event.distinct_id
        if (distinctId) {
            const key = `${teamId}:${distinctId}`
            if (!byDistinctId.has(key)) {
                distinctTeamIds.push(teamId)
                distinctIds.push(distinctId)
            }
            pushToMap(byDistinctId, key, globals)
        }
        const personId = globals.person?.id
        if (personId) {
            const key = `${teamId}:${personId}`
            if (!byPersonId.has(key)) {
                personTeamIds.push(teamId)
                personIds.push(personId)
            }
            pushToMap(byPersonId, key, globals)
        }
    }

    return {
        teamIds: [...teamIds],
        distinctTeamIds,
        distinctIds,
        personTeamIds,
        personIds,
        byDistinctId,
        byPersonId,
    }
}

function pushToMap<K, V>(map: Map<K, V[]>, key: K, value: V): void {
    const existing = map.get(key)
    if (existing) {
        existing.push(value)
    } else {
        map.set(key, [value])
    }
}

function collectCandidateGlobals(
    candidate: Pick<ParkedCandidate, 'teamId' | 'distinctId' | 'personId'>,
    byDistinctId: Map<string, HogFunctionInvocationGlobals[]>,
    byPersonId: Map<string, HogFunctionInvocationGlobals[]>
): HogFunctionInvocationGlobals[] {
    const seen = new Set<HogFunctionInvocationGlobals>()
    if (candidate.distinctId) {
        for (const g of byDistinctId.get(`${candidate.teamId}:${candidate.distinctId}`) ?? []) {
            seen.add(g)
        }
    }
    if (candidate.personId) {
        for (const g of byPersonId.get(`${candidate.teamId}:${candidate.personId}`) ?? []) {
            seen.add(g)
        }
    }
    return [...seen]
}

function rewriteStatePersonId(
    stateBuffer: Buffer,
    newPersonId: string,
    newVersion: number,
    jobId: string,
    fillingNullAnchor = false
): Buffer | null {
    try {
        const parsed = parseJSON(stateBuffer.toString('utf-8'))
        const appliedVersion = parsed.state?.personIdRepointVersion ?? 0
        if (!fillingNullAnchor && newVersion <= appliedVersion) {
            return null
        }
        parsed.state = {
            ...parsed.state,
            personId: newPersonId,
            personIdRepointed: true,
            personIdRepointVersion: newVersion,
        }
        if (parsed.state.currentAction) {
            parsed.state.currentAction = fillingNullAnchor
                ? { ...parsed.state.currentAction, anchorWake: true }
                : { ...parsed.state.currentAction, rekeyWake: true }
        }
        return Buffer.from(JSON.stringify(parsed))
    } catch (err) {
        logger.warn('Failed to parse state during distinct_id-move re-key', { jobId, err })
        return null
    }
}

type WaitUntilConditionAction = Extract<HogFlowAction, { type: 'wait_until_condition' }>

function eventsOnlyWait(wait: WaitUntilConditionAction): WaitUntilConditionAction {
    return {
        ...wait,
        config: {
            ...wait.config,
            condition: { filters: null },
            events: wait.config.events?.filter((eventConfig) => !readsPerson(eventConfig.filters?.bytecode)),
        },
    }
}

async function evaluateWaitWake(
    wait: WaitUntilConditionAction,
    candidateGlobals: HogFunctionInvocationGlobals[],
    filterGlobalsFor: (g: HogFunctionInvocationGlobals) => FilterGlobals,
    source: WakeSource,
    hogFlowId: string
): Promise<PendingWakeWrite['wakes'][string] | null> {
    if (source === 'person' && conditionNeedsRunGlobals(wait)) {
        return { kind: 'recheck' }
    }
    const matches: WaitMatchEvent[] = []
    for (const globals of candidateGlobals) {
        if (
            matches[0]?.eventUuid !== globals.event.uuid &&
            (await matchesWaitUntilCondition(wait, filterGlobalsFor(globals), { hogFlowId, actionId: wait.id }))
        ) {
            matches.push(waitMatchEvent(globals))
            if (matches.length === 2) {
                break
            }
        }
    }
    if (matches.length === 0) {
        return null
    }
    return { kind: 'match', ...matches[0], next: matches[1] ?? null }
}

function withNextMatch(
    kept: PendingWakeWrite['wakes'][string],
    wake: PendingWakeWrite['wakes'][string]
): PendingWakeWrite['wakes'][string] | undefined {
    if (kept.next || wake.kind !== 'match') {
        return undefined
    }
    const later = [wake, wake.next].find((m) => m && m.eventUuid !== kept.eventUuid)
    if (!later) {
        return undefined
    }
    const { at: _at, ...match } = kept as PendingWakeEntry
    return {
        ...match,
        next: { eventName: later.eventName, eventUuid: later.eventUuid, eventTimestamp: later.eventTimestamp },
    }
}

function waitMatchEvent(globals: HogFunctionInvocationGlobals): WaitMatchEvent {
    return { eventName: globals.event.event, eventUuid: globals.event.uuid, eventTimestamp: globals.event.timestamp }
}

type MatchOutcome = { state: Buffer; wake: boolean }

function applyMatchToState(stateBuffer: Buffer, m: MatchedJob): MatchOutcome | null {
    try {
        const parsed = parseJSON(stateBuffer.toString('utf-8'))
        const updatedState: HogFlowInvocationContext = { ...parsed.state }

        let changed = false
        let wake = false

        if (m.stepMatched) {
            const match = matchNotFromTrigger(updatedState, m, m.nextMatch)
            if (!match) {
                counterWaitWakeByTriggerEventIgnored.labels({ path: 'parked' }).inc()
            } else if (updatedState.currentAction) {
                updatedState.currentAction = {
                    ...updatedState.currentAction,
                    eventMatched: true,
                    eventMatchedEvent: match.eventName,
                    eventMatchedEventUuid: match.eventUuid,
                    eventMatchedEventTimestamp: match.eventTimestamp,
                }
                changed = true
                wake = true
            } else {
                logger.warn('Skipping eventMatched: no currentAction in state', { jobId: m.id })
            }
        }

        if (m.recheckMatched && !m.stepMatched) {
            if (updatedState.currentAction) {
                updatedState.currentAction = { ...updatedState.currentAction, recheckWake: true }
                changed = true
                wake = true
            }
        }

        if (m.conversionMatched && m.exitsOnConversion) {
            updatedState.conversionMatched = true
            changed = true
            wake = true
        }

        if (!changed) {
            return null
        }
        parsed.state = updatedState
        return { state: Buffer.from(JSON.stringify(parsed)), wake }
    } catch (err) {
        logger.warn('Failed to parse state during match', { jobId: m.id, err })
        return null
    }
}
