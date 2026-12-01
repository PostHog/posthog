import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import type { CdpOutputs } from '../../cdp-services'
import type { CdpEventsDlqOutput, CdpIntakeDlqOutput } from '../../outputs/outputs'
import type { DeadLetterStep, HogFunctionInvocationGlobals, InvocationBuildFailure } from '../../types'
import type { HogErrorClass } from '../../utils/hog-error-classification'

type PendingFailure = {
    sourceId?: string
    sourceKind?: 'hog_function' | 'hog_flow'
    step: DeadLetterStep
    error: string
    errorClass?: HogErrorClass
}

const PARKED_CLASSES: ReadonlySet<HogErrorClass> = new Set<HogErrorClass>(['drift', 'bug', 'platform'])

export const isOurFailure = (failure: { errorClass?: HogErrorClass }): boolean =>
    failure.errorClass === undefined || PARKED_CLASSES.has(failure.errorClass)

export type CdpDlqOutput = CdpEventsDlqOutput | CdpIntakeDlqOutput

const counterDeadLetterMessages = new Counter({
    name: 'cdp_dead_letter_messages_total',
    help: 'An event was parked on a CDP dead-letter topic',
    labelNames: ['output', 'step'],
})

const counterFailuresByClass = new Counter({
    name: 'cdp_dead_letter_build_failures_total',
    help: 'A build failure the dead-letter service saw, by class and whether it was parked',
    labelNames: ['step', 'class', 'parked'],
})

const counterDeadLetterProduceFailures = new Counter({
    name: 'cdp_dead_letter_produce_failures_total',
    help: 'A CDP dead-letter record could not be produced, so its batch failed',
    labelNames: ['output'],
})

const counterProcessFailures = new Counter({
    name: 'cdp_dead_letter_process_failures_total',
    help: 'An event threw outside the failures the pipeline handles per function',
    labelNames: ['output'],
})

const counterDeadLetterBatchFailures = new Counter({
    name: 'cdp_dead_letter_batch_failures_total',
    help: 'A batch failed instead of being dead-lettered, because too much of it was failing',
    labelNames: ['output'],
})

const MAX_REASON_BYTES = 1024

const MIN_UNEXPECTED_TO_BREAK = 3

const UNEXPECTED_STEPS: ReadonlySet<DeadLetterStep> = new Set<DeadLetterStep>(['lookup', 'process'])

export interface CdpDeadLetterServiceConfig {
    CDP_DLQ_ENABLED: boolean
    CDP_DLQ_BATCH_FAIL_RATIO: number
}

export class DeadLetterCircuitBreakerError extends Error {
    constructor(processFailures: number, lookupFailures: number, batchSize: number, parseFailures?: number) {
        const counts = [
            `${processFailures} process`,
            `${lookupFailures} lookup`,
            ...(parseFailures === undefined ? [] : [`${parseFailures} parse`]),
        ]
        super(
            `Refusing to dead-letter ${processFailures + lookupFailures + (parseFailures ?? 0)} of ${batchSize} messages ` +
                `(${counts.join(', ')}): an unexpected failure this wide ` +
                'is a bug in this deployment or data that fails a batched lookup, not poison in the stream'
        )
        this.name = 'DeadLetterCircuitBreakerError'
    }
}

export interface CdpDeadLetterServiceOptions {
    outputs: CdpOutputs
    output: CdpDlqOutput
    consumerGroup: string
    resolveMessage?: (globals: HogFunctionInvocationGlobals) => Message | undefined
    parseFailuresStallBatch?: boolean
}

export interface InvocationFailureSink {
    recordBuildFailures(globals: HogFunctionInvocationGlobals, failures: InvocationBuildFailure[]): void
    recordProcessFailure(
        globals: HogFunctionInvocationGlobals,
        error: unknown,
        sourceKind: 'hog_function' | 'hog_flow'
    ): boolean
}

export class CdpDeadLetterService implements InvocationFailureSink {
    private failures: { globals: HogFunctionInvocationGlobals; failures: PendingFailure[] }[] = []
    private messageFailures: { message: Message; failure: PendingFailure }[] = []

    constructor(
        private config: CdpDeadLetterServiceConfig,
        private options: CdpDeadLetterServiceOptions
    ) {}

    public async checkTopic(): Promise<void> {
        if (!this.config.CDP_DLQ_ENABLED) {
            return
        }
        const failures = await this.options.outputs.checkTopics(undefined, [this.options.output])
        if (failures.includes(this.options.output)) {
            throw new Error(
                `CDP_DLQ_ENABLED is on but the dead-letter topic for ${this.options.output} is not reachable — ` +
                    'refusing to start, because events would be dropped the moment one needed parking'
            )
        }
    }

    public recordBuildFailures(globals: HogFunctionInvocationGlobals, failures: InvocationBuildFailure[]): void {
        if (!this.config.CDP_DLQ_ENABLED || !failures.length) {
            return
        }
        const ours = failures.filter(isOurFailure)
        for (const failure of failures) {
            counterFailuresByClass
                .labels({
                    step: failure.step,
                    class: failure.errorClass ?? 'unknown',
                    parked: String(isOurFailure(failure)),
                })
                .inc()
        }
        if (!ours.length) {
            return
        }
        this.failures.push({ globals, failures: ours })
    }

    public recordProcessFailure(
        globals: HogFunctionInvocationGlobals,
        error: unknown,
        sourceKind: 'hog_function' | 'hog_flow'
    ): boolean {
        if (!this.config.CDP_DLQ_ENABLED) {
            return false
        }
        this.failures.push({
            globals,
            failures: [{ step: 'process', sourceKind, error: error instanceof Error ? error.message : String(error) }],
        })
        counterProcessFailures.labels({ output: this.options.output }).inc()
        return true
    }

    public recordMessageFailure(message: Message, failure: Omit<PendingFailure, 'sourceId' | 'sourceKind'>): boolean {
        if (!this.config.CDP_DLQ_ENABLED) {
            return false
        }
        this.messageFailures.push({ message, failure })
        return true
    }

    public async produceForBatch(messages: Message[]): Promise<void> {
        const failures = this.failures
        const messageFailures = this.messageFailures
        this.failures = []
        this.messageFailures = []

        if (!failures.length && !messageFailures.length) {
            return
        }

        const unexpectedEvents = new Set(
            failures
                .filter((entry) => entry.failures.some((failure) => UNEXPECTED_STEPS.has(failure.step)))
                .map((entry) => entry.globals)
        )
        const messagesFailingAt = (counts: (step: DeadLetterStep) => boolean): Set<Message> =>
            new Set(messageFailures.filter(({ failure }) => counts(failure.step)).map(({ message }) => message))
        const unexpectedMessages = messagesFailingAt((step) => UNEXPECTED_STEPS.has(step))
        const parseMessages = this.options.parseFailuresStallBatch
            ? messagesFailingAt((step) => step === 'parse')
            : new Set<Message>()
        const unexpected = unexpectedEvents.size + unexpectedMessages.size + parseMessages.size
        if (
            unexpected >= MIN_UNEXPECTED_TO_BREAK &&
            messages.length &&
            unexpected > messages.length * this.config.CDP_DLQ_BATCH_FAIL_RATIO
        ) {
            counterDeadLetterBatchFailures.labels({ output: this.options.output }).inc()
            throw new DeadLetterCircuitBreakerError(
                unexpectedEvents.size,
                unexpectedMessages.size,
                messages.length,
                this.options.parseFailuresStallBatch ? parseMessages.size : undefined
            )
        }

        const records = new Map<HogFunctionInvocationGlobals, Map<DeadLetterStep, PendingFailure[]>>()
        for (const entry of failures) {
            const byStep = records.get(entry.globals) ?? new Map<DeadLetterStep, PendingFailure[]>()
            for (const failure of entry.failures) {
                const forStep = byStep.get(failure.step)
                if (forStep) {
                    forStep.push(failure)
                } else {
                    byStep.set(failure.step, [failure])
                }
            }
            records.set(entry.globals, byStep)
        }

        try {
            await Promise.all([
                ...messageFailures.map(({ message, failure }) => this.produceRecord(message, null, [failure])),
                ...[...records.entries()].flatMap(([globals, byStep]) => {
                    const message = this.options.resolveMessage?.(globals)
                    if (!message) {
                        throw new Error(
                            `No source message for a build failure on team ${globals.project.id}: the event ` +
                                'cannot be parked, so the batch fails rather than advancing past it'
                        )
                    }
                    return [...byStep.values()].map((group) => this.produceRecord(message, globals.project.id, group))
                }),
            ])
        } catch (error) {
            counterDeadLetterProduceFailures.labels({ output: this.options.output }).inc()
            logger.error('🔴', '[CdpDeadLetterService] Failed to produce dead-letter records', { error })
            throw error
        }
    }

    private async produceRecord(message: Message, teamId: number | null, group: PendingFailure[]): Promise<void> {
        const step: DeadLetterStep = group[0].step
        const hogFunctionIds = group.flatMap((f) => (f.sourceKind === 'hog_function' && f.sourceId ? [f.sourceId] : []))
        const hogFlowIds = group.flatMap((f) => (f.sourceKind === 'hog_flow' && f.sourceId ? [f.sourceId] : []))
        const kinds = [...new Set(group.flatMap((f) => (f.sourceKind ? [f.sourceKind] : [])))]

        await this.options.outputs.produce(this.options.output, {
            value: message.value,
            key: message.key ?? null,
            headers: {
                ...copyHeaders(message),

                dlq_step: step,
                dlq_hog_function_ids: hogFunctionIds.join(','),
                dlq_hog_flow_ids: hogFlowIds.join(','),
                dlq_kinds: kinds.join(','),

                dlq_reason: truncate(group[0].error, MAX_REASON_BYTES),
                dlq_class: group[0].errorClass ?? '',
                dlq_timestamp: new Date().toISOString(),
                dlq_team_id: teamId === null ? '' : String(teamId),
                dlq_topic: message.topic,
                dlq_partition: String(message.partition),
                dlq_offset: String(message.offset),
                dlq_consumer_group: this.options.consumerGroup,
            },
        })

        counterDeadLetterMessages.labels({ output: this.options.output, step }).inc()
    }
}

function copyHeaders(message: Message): Record<string, string> {
    const copied: Record<string, string> = {}
    for (const header of message.headers ?? []) {
        for (const [key, value] of Object.entries(header)) {
            if (value === undefined) {
                continue
            }
            copied[key] = Buffer.isBuffer(value) ? value.toString() : String(value)
        }
    }
    return copied
}

function truncate(value: string, maxBytes: number): string {
    const buffer = Buffer.from(value, 'utf8')
    return buffer.byteLength <= maxBytes ? value : buffer.subarray(0, maxBytes).toString('utf8')
}
