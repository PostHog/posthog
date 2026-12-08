import { z } from 'zod'

import { Duration, MAX_TIMER_MS, TerminationGrace, durationMs } from '../duration'
import { FeedbackShares } from '../provider-edge/feedback'

const MAX_SEED = 2 ** 32 - 1

export const SeedOverride = z.number().int().min(0).max(MAX_SEED)

export function parseSeed(value: string): number {
    const parsed = SeedOverride.safeParse(Number(value))
    if (!/^(0|[1-9][0-9]{0,9})$/.test(value) || !parsed.success) {
        throw new Error(`--seed must be a decimal integer between 0 and ${MAX_SEED}.`)
    }
    return parsed.data
}

export const CdpRole = z.enum([
    'cdp-processed-events',
    'cdp-cyclotron-worker-hogflow',
    'cdp-cyclotron-worker-email',
    'cdp-api',
    'cdp-cyclotron-v2-janitor',
    'cdp-ses-webhooks',
    'cdp-intake-transactional-email',
    'cdp-intake-workflow-webhook',
])

export const Named = z.object({ name: z.string(), params: z.record(z.string(), z.unknown()).default({}) }).strict()
export type Named = z.infer<typeof Named>

export const RunningOnQueue = z
    .object({
        name: z.literal('running_on_queue'),
        params: z.object({ queue: z.enum(['hogflow', 'email']), atLeast: z.number().int().min(1) }).strict(),
    })
    .strict()

export const EdgeAccepted = z
    .object({
        name: z.literal('edge_accepted'),
        params: z.object({ channel: z.literal('ses'), share: z.number().gt(0).max(1).optional() }).strict(),
    })
    .strict()

const When = z.discriminatedUnion('name', [RunningOnQueue, EdgeAccepted], {
    error: 'the predicates are running_on_queue and edge_accepted',
})

export const ValveEntry = z
    .object({
        valve: z.string(),
        target: z.string(),
        dose: z.record(z.string(), z.unknown()),
        at: Duration.optional(),
        when: When.optional(),
        for: Duration,
    })
    .strict()
    .refine((entry) => entry.at !== undefined || entry.when !== undefined, 'give at, when or both')
    .refine((entry) => entry.at === undefined || durationMs(entry.at) <= MAX_TIMER_MS, {
        message: `at is past ${MAX_TIMER_MS}ms, the longest a timer waits`,
        path: ['at'],
    })
export type ValveEntry = z.infer<typeof ValveEntry>

// The kubelet's liveness probe: it polls /_health every period, and kills a role whose answers failed that many
// times in a row. A role answers once its initial delay after each start has passed.
const ProbeTimer = Duration.refine(
    (duration) => durationMs(duration) <= MAX_TIMER_MS,
    `at most ${MAX_TIMER_MS}ms, the longest a timer waits`
)
const ProbeInterval = ProbeTimer.refine(
    (duration) => durationMs(duration) >= 1000,
    'at least 1s, as the kubelet requires'
)

export const Liveness = z
    .object({
        period: ProbeInterval,
        timeout: ProbeInterval,
        failures: z.number().int().min(1),
        initialDelay: ProbeTimer.default('0s'),
    })
    .strict()
export type Liveness = z.infer<typeof Liveness>

export const RampStep = z.object({ scale: z.number().positive(), for: Duration }).strict()
export type RampStep = z.infer<typeof RampStep>

export const Card = z
    .object({
        id: z.string(),
        version: z.number().int(),
        clock: z.literal('real'),
        profile: z.string(),
        seed: z.number().int(),
        seedable: z.boolean().optional(),
        setup: z
            .object({
                teams: z.number().int().min(1),
                hogflows: z
                    .object({
                        count: z.number().int().min(1).max(1000),
                        actionsBytes: z.number().int().min(1000).max(1_000_000),
                    })
                    .strict()
                    .optional(),
            })
            .strict(),
        drive: z
            .object({
                for: Duration,
                traffic: z.array(Named).min(1),
                minOffered: z.number().min(0).max(1).default(0.9),
                ramp: z.array(RampStep).min(1).optional(),
                stopOnBreak: z.literal(true).optional(),
                warmUp: Duration.optional(),
            })
            .strict()
            .refine(({ for: lasts, warmUp }) => warmUp === undefined || durationMs(warmUp) < durationMs(lasts), {
                message: 'the warm-up must end before the drive does',
                path: ['warmUp'],
            })
            .refine(({ ramp, warmUp }) => warmUp === undefined || ramp === undefined, {
                message: 'a drive with a ramp takes no warm-up',
                path: ['warmUp'],
            })
            .refine(
                ({ for: lasts, ramp }) =>
                    ramp === undefined ||
                    ramp.reduce((sum, step) => sum + durationMs(step.for), 0) === durationMs(lasts),
                { message: 'the ramp steps must add up to drive.for', path: ['ramp'] }
            )
            .refine(
                ({ ramp }) => ramp === undefined || ramp.every((step, i) => i === 0 || step.scale > ramp[i - 1].scale),
                {
                    message: 'each ramp step must scale higher than the one before',
                    path: ['ramp'],
                }
            )
            .refine(({ ramp, stopOnBreak }) => !stopOnBreak || (ramp ?? []).every((step) => durationMs(step.for) > 0), {
                message: 'every step of a ramp that stops on a break must last longer than 0ms',
                path: ['ramp'],
            })
            .refine(({ ramp, stopOnBreak }) => !stopOnBreak || (ramp?.length ?? 0) >= 2, {
                message: 'stopOnBreak needs a ramp of at least two steps',
                path: ['stopOnBreak'],
            }),
        valves: z.array(ValveEntry).default([]),
        liveness: Liveness.optional(),
        convergeWithin: Duration,
        invariants: z.array(Named).min(1),
        measure: z.array(Named).default([]),
        bars: z.array(Named).default([]),
        gates: z.record(z.string(), z.number()).default({}),
        pair: z.boolean().optional(),
        unpaired: z.string().trim().min(1).optional(),
    })
    .strict()
    .refine(({ pair, unpaired }) => !pair || unpaired === undefined, {
        message: 'a card that runs paired names no reason to run unpaired',
        path: ['unpaired'],
    })
    .refine(({ drive, valves }) => !drive.stopOnBreak || valves.length === 0, {
        message: 'a stopOnBreak card schedules no valves, since its drive can stop before they are due',
        path: ['valves'],
    })
    .superRefine(({ drive, bars }, context) => {
        const twice = bars.find(({ name }, i) => bars.findIndex((bar) => bar.name === name) < i)
        if (drive.stopOnBreak && twice) {
            context.addIssue({
                code: 'custom',
                message: `declare each bar once on a stopOnBreak card; ${twice.name} is declared twice`,
                path: ['bars'],
            })
        }
        const judgedAfter = bars.find(({ name }) => name === 'pg_read_bytes_per_minute_under')
        if (drive.stopOnBreak && judgedAfter) {
            context.addIssue({
                code: 'custom',
                message: `${judgedAfter.name} is judged after the run, so a stopOnBreak card cannot stop on it`,
                path: ['bars'],
            })
        }
    })
export type Card = z.infer<typeof Card>

export type Step = { scale: number; fromMs: number; toMs: number }

export function stepsOf(drive: Card['drive']): Step[] {
    let fromMs = 0
    return (drive.ramp ?? [{ scale: 1, for: drive.for }]).map(({ scale, for: lasts }) => {
        const step = { scale, fromMs, toMs: fromMs + durationMs(lasts) }
        fromMs = step.toMs
        return step
    })
}

export const BacklogQueue = z.enum(['hogflow', 'email'])

const StateBytes = z
    .object({
        p50: z.number().int().min(1),
        p90: z.number().int().min(1),
        p99: z.number().int().min(1),
    })
    .strict()
    .refine(({ p50, p90, p99 }) => p50 <= p90 && p90 <= p99, 'p50, p90 and p99 must not decrease')

export const Backlog = z
    .object({
        teams: z.number().int().min(1),
        jobs: z
            .partialRecord(BacklogQueue, z.number().int().min(1))
            .refine((jobs) => Object.keys(jobs).length > 0, 'name at least one queue'),
        stateBytes: StateBytes,
        compressibility: z.number().min(0).max(1),
        parkFor: Duration,
        tolerance: z.number().min(0).max(1),
    })
    .strict()
export type Backlog = z.infer<typeof Backlog>

export const Load = z
    .object({
        targets: z
            .object({
                claimsPerSecond: z.partialRecord(BacklogQueue, z.number().positive()),
                newJobsPerSecond: z.number().positive().optional(),
            })
            .strict()
            .refine(
                ({ claimsPerSecond, newJobsPerSecond }) =>
                    Object.keys(claimsPerSecond).length > 0 || newJobsPerSecond !== undefined,
                'name at least one target'
            ),
        tolerance: z.number().min(0).max(1),
    })
    .strict()
export type Load = z.infer<typeof Load>

export const Host = z.object({ cpuCeiling: z.number().min(0).max(1) }).strict()
export type Host = z.infer<typeof Host>

const ProfileScale = z
    .number()
    .positive()
    .max(1)
    .refine((scale) => scale === 2 ** Math.round(Math.log2(scale)), 'use a power of two')

const PositiveParks = z.object({ parks: z.number().int().positive() })

export const AlertsProfile = z
    .object({ rules: z.string(), labels: z.string(), exclude: z.array(z.string()).default([]) })
    .strict()
export type AlertsProfile = z.infer<typeof AlertsProfile>

export const Profile = z
    .object({
        name: z.string(),
        scale: ProfileScale.optional(),
        scaleBasis: z.literal('measured_peak').optional(),
        synthetic: z.array(z.enum(['transactional_email_parks', 'backlog_padding'])).optional(),
        traffic: z.record(z.string(), z.unknown()).default({}),
        settings: z.record(z.string(), z.string()).default({}),
        replicas: z.partialRecord(CdpRole, z.number().int().min(1)).default({}),
        backlog: Backlog.optional(),
        load: Load.optional(),
        host: Host.optional(),
        alerts: AlertsProfile.optional(),
        feedback: FeedbackShares.optional(),
        terminationGrace: TerminationGrace.optional(),
    })
    .strict()
    .refine(({ synthetic, backlog }) => !synthetic?.includes('backlog_padding') || backlog !== undefined, {
        path: ['synthetic'],
        message: 'backlog_padding requires a backlog',
    })
    .refine(({ feedback, replicas }) => feedback === undefined || (replicas['cdp-api'] ?? 1) === 1, {
        path: ['feedback'],
        message:
            'the edge posts feedback to the first cdp-api replica only, so feedback shares need one cdp-api replica',
    })
    .refine(
        ({ synthetic, traffic }) =>
            !synthetic?.includes('transactional_email_parks') ||
            PositiveParks.safeParse(traffic.transactional_email).success,
        {
            path: ['synthetic'],
            message: 'transactional_email_parks requires positive transactional email parks',
        }
    )
export type Profile = z.infer<typeof Profile>
