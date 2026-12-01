import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'

import { KafkaConsumerInterface, createKafkaConsumer } from '~/common/kafka/consumer'
import type { RdKafkaConsumerConfig } from '~/common/kafka/consumer/consumer-v1'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { logger } from '~/common/utils/logger'

import { HealthCheckResult, PluginsServerConfig } from '../../types'
import type { InvocationFailureSink } from '../services/dead-letter/cdp-dead-letter.service'
import {
    DeadLetterRecord,
    SourceKind,
    partitionReplayFailures,
    readDeadLetterRecord,
    readParkedEvent,
    replayTargetIds,
    replayTargetKinds,
} from '../services/dead-letter/replay-policy'
import { HogFlowInvocationPipeline } from '../services/hog-flow-invocation-pipeline.service'
import { HogFunctionInvocationPipeline } from '../services/hog-function-invocation-pipeline.service'
import { JobQueue } from '../services/job-queue/job-queue.interface'
import { HogFunctionInvocationGlobals, HogFunctionTypeType, InvocationBuildFailure } from '../types'
import { convertToHogFunctionInvocationGlobals } from '../utils'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'
import { runsOnEvents, triggersOnEvents } from './event-name-gate'

const counterReplayRecords = new Counter({
    name: 'cdp_dlq_replay_records_total',
    help: 'A dead-letter record was read by the replay worker',
    labelNames: ['outcome'],
})

const counterReplayInvocations = new Counter({
    name: 'cdp_dlq_replay_invocations_total',
    help: 'An invocation was rebuilt and queued by the replay worker',
})

const TEAM_MISSING = 'team_missing'

const REPLAY_GROUP_ID = 'cdp-dlq-replay'

class ReplayFailureCollector implements InvocationFailureSink {
    public failures: InvocationBuildFailure[] = []
    public failedEvents = new Set<HogFunctionInvocationGlobals>()

    public recordBuildFailures(globals: HogFunctionInvocationGlobals, failures: InvocationBuildFailure[]): void {
        this.failures.push(...failures)
        if (failures.length) {
            this.failedEvents.add(globals)
        }
    }

    public recordProcessFailure(): boolean {
        return false
    }

    public clear(): void {
        this.failures = []
        this.failedEvents = new Set()
    }
}

export interface CdpDlqReplayCounts {
    replayed: number
    queued: number
}

export class CdpDlqReplayConsumer extends CdpConsumerBase<PluginsServerConfig> {
    protected name = 'CdpDlqReplayConsumer'
    protected hogTypes: HogFunctionTypeType[] = ['destination']

    private kafkaConsumer: KafkaConsumerInterface
    private hogFunctionPipeline: HogFunctionInvocationPipeline
    private hogFlowPipeline: HogFlowInvocationPipeline
    private buildFailures = new ReplayFailureCollector()

    public readonly counts: CdpDlqReplayCounts = { replayed: 0, queued: 0 }

    constructor(
        config: PluginsServerConfig,
        deps: CdpConsumerBaseDeps,
        private jobQueues: { hogQueue: JobQueue; hogflowQueue: JobQueue }
    ) {
        super(config, deps)

        this.kafkaConsumer = createKafkaConsumer({ groupId: REPLAY_GROUP_ID, topic: config.CDP_DLQ_REPLAY_TOPIC }, {
            'auto.offset.reset': 'earliest',
        } as RdKafkaConsumerConfig)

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
            deadLetterService: this.buildFailures,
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
            deadLetterService: this.buildFailures,
        })
    }

    public async replayBatch(messages: Message[]): Promise<void> {
        this.buildFailures.clear()
        const selected: { message: Message; record: DeadLetterRecord }[] = []
        for (const message of messages) {
            const record = readDeadLetterRecord(message)
            if (!record) {
                throw new Error(
                    `Dead-letter record at ${message.topic}:${message.partition}:${message.offset} has no ` +
                        'dlq_step header, so there is nothing to rebuild from it'
                )
            }
            selected.push({ message, record })
        }
        if (!selected.length) {
            return
        }

        const eventKey = (globals: HogFunctionInvocationGlobals): string =>
            `${globals.project.id}:${globals.event.uuid}`
        const parkedByKey = new Map<string, { globals: HogFunctionInvocationGlobals; value: Buffer }[]>()
        const targetsByEvent = new Map<HogFunctionInvocationGlobals, Set<string> | null>()
        const kindsByEvent = new Map<HogFunctionInvocationGlobals, Set<SourceKind> | null>()
        const globalsList: HogFunctionInvocationGlobals[] = []

        const resolved = await Promise.all(selected.map(({ message }) => this.toGlobals(message)))

        let teamMissing = 0
        for (const [index, { message, record }] of selected.entries()) {
            const globals = resolved[index]
            if (globals === TEAM_MISSING) {
                teamMissing += 1
                continue
            }
            if (!globals) {
                throw new Error(
                    `Could not rebuild an event from ${message.topic}:${message.partition}:${message.offset} — ` +
                        'refusing to commit past a parked event that was never replayed'
                )
            }
            const targets = replayTargetIds(record)
            const kinds = replayTargetKinds(record)
            const value = message.value!
            const key = eventKey(globals)
            const candidates = parkedByKey.get(key) ?? []
            const sameEvent = candidates.find((parked) => parked.value.equals(value))?.globals
            if (sameEvent) {
                const existingTargets = targetsByEvent.get(sameEvent)!
                const existingKinds = kindsByEvent.get(sameEvent)!
                targetsByEvent.set(
                    sameEvent,
                    existingTargets === null || targets === null ? null : new Set([...existingTargets, ...targets])
                )
                kindsByEvent.set(
                    sameEvent,
                    existingKinds === null || kinds === null ? null : new Set([...existingKinds, ...kinds])
                )
            } else {
                candidates.push({ globals, value })
                parkedByKey.set(key, candidates)
                targetsByEvent.set(globals, targets)
                kindsByEvent.set(globals, kinds)
                globalsList.push(globals)
            }
            this.counts.replayed += 1
        }

        if (teamMissing) {
            counterReplayRecords.labels({ outcome: 'unreplayable' }).inc(teamMissing)
        }

        await this.groupsManager.addGroupsToGlobalsList(globalsList)

        const allows = (id: string, globals: HogFunctionInvocationGlobals): boolean => {
            const targets = targetsByEvent.get(globals)
            return targets === null || targets === undefined ? targets === null : targets.has(id)
        }

        const allowsKind = (kind: SourceKind, globals: HogFunctionInvocationGlobals): boolean => {
            const kinds = kindsByEvent.get(globals)
            return kinds === null || kinds === undefined ? kinds === null : kinds.has(kind)
        }

        const [hogInvocations, hogflowInvocations] = await Promise.all([
            this.hogFunctionPipeline.buildInvocations(globalsList, {
                hogTypes: this.hogTypes,
                filterFn: runsOnEvents,
                invocationFilterFn: (fn, globals) => allowsKind('hog_function', globals) && allows(fn.id, globals),
            }),
            this.hogFlowPipeline.buildInvocations(globalsList, {
                eligibilityFn: (flow, globals) =>
                    triggersOnEvents(flow) && allowsKind('hog_flow', globals) && allows(flow.id, globals),
            }),
        ])

        const { blocking, unreplayable } = partitionReplayFailures(this.buildFailures.failures)
        if (unreplayable) {
            counterReplayRecords.labels({ outcome: 'unreplayable' }).inc(unreplayable)
        }
        if (blocking.length) {
            const [first] = blocking
            throw new Error(
                `${blocking.length} source(s) in this batch still fail to build, ` +
                    `first ${first.sourceKind} ${first.sourceId} at ${first.step}: ${first.error}. ` +
                    'Refusing to commit past records whose delivery did not happen'
            )
        }

        for (const invocation of [...hogInvocations, ...hogflowInvocations]) {
            invocation.queueMetadata = { ...(invocation.queueMetadata as object), replayed_from_dlq: true }
            this.invocationResultsService.invocationResultsRowsService.queueLifecycleRow(invocation, 'running')
        }

        const queuedEvents = new Set([
            ...hogInvocations.map((invocation) => `${invocation.teamId}:${invocation.state.globals.event.uuid}`),
            ...hogflowInvocations.map((invocation) => `${invocation.teamId}:${invocation.state?.event?.uuid}`),
        ])
        const filteredOut = globalsList.filter(
            (globals) =>
                !this.buildFailures.failedEvents.has(globals) &&
                !queuedEvents.has(`${globals.project.id}:${globals.event.uuid}`)
        ).length
        if (filteredOut) {
            counterReplayRecords.labels({ outcome: 'filtered_out' }).inc(filteredOut)
        }

        this.counts.queued += hogInvocations.length + hogflowInvocations.length
        counterReplayRecords.labels({ outcome: 'rebuilt' }).inc(globalsList.length)
        counterReplayInvocations.inc(hogInvocations.length + hogflowInvocations.length)

        await Promise.all([
            this.jobQueues.hogQueue.queueInvocations(hogInvocations),
            this.jobQueues.hogflowQueue.queueInvocations(hogflowInvocations),
            this.hogFunctionMonitoringService.flush(),
            this.invocationResultsService.invocationResultsRowsService.flush(),
        ])
    }

    private async toGlobals(message: Message): Promise<HogFunctionInvocationGlobals | typeof TEAM_MISSING | null> {
        const event = readParkedEvent(message)
        if (!event) {
            return null
        }
        const team = await this.deps.teamManager.getTeam(event.team_id)
        if (!team) {
            return TEAM_MISSING
        }
        const globals = convertToHogFunctionInvocationGlobals(event, team, this.config.SITE_URL)
        const person = await this.personsManager.getCyclotronPerson(event.team_id, event.distinct_id, 'distinct_id', {
            forceFresh: true,
        })
        return person ? { ...globals, person } : globals
    }

    public override async start(): Promise<void> {
        await super.start()
        await Promise.all([this.jobQueues.hogQueue.startAsProducer(), this.jobQueues.hogflowQueue.startAsProducer()])

        logger.info('☠️', 'cdp_dlq_replay_start', { topic: this.config.CDP_DLQ_REPLAY_TOPIC })

        await this.kafkaConsumer.connect(async (messages) => {
            if (!messages.length) {
                return
            }

            await instrumentFn('cdpDlqReplay.handleEachBatch', () => this.replayBatch(messages))

            logger.info('☠️', 'cdp_dlq_replay_progress', this.counts)
        })
    }

    public override async stop(): Promise<void> {
        await this.kafkaConsumer.disconnect()
        await Promise.all([this.jobQueues.hogQueue.stopProducer(), this.jobQueues.hogflowQueue.stopProducer()])
        await super.stop()
    }

    public isHealthy(): HealthCheckResult {
        return this.kafkaConsumer.isHealthy()
    }
}
