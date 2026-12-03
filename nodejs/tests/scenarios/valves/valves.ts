import { setTimeout as sleep } from 'timers/promises'
import { z } from 'zod'

import type { Definition } from '../cards/definitions'
import { Card, CdpRole, ValveEntry } from '../cards/schema'
import type { RunManifest } from '../cloud/lease'
import { TerminationGrace, durationMs } from '../duration'
import type { Actuation, Environment } from '../environment/environment'
import type { Observation } from '../environment/failover'
import type { RoleTermination } from '../environment/supervisor'
import { pgReadBytesPerMinuteUnder } from '../judge/bars'
import { pgReadBytes } from '../judge/measurements'
import type { CyclotronProbe, Queue } from '../probe/cyclotron-probe'
import type { WriterSample } from '../probe/writer-probe'
import {
    AmbiguousParams,
    FaultRule,
    ReadPoolExhaustedParams,
    ReadThrottleParams,
    SesRejectParams,
    SesThrottleParams,
    WEBHOOK_HOST,
} from '../provider-edge'
import { heldAnswerRule, ruleOf } from '../provider-edge/faults'

export type ValveContext = {
    environment: Pick<Environment, 'actuate'>
    probe: Pick<CyclotronProbe, 'runningJobs'>
    teams: number[]
    commits: () => readonly WriterSample[]
    manifest?: RunManifest
    seed?: number
    startedAt?: number
    endsAt?: number
    terminationGraceMs?: number
}

type EntryContext = ValveContext & { pick?: string }

export type ValveDefinition = Definition & {
    target: z.ZodType<string>
    strandsRunningJobs: boolean
    roleExitGraceMs?: number
    restarts?: readonly z.infer<typeof CdpRole>[]
    journalsIntent?: true
    cyclotronThroughEdge?: true
    readerThroughEdge?: true
    apply(context: EntryContext, target: string, dose: unknown, holdMs: number, signal: AbortSignal): Promise<Actuation>
}

export type ValveTimelineEntry = {
    valve: string
    target: string
    requestedAt: string
    intentAt?: string
    appliedAt?: string
    observedAt?: string
    releasedAt?: string
    observations?: Observation[]
    releaseIntentAt?: string
    releaseObservations?: Observation[]
    releaseError?: string
    exit?: RoleTermination
    error?: string
}

export type FiredFault = ValveTimelineEntry & { dose: unknown; unitIds?: string[] }

export interface Valves {
    start(entries: ValveEntry[], context: ValveContext): Promise<void>
    releaseAll(): Promise<void>
    timeline(): ValveTimelineEntry[]
    fired(): FiredFault[]
    refusal: AbortSignal
}

const picking = (rule: FaultRule, { pick }: EntryContext): FaultRule =>
    pick !== undefined && 'share' in rule.dose ? { ...rule, pick } : rule

export const roleKill: ValveDefinition = {
    name: 'role.kill',
    params: z.object({}).strict(),
    target: CdpRole,
    strandsRunningJobs: true,
    apply: ({ environment }, target) => environment.actuate({ kind: 'kill', role: CdpRole.parse(target) }),
}

const Grace = z.object({ grace: TerminationGrace.optional() }).strict()

const graceMsOf = (dose: unknown, { terminationGraceMs }: ValveContext): number => {
    const { grace } = Grace.parse(dose)
    const graceMs = grace === undefined ? terminationGraceMs : durationMs(grace)
    if (graceMs === undefined) {
        throw new Error('role.terminate needs a grace: give dose.grace or terminationGrace in the profile')
    }
    return graceMs
}

export const roleTerminate: ValveDefinition = {
    name: 'role.terminate',
    params: Grace,
    target: CdpRole,
    strandsRunningJobs: false,
    apply: async (context, target, dose) =>
        context.environment.actuate({
            kind: 'terminate',
            role: CdpRole.parse(target),
            graceMs: graceMsOf(dose, context),
        }),
}

export const roleFreeze: ValveDefinition = {
    name: 'role.freeze',
    params: z.object({}).strict(),
    target: CdpRole,
    strandsRunningJobs: true,
    apply: ({ environment }, target) => environment.actuate({ kind: 'freeze', role: CdpRole.parse(target) }),
}

const ConnectionShare = z.object({ share: z.number().gt(0).max(1) }).strict()

export const pgDropConnections: ValveDefinition = {
    name: 'pg.drop_connections',
    params: ConnectionShare,
    target: z.literal('postgres'),
    strandsRunningJobs: false,
    roleExitGraceMs: 5000,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({ kind: 'pg.terminate', share: ConnectionShare.parse(dose).share }),
}

const StatusCode = z.number().int().min(400).max(599)
const DestinationStatus = z.union([
    z.object({ code: StatusCode, count: z.number().int().min(1) }).strict(),
    z.object({ code: StatusCode, share: z.number().gt(0).max(1) }).strict(),
])

export const destStatus: ValveDefinition = {
    name: 'dest.status',
    params: DestinationStatus,
    target: z.literal(WEBHOOK_HOST),
    strandsRunningJobs: false,
    apply: (context, target, dose) => {
        const { code, ...amount } = DestinationStatus.parse(dose)
        const rule = ruleOf({ name: 'dest.status', params: { code }, match: { host: target }, dose: amount })
        return context.environment.actuate({ kind: 'edge.fault', rule: picking(rule, context) })
    },
}

export const sesThrottle: ValveDefinition = {
    name: 'ses.throttle',
    params: SesThrottleParams,
    target: z.literal('ses'),
    strandsRunningJobs: false,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({
            kind: 'edge.fault',
            rule: ruleOf({ name: 'ses.throttle', params: SesThrottleParams.parse(dose) }),
        }),
}

const SesRejectDose = z.object({ type: SesRejectParams.shape.type, share: z.number().gt(0).max(1).default(1) }).strict()

export const sesReject: ValveDefinition = {
    name: 'ses.reject',
    params: SesRejectDose,
    target: z.literal('ses'),
    strandsRunningJobs: false,
    apply: (context, _target, dose) => {
        const { type, share } = SesRejectDose.parse(dose)
        return context.environment.actuate({
            kind: 'edge.fault',
            rule: picking(ruleOf({ name: 'ses.reject', params: { type }, dose: { share } }), context),
        })
    },
}

const AmbiguousDose = z.union([
    z.object({ accepted: AmbiguousParams.shape.accepted, count: z.number().int().min(1) }).strict(),
    z.object({ accepted: AmbiguousParams.shape.accepted, share: z.number().gt(0).max(1) }).strict(),
])

export const sesAmbiguous: ValveDefinition = {
    name: 'ses.ambiguous',
    params: AmbiguousDose,
    target: z.literal('ses'),
    strandsRunningJobs: false,
    apply: (context, _target, dose) => {
        const { accepted, ...amount } = AmbiguousDose.parse(dose)
        const rule = ruleOf({ name: 'ses.ambiguous', params: { accepted }, dose: amount })
        return context.environment.actuate({ kind: 'edge.fault', rule: picking(rule, context) })
    },
}

export const destAmbiguous: ValveDefinition = {
    name: 'dest.ambiguous',
    params: AmbiguousDose,
    target: z.literal(WEBHOOK_HOST),
    strandsRunningJobs: false,
    apply: (context, target, dose) => {
        const { accepted, ...amount } = AmbiguousDose.parse(dose)
        const rule = ruleOf({ name: 'dest.ambiguous', params: { accepted }, match: { host: target }, dose: amount })
        return context.environment.actuate({ kind: 'edge.fault', rule: picking(rule, context) })
    },
}

export const FailoverDose = z.object({ warmReader: z.literal(true).optional() }).strict()

export const pgFailover: ValveDefinition = {
    name: 'pg.failover',
    params: FailoverDose,
    target: z.literal('cyclotron'),
    strandsRunningJobs: false,
    roleExitGraceMs: 5000,
    restarts: CdpRole.exclude(['cdp-ses-webhooks']).options,
    journalsIntent: true,
    apply: ({ environment, commits, manifest }, _target, dose, holdMs, signal) =>
        manifest === undefined
            ? Promise.reject(new Error('pg.failover runs only on a run host'))
            : environment.actuate({
                  kind: 'rds.failover',
                  manifest,
                  holdMs,
                  commits,
                  signal,
                  warmReader: FailoverDose.parse(dose).warmReader === true,
              }),
}

const Dose = z.union([
    z.object({ count: z.number().int().min(1) }).strict(),
    z.object({ share: z.number().gt(0).max(1) }).strict(),
])

export const pgEnqueueRefused: ValveDefinition = {
    name: 'pg.enqueue_refused',
    params: Dose,
    target: z.literal('cyclotron'),
    strandsRunningJobs: false,
    cyclotronThroughEdge: true,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({
            kind: 'edge.fault',
            rule: ruleOf({ name: 'pg.enqueue_refused', dose: Dose.parse(dose) }),
        }),
}

export const pgCommitReplyLost: ValveDefinition = {
    name: 'pg.commit_reply_lost',
    params: Dose,
    target: z.literal('cyclotron'),
    strandsRunningJobs: false,
    roleExitGraceMs: 5000,
    cyclotronThroughEdge: true,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({
            kind: 'edge.fault',
            rule: ruleOf({ name: 'pg.commit_reply_lost', dose: Dose.parse(dose) }),
        }),
}

export const pgWriterDown: ValveDefinition = {
    name: 'pg.writer_down',
    params: z.object({}).strict(),
    target: z.literal('cyclotron'),
    strandsRunningJobs: false,
    roleExitGraceMs: 5000,
    restarts: CdpRole.exclude(['cdp-ses-webhooks']).options,
    cyclotronThroughEdge: true,
    apply: ({ environment }) => environment.actuate({ kind: 'edge.fault', rule: ruleOf({ name: 'pg.writer_down' }) }),
}

export const pgReadThrottle: ValveDefinition = {
    name: 'pg.read_throttle',
    params: ReadThrottleParams,
    target: z.literal('reader'),
    strandsRunningJobs: false,
    readerThroughEdge: true,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({
            kind: 'edge.fault',
            rule: ruleOf({ name: 'pg.read_throttle', params: ReadThrottleParams.parse(dose) }),
        }),
}

export const pgReadPoolExhausted: ValveDefinition = {
    name: 'pg.read_pool_exhausted',
    params: ReadPoolExhaustedParams,
    target: z.literal('reader'),
    strandsRunningJobs: false,
    readerThroughEdge: true,
    apply: ({ environment }, _target, dose) =>
        environment.actuate({
            kind: 'edge.fault',
            rule: ruleOf({ name: 'pg.read_pool_exhausted', params: ReadPoolExhaustedParams.parse(dose) }),
        }),
}

export const VALVES: ValveDefinition[] = [
    roleKill,
    roleTerminate,
    roleFreeze,
    pgDropConnections,
    pgFailover,
    destStatus,
    sesThrottle,
    sesReject,
    sesAmbiguous,
    destAmbiguous,
    pgEnqueueRefused,
    pgCommitReplyLost,
    pgWriterDown,
    pgReadThrottle,
    pgReadPoolExhausted,
]

export type Routing = { cyclotronThroughEdge: boolean; readerThroughEdge: boolean }

const anyValve = (entries: readonly ValveEntry[], routes: (valve: ValveDefinition) => boolean): boolean =>
    entries.some(({ valve }) => VALVES.some((definition) => definition.name === valve && routes(definition)))

// A card that reads the bytes the reader sends needs the reads to cross the edge's read proxy that counts them.
const READS_COUNTED = new Set([pgReadBytes.name, pgReadBytesPerMinuteUnder.name])

export const routingOf = ({ valves, measure, bars }: Pick<Card, 'valves' | 'measure' | 'bars'>): Routing => ({
    cyclotronThroughEdge: anyValve(valves, (valve) => valve.cyclotronThroughEdge === true),
    readerThroughEdge:
        anyValve(valves, (valve) => valve.readerThroughEdge === true) ||
        [...measure, ...bars].some(({ name }) => READS_COUNTED.has(name)),
})

const POLL_MS = 1000

function neverAppliedOf({ when }: ValveEntry, armed: boolean): string {
    if (when === undefined || !armed) {
        return 'never applied: released before its offset'
    }
    return when.name === 'edge_accepted'
        ? `never applied: edge_accepted on ${when.params.channel} did not happen before the drive ended`
        : `never applied: running_on_queue ${when.params.queue} at least ${when.params.atLeast} did not hold before the drive ended`
}

const now = (): string => new Date().toISOString()

export function createValves({ pollMs = POLL_MS } = {}): Valves {
    const entries: ValveTimelineEntry[] = []
    const doses = new Map<ValveTimelineEntry, unknown>()
    const unitIds = new Map<ValveTimelineEntry, string[]>()
    const running: Promise<void>[] = []
    const released = new AbortController()
    const refusals = new AbortController()
    let releasing: Promise<void> | undefined

    const run = async (entry: ValveEntry, context: EntryContext, record: ValveTimelineEntry): Promise<void> => {
        let probeFailure: string | undefined
        const runningJobs = (queue: Queue): Promise<number> =>
            context.probe.runningJobs({ teams: context.teams, queues: [queue] }).then(
                (jobs) => {
                    probeFailure = undefined
                    return jobs
                },
                (error: unknown) => {
                    probeFailure = (error as Error).message
                    return 0
                }
            )
        const withProbeFailure = (error: string): string =>
            probeFailure === undefined ? error : `${error}; the probe last failed: ${probeFailure}`

        let boundary: Actuation | undefined
        const releaseBoundary = async (): Promise<void> => {
            const holding = boundary
            boundary = undefined
            await holding?.release().catch((error: unknown) => {
                record.error = [record.error, (error as Error).message].filter(Boolean).join('; ')
            })
        }

        const ended = (): boolean =>
            released.signal.aborted || (context.endsAt !== undefined && Date.now() >= context.endsAt)
        let armed = entry.at === undefined
        const due = async (): Promise<boolean> => {
            if (entry.at !== undefined) {
                const elapsedMs = context.startedAt === undefined ? 0 : Date.now() - context.startedAt
                await sleep(Math.max(0, durationMs(entry.at) - elapsedMs), undefined, {
                    signal: released.signal,
                }).catch(() => undefined)
                armed = !ended()
                if (entry.when === undefined || !armed) {
                    return entry.when === undefined
                }
            }
            if (entry.when!.name === 'edge_accepted') {
                const rule = picking(heldAnswerRule(entry.when!.params.share), context)
                boundary = await context.environment.actuate({ kind: 'edge.fault', rule })
                if (boundary.accepted === undefined) {
                    throw new Error('the edge cannot say when it accepted a request')
                }
                return boundary.accepted(released.signal)
            }
            const { queue, atLeast } = entry.when!.params
            while (!released.signal.aborted) {
                if ((await runningJobs(queue)) >= atLeast) {
                    return true
                }
                await sleep(pollMs, undefined, { signal: released.signal }).catch(() => undefined)
            }
            return false
        }

        const isDue = await due().catch((error: unknown) => {
            record.error = (error as Error).message
            return false
        })
        if (!isDue || ended()) {
            record.error ??= withProbeFailure(
                isDue && entry.when?.name === 'edge_accepted'
                    ? 'never applied: the drive ended before the valve applied'
                    : neverAppliedOf(entry, armed)
            )
            await releaseBoundary()
            return
        }
        const definition = VALVES.find(({ name }) => name === entry.valve)!
        let actuation: Actuation | undefined
        const journal = (): void => {
            const { unobserved, ...journalled } = actuation?.journal?.() ?? {}
            Object.assign(record, journalled)
            if (unobserved !== undefined) {
                record.error = unobserved
            }
        }
        try {
            if (!definition.journalsIntent) {
                record.intentAt = now()
            }
            actuation = await definition.apply(
                context,
                entry.target,
                entry.dose,
                durationMs(entry.for),
                released.signal
            )
            record.appliedAt = now()
            journal()
            const held = AbortSignal.any([released.signal, AbortSignal.timeout(durationMs(entry.for))])
            const observed = await actuation.observed(held)
            journal()
            if (!observed) {
                record.error ??= 'applied but not observed'
                if (actuation.refused?.()) {
                    refusals.abort({ ...record })
                }
            } else if (
                entry.when?.name === 'running_on_queue' &&
                definition.strandsRunningJobs &&
                (await runningJobs(entry.when.params.queue)) < entry.when.params.atLeast
            ) {
                record.error = withProbeFailure(
                    `applied after running_on_queue ${entry.when.params.queue} at least ${entry.when.params.atLeast} stopped holding`
                )
            } else {
                record.observedAt = now()
            }
            if (!held.aborted) {
                await new Promise((resolve) => held.addEventListener('abort', resolve, { once: true }))
            }
        } catch (error) {
            record.error = (error as Error).message
        } finally {
            const hitSource =
                entry.when?.name === 'edge_accepted' && entry.when.params.share !== undefined ? boundary : actuation
            await releaseBoundary()
            if (actuation) {
                try {
                    await actuation.release()
                    record.releasedAt = now()
                    journal()
                } catch (error) {
                    record.error = [record.error, (error as Error).message].filter(Boolean).join('; ')
                    journal()
                }
                try {
                    const hits = await hitSource?.hits?.()
                    if (hits) {
                        unitIds.set(record, hits)
                    }
                } catch (error) {
                    record.error = [
                        record.error,
                        `unit ids unreadable: ${error instanceof Error ? error.message : String(error)}`,
                    ]
                        .filter(Boolean)
                        .join('; ')
                }
            }
        }
    }

    return {
        start(valveEntries, context) {
            for (const [index, entry] of valveEntries.entries()) {
                const record: ValveTimelineEntry = { valve: entry.valve, target: entry.target, requestedAt: now() }
                entries.push(record)
                const definition = VALVES.find(({ name }) => name === entry.valve)
                doses.set(record, definition?.params.safeParse(entry.dose).data ?? entry.dose)
                const pick = context.seed === undefined ? undefined : `${context.seed}:${index}`
                running.push(run(entry, { ...context, pick }, record))
            }
            return Promise.resolve()
        },

        releaseAll: () =>
            (releasing ??= (async () => {
                released.abort()
                await Promise.all(running)
            })()),

        timeline: () => entries.map((entry) => ({ ...entry })),

        fired: () =>
            entries
                .filter(({ intentAt, appliedAt }) => intentAt !== undefined || appliedAt !== undefined)
                .map((entry) => {
                    const { valve, target, ...record } = entry
                    const hits = unitIds.get(entry)
                    return { valve, target, dose: doses.get(entry), ...record, ...(hits && { unitIds: hits }) }
                }),

        refusal: refusals.signal,
    }
}
