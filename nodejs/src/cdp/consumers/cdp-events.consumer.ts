import { Message } from 'node-rdkafka'

import { KafkaConsumerInterface, createKafkaConsumer } from '~/common/kafka/consumer'
import { instrumentFn, instrumented } from '~/common/tracing/tracing-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { convertToHogFunctionInvocationGlobals } from '../../cdp/utils'
import { HealthCheckResult, PluginsServerConfig, RawClickHouseEvent, Team } from '../../types'
import { CDP_EVENTS_DLQ_OUTPUT } from '../outputs/outputs'
import { CdpDeadLetterService } from '../services/dead-letter/cdp-dead-letter.service'
import { HogFlowInvocationPipeline } from '../services/hog-flow-invocation-pipeline.service'
import { HogFunctionInvocationPipeline } from '../services/hog-function-invocation-pipeline.service'
import { JobQueue } from '../services/job-queue/job-queue.interface'
import { CyclotronJobInvocation, HogFunctionInvocationGlobals, HogFunctionType, HogFunctionTypeType } from '../types'
import { filteredMetric, rejectsEventName } from '../utils/hog-function-filtering'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'
import {
    EventNameGate,
    buildEventNameGate,
    filteredFlowMetric,
    runsOnEvents,
    triggersOnEvents,
} from './event-name-gate'
import { parseBatch, readEventNameHeader, readTeamIdHeader } from './message-parsing'
import {
    counterEventNameSource,
    counterParseError,
    counterTeamIdHeaderMismatch,
    counterTeamIdSource,
    counterUnmatchedEventName,
    counterUnmatchedEventNameInvoked,
} from './metrics'
import { PUSH_NOTIFICATION_OPENED_EVENT, buildPushOpenedMetric } from './push-open-tracking'

const isEventObject = (value: unknown): value is RawClickHouseEvent =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

type TeamWithEventNameGate = { team: Team; gate: EventNameGate }

const rejectsEventNameSafely = (filters: HogFunctionType['filters'], eventName: string): boolean => {
    try {
        return rejectsEventName(filters, eventName)
    } catch {
        return false
    }
}

export class CdpEventsConsumer<
    TConfig extends PluginsServerConfig = PluginsServerConfig,
> extends CdpConsumerBase<TConfig> {
    protected name = 'CdpEventsConsumer'
    protected hogTypes: HogFunctionTypeType[] = ['destination']
    protected hogQueue: JobQueue
    protected hogflowQueue: JobQueue
    protected kafkaConsumer: KafkaConsumerInterface

    private hogFunctionPipeline: HogFunctionInvocationPipeline
    private hogFlowPipeline: HogFlowInvocationPipeline
    private deadLetterService: CdpDeadLetterService
    private messageByGlobals = new WeakMap<HogFunctionInvocationGlobals, Message>()
    private rejectedByName = new WeakSet<HogFunctionInvocationGlobals>()

    constructor(
        config: TConfig,
        deps: CdpConsumerBaseDeps,
        jobQueues: { hogQueue: JobQueue; hogflowQueue: JobQueue },
        topic: string = config.CDP_EVENTS_CONSUMER_TOPIC,
        groupId: string = config.CDP_EVENTS_CONSUMER_GROUP_ID
    ) {
        super(config, deps)
        this.hogQueue = jobQueues.hogQueue
        this.hogflowQueue = jobQueues.hogflowQueue
        this.kafkaConsumer = createKafkaConsumer({ groupId, topic })
        this.deadLetterService = new CdpDeadLetterService(config, {
            outputs: this.outputs,
            output: CDP_EVENTS_DLQ_OUTPUT,
            consumerGroup: groupId,
            resolveMessage: (globals) => this.messageByGlobals.get(globals),
        })
        this.hogFunctionPipeline = new HogFunctionInvocationPipeline(config, {
            hogFunctionManager: this.hogFunctionManager,
            hogInputsService: this.hogInputsService,
            hogWatcher: this.hogWatcher,
            hogWatcherMirror: this.hogWatcherMirror,
            hogMasker: this.hogMasker,
            hogFunctionMonitoringService: this.hogFunctionMonitoringService,
            cdpUsageReporter: this.cdpUsageReporter,
            quotaLimiting: deps.quotaLimiting,
            redis: this.redis,
            valkeyShadow: this.valkeyShadow,
            deadLetterService: this.deadLetterService,
        })
        this.hogFlowPipeline = new HogFlowInvocationPipeline(config, {
            hogFlowManager: this.hogFlowManager,
            hogFlowExecutor: this.hogFlowExecutor,
            hogWatcher: this.hogWatcher,
            hogWatcherMirror: this.hogWatcherMirror,
            hogMasker: this.hogMasker,
            hogFunctionMonitoringService: this.hogFunctionMonitoringService,
            workflowsActivationReporter: this.workflowsActivationReporter,
            quotaLimiting: deps.quotaLimiting,
            redis: this.redis,
            valkeyShadow: this.valkeyShadow,
            deadLetterService: this.deadLetterService,
        })
    }

    public async processBatch(
        invocationGlobals: HogFunctionInvocationGlobals[],
        beforeQueue?: () => Promise<void>
    ): Promise<{ backgroundTask: Promise<any>; invocations: CyclotronJobInvocation[] }> {
        if (!invocationGlobals.length) {
            await beforeQueue?.()
            return { backgroundTask: this.flushMonitoring(), invocations: [] }
        }

        await this.groupsManager.addGroupsToGlobalsList(invocationGlobals)

        const [hogBuild, hogflowBuild] = await Promise.all([
            this.hogFunctionPipeline.buildInvocationsWithRelease(invocationGlobals, {
                hogTypes: this.hogTypes,
                filterFn: runsOnEvents,
                invocationFilterFn: (fn, globals) => {
                    if (!rejectsEventNameSafely(fn.filters, globals.event.event)) {
                        return true
                    }
                    this.hogFunctionMonitoringService.queueAppMetric(filteredMetric(fn), 'hog_function')
                    return false
                },
            }),
            this.hogFlowPipeline.buildInvocationsWithRelease(invocationGlobals, {
                eligibilityFn: (flow, globals) => {
                    if (!triggersOnEvents(flow)) {
                        return false
                    }
                    if (!rejectsEventNameSafely(flow.trigger.filters, globals.event.event)) {
                        return true
                    }
                    this.hogFunctionMonitoringService.queueAppMetric(filteredFlowMetric(flow), 'hog_flow')
                    return false
                },
            }),
        ])
        const hogInvocations = hogBuild.invocations
        const hogflowInvocations = hogflowBuild.invocations
        if (!this.config.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES) {
            this.countInvokedAfterNameRejection(invocationGlobals, [
                ...hogInvocations.map((invocation) => invocation.state.globals.event.uuid),
                ...hogflowInvocations.flatMap((invocation) => invocation.state?.event.uuid ?? []),
            ])
        }

        const invocationsToBeQueued = [...hogInvocations, ...hogflowInvocations]

        try {
            await beforeQueue?.()
        } catch (error) {
            await Promise.all([hogBuild.release(), hogflowBuild.release()])
            throw error
        }

        for (const invocation of invocationsToBeQueued) {
            this.invocationResultsService.invocationResultsRowsService.queueLifecycleRow(invocation, 'running')
        }

        await this.trackPushNotificationOpens(invocationGlobals)

        return {
            backgroundTask: Promise.all([
                instrumentFn({ key: 'cdp.background_task.queue_hog_invocations', sendException: false }, () =>
                    this.hogQueue.queueInvocations(hogInvocations)
                ),
                instrumentFn({ key: 'cdp.background_task.queue_hogflow_invocations', sendException: false }, () =>
                    this.hogflowQueue.queueInvocations(hogflowInvocations)
                ),
                this.flushMonitoring(),
                instrumentFn({ key: 'cdp.background_task.lifecycle_running_flush', sendException: false }, () =>
                    this.invocationResultsService.invocationResultsRowsService.flush()
                ),
            ]),
            invocations: [...hogInvocations, ...hogflowInvocations],
        }
    }

    private flushMonitoring(): Promise<void> {
        return instrumentFn({ key: 'cdp.background_task.monitoring_flush', sendException: false }, async () => {
            try {
                await this.hogFunctionMonitoringService.flush()
            } catch (err) {
                captureException(err)
                logger.error('🔴', 'Error producing queued messages for monitoring', { err })
            }
        })
    }

    private async trackPushNotificationOpens(globals: HogFunctionInvocationGlobals[]): Promise<void> {
        const opens = globals.filter((g) => g.event.event === PUSH_NOTIFICATION_OPENED_EVENT)
        if (!opens.length) {
            return
        }
        try {
            const teamIds = Array.from(new Set(opens.map((g) => g.project.id)))
            const flowsByTeam = await this.hogFlowManager.getHogFlowsForTeams(teamIds)
            for (const g of opens) {
                const workflowId = g.event.properties['$notification_workflow_id']
                if (typeof workflowId !== 'string') {
                    continue
                }
                const flow = (flowsByTeam[g.project.id] ?? []).find((f) => f.id === workflowId) ?? null
                const metric = buildPushOpenedMetric(g.event.properties, g.project.id, flow)
                if (metric) {
                    this.hogFunctionMonitoringService.queueAppMetric(metric, 'hog_flow')
                }
            }
        } catch (error) {
            logger.error('[CdpEventsConsumer] Failed to track push notification opens', { error })
        }
    }

    private countInvokedAfterNameRejection(globalsList: HogFunctionInvocationGlobals[], invokedUuids: string[]): void {
        const rejected = new Set(globalsList.filter((g) => this.rejectedByName.has(g)).map((g) => g.event.uuid))
        if (!rejected.size) {
            return
        }
        const invoked = new Set(invokedUuids.filter((uuid) => rejected.has(uuid)))
        counterUnmatchedEventNameInvoked.inc(invoked.size)
    }

    @instrumented('cdpConsumer.handleEachBatch.parseKafkaMessages')
    public async _parseKafkaBatch(messages: Message[]): Promise<HogFunctionInvocationGlobals[]> {
        const park =
            (step: 'parse' | 'lookup') =>
            (message: Message, error: string): boolean =>
                this.deadLetterService.recordMessageFailure(message, { step, error })
        const skip = this.config.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES
        const gates = new Map<number, EventNameGate>()
        const skippedMetrics: EventNameGate[] = []
        const invocationGlobals = await parseBatch<TeamWithEventNameGate>(messages, {
            errorLog: 'Error parsing message',
            parse: (message) => {
                const parseEvent = (): RawClickHouseEvent => {
                    const clickHouseEvent = parseJSON(message.value!.toString())
                    if (!isEventObject(clickHouseEvent)) {
                        throw new Error('not_an_event')
                    }
                    return clickHouseEvent
                }
                const buildGlobals = (team: Team, clickHouseEvent: RawClickHouseEvent) => {
                    const globals = convertToHogFunctionInvocationGlobals(clickHouseEvent, team, this.config.SITE_URL)
                    this.messageByGlobals.set(globals, message)
                    return globals
                }

                const headerTeamId = readTeamIdHeader(message)
                if (headerTeamId !== null) {
                    counterTeamIdSource.labels({ source: 'header' }).inc()
                    const headerEventName = readEventNameHeader(message)
                    counterEventNameSource.labels({ source: headerEventName === null ? 'none' : 'header' }).inc()
                    return {
                        teamId: headerTeamId,
                        toGlobals: ({ team, gate }) => {
                            const rejected = headerEventName !== null && !gate.admits(headerEventName)
                            if (rejected) {
                                counterUnmatchedEventName.labels({ skipped: String(skip) }).inc()
                                if (skip) {
                                    skippedMetrics.push(gate)
                                    return null
                                }
                            }
                            const clickHouseEvent = parseEvent()
                            if (clickHouseEvent.team_id !== headerTeamId) {
                                counterTeamIdHeaderMismatch.inc()
                                throw new Error('team_id_header_mismatch')
                            }
                            const globals = buildGlobals(team, clickHouseEvent)
                            if (rejected) {
                                this.rejectedByName.add(globals)
                            }
                            return globals
                        },
                    }
                }

                counterTeamIdSource.labels({ source: 'body' }).inc()
                const clickHouseEvent = parseEvent()
                return {
                    teamId: clickHouseEvent.team_id,
                    toGlobals: ({ team }) => buildGlobals(team, clickHouseEvent),
                }
            },
            loadTeam: (teamId) => this.loadTeamWithEventNameGate(teamId, gates),
            onInvalidTeamId: () => counterParseError.labels({ error: 'invalid_team_id' }).inc(),
            onError: park('parse'),
            parkLookupError: park('lookup'),
        })
        for (const gate of skippedMetrics) {
            const { hogFunctions, hogFlows } = gate.filteredMetrics()
            this.hogFunctionMonitoringService.queueAppMetrics(hogFunctions, 'hog_function')
            this.hogFunctionMonitoringService.queueAppMetrics(hogFlows, 'hog_flow')
        }
        return invocationGlobals
    }

    private async loadTeamWithEventNameGate(
        teamId: number,
        gates: Map<number, EventNameGate>
    ): Promise<TeamWithEventNameGate | null> {
        const work = await this.loadTeamWork(teamId, this.hogTypes)
        if (!work) {
            return null
        }
        const gate =
            gates.get(teamId) ??
            buildEventNameGate({
                hogFunctions: work.hogFunctions,
                hogFlows: work.hogFlows,
                alsoAdmitted: work.hogFlows.length ? [PUSH_NOTIFICATION_OPENED_EVENT] : [],
            })
        gates.set(teamId, gate)
        return { team: work.team, gate }
    }

    protected async startQueueProducers(): Promise<void> {
        await Promise.all([this.hogQueue.startAsProducer(), this.hogflowQueue.startAsProducer()])
    }

    protected async stopQueueProducers(): Promise<void> {
        await Promise.all([this.hogQueue.stopProducer(), this.hogflowQueue.stopProducer()])
    }

    public override async start(): Promise<void> {
        await super.start()
        await this.startQueueProducers()
        await this.deadLetterService.checkTopic()
        await this.kafkaConsumer.connect(async (messages) => {
            logger.info('🔁', `${this.name} - handling batch`, {
                size: messages.length,
            })

            return await instrumentFn('cdpConsumer.handleEachBatch', async () => {
                const invocationGlobals = await this._parseKafkaBatch(messages)
                const { backgroundTask } = await this.processBatch(invocationGlobals, () =>
                    this.deadLetterService.produceForBatch(messages)
                )

                return { backgroundTask }
            })
        })
    }

    public override async stop(): Promise<void> {
        logger.info('💤', 'Stopping consumer...')
        await this.kafkaConsumer.disconnect()
        logger.info('💤', 'Stopping job queues...')
        await this.stopQueueProducers()
        await super.stop()
        logger.info('💤', 'Consumer stopped!')
    }

    public isHealthy(): HealthCheckResult {
        return this.kafkaConsumer.isHealthy()
    }
}
