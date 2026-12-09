import { randomUUID } from 'crypto'
import { createReadStream, createWriteStream, existsSync, mkdirSync, statSync, writeFileSync } from 'fs'
import type { ProducerGlobalConfig } from 'node-rdkafka'
import os from 'os'
import path from 'path'
import { pipeline } from 'stream/promises'
import { setTimeout as sleep } from 'timers/promises'

import { PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { ScopedServiceJwt } from '~/cdp/utils/scoped-service-jwt'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { PostgresRouter } from '~/common/utils/db/postgres'

import { AlertCoverage, Alerts, AlertsRead, startAlerts } from '../alerts/alerts'
import { residentBacklogOf } from '../backlog/backlog'
import { LOAD_PRODUCER_SETTING_PREFIX, LoadedCard, Named, Step, Target, stepsOf } from '../cards'
import { runManifestOf } from '../cloud/lease'
import { durationMs } from '../duration'
import { Environment, RunConfig, defaultStateDir } from '../environment/environment'
import { nameOf } from '../environment/identity'
import {
    ConsumerGroup,
    RoleSpec,
    SES_WEBHOOKS_GROUP,
    consumerGroupsOf,
    drainedGroupsOf,
    fetchRetriesOf,
    roleSpecs,
    secretsOf,
} from '../environment/roles'
import { cyclotronUrlOf, postgresUrlOf, writerUrlOf } from '../environment/stack'
import type { RoleExit } from '../environment/supervisor'
import { TOPOLOGY_FILE, Wiring, absentGroupsOf, hostsOf, missingTargets, nodesOf } from '../environment/topology'
import { DriveSummary, DrivenStep, SeedState, StepWindow, drive, seed } from '../generator/generator'
import { planFeedback, watchSesFeedback } from '../generator/ses-feedback'
import { OfferContext, kafkaEmit } from '../generator/traffic'
import { BarResult, WriterCpu, judgeBars, stepReadingsOf } from '../judge/bars'
import { COUNTER_READ, CounterRead, CounterReading, counterDrift, readCounters } from '../judge/drift'
import { Convergence, InvariantResult, JournalEntry, JudgeOptions, createJudge } from '../judge/judge'
import {
    ActivitySample,
    DriveWindow,
    Measurement,
    Probed,
    QueueSample,
    ReadSample,
    Sampled,
    Sampler,
    baselineOf,
    janitorResetsOf,
    measure,
    phasesOf,
    readActivity,
    startSampler,
} from '../judge/measurements'
import { Ramp, rampOf, stepRatesOf, watchRamp } from '../judge/ramp'
import { edgeTruth } from '../judge/truth'
import { CounterProbe, clickhouseOf, createCounterProbe } from '../probe/counter-probe'
import { CyclotronProbe, Queue, createCyclotronProbe } from '../probe/cyclotron-probe'
import { Sampling, sampleEvery } from '../probe/every'
import { VacuumRead, createVacuumProbe } from '../probe/vacuum-probe'
import { WriterProbe, WriterSample, createWriterProbe } from '../probe/writer-probe'
import { WEBHOOK_HOST } from '../provider-edge'
import { Provenance, provenanceOf } from '../scorecard/provenance'
import { ScorecardProperties, scorecardOf } from '../scorecard/scorecard'
import { publish } from '../scorecard/write'
import { reportToStore } from '../store/client'
import { Routing, ValveTimelineEntry, createValves, routingOf } from '../valves/valves'
import { DependencyLoss, watchDependencies } from './dependency-watch'
import { writeJson } from './evidence-file'
import { type RunStop, openLiveLog } from './live'
import { JudgedRun, Offered, PairRole, ScorecardPair, controlOf, pairOf } from './pair'
import { SAVED_RUN_FILE, SavedRun } from './saved-run'
import {
    Admission,
    Status,
    admissionsOf,
    judgedInvariantsOf,
    statusOf,
    unobservedReasonOf,
    unobservedValvesOf,
    withEvidenceError,
} from './status'

const CLOUD_RUN_HOST_LABEL = 'run-host'
const ALERTS_FILE = 'alerts.jsonl'
const EDGE_HOSTS = ['ses', WEBHOOK_HOST]

export type TargetRun = Pick<JudgeOptions, 'truth' | 'fetchRetries' | 'residentBacklog'> & {
    drainsFeedback: boolean
    probe: Pick<CyclotronProbe, 'unfinishedJobs' | 'runningJobs'>
    counters?: CounterProbe
    groups: ConsumerGroup[]
    connect(): Promise<void>
    seed(signal: AbortSignal): Promise<SeedState>
    probes(teams: number[]): Promise<Probes>
    offers(): Promise<OfferContext>
    limit?(window: StepWindow): Promise<string | undefined>
    writeLogTails(evidenceDir: string): Promise<void>
    close(): Promise<void>
}

export type RunTarget = { name: Target; open(loaded: LoadedCard, runId: string): TargetRun }

export type RunVerdict = Omit<RunResult, 'recorded' | 'captured' | 'scorecardError' | 'stored' | 'storeError' | 'pair'>

export type RunWindow = { from: string; to: string }

export type RunResult = {
    runId: string
    status: Status
    statusReason: string
    recorded: boolean
    captured?: true
    scorecardError?: string
    stored?: true
    storeError?: string
    pair?: ScorecardPair
    warmUp?: RunWindow
    baseline?: RunWindow
    cardId: string
    cardHash: string
    profileHash: string
    topologyHash?: string
    configHash?: string
    services?: string[]
    origin: 'local-agent'
    target: Target
    units?: DriveSummary
    convergence?: Convergence
    janitorResets?: number
    invariants: InvariantResult[]
    measurements: Measurement[]
    admissions: Admission[]
    bars: BarResult[]
    ramp?: Ramp
    stopped?: RunStop
    timeline: ValveTimelineEntry[]
    alerts?: AlertCoverage
    restarts?: RoleExit[]
    startedAt: string
    endedAt: string
    evidenceDir: string
}

export interface Runner {
    up(signal: AbortSignal): Promise<void>
    run(loaded: LoadedCard, signal: AbortSignal): Promise<RunResult>
    runPair(loaded: LoadedCard, signal: AbortSignal): Promise<RunResult[]>
    down(): Promise<void>
}

type Judged = JudgedRun & { loaded: LoadedCard; live: ReturnType<typeof openLiveLog> }

type Saved = {
    result: RunVerdict
    scorecard: ScorecardProperties
    pair?: ScorecardPair
    loaded: LoadedCard
    provenance: Provenance
    saveError?: string
    written: boolean
}

const HEALTH_INTERVAL_MS = 5000
const DELIVERY_TIMEOUT_MS = 10_000
const SEED_STATEMENT_TIMEOUT_MS = 5000
const SEED_WITHIN_MS = 60_000
const TOPOLOGY_WITHIN_MS = 30_000
const TOPOLOGY_EVERY_MS = 1000
const WRITER_PROBE_EVERY_MS = 1000
const QUEUE_PROBE_EVERY_MS = 5000
const VACUUM_PROBE_EVERY_MS = 10_000
const PROBED_QUEUES: Queue[] = ['hogflow', 'email']

type Outcome = Pick<
    RunResult,
    | 'status'
    | 'statusReason'
    | 'units'
    | 'convergence'
    | 'janitorResets'
    | 'invariants'
    | 'measurements'
    | 'admissions'
    | 'restarts'
    | 'bars'
    | 'ramp'
    | 'stopped'
    | 'alerts'
>

export type Probes = { commits(): readonly WriterSample[]; queue(): readonly QueueSample[]; stop(): Promise<Probed> }

async function startProbes(
    cyclotronUrl: string,
    probe: CyclotronProbe,
    teams: number[],
    aurora: boolean,
    readBytes?: () => Promise<ReadSample | undefined>
): Promise<Probes> {
    const writerProbe: WriterProbe = await createWriterProbe(cyclotronUrl, { aurora })
    const writer: Sampling<WriterSample> = sampleEvery(WRITER_PROBE_EVERY_MS, () => writerProbe.sample())
    const queue: Sampling<QueueSample> = sampleEvery(QUEUE_PROBE_EVERY_MS, async () => {
        const at = Date.now()
        return probe.counts({ teams, queues: PROBED_QUEUES }).then(
            (counts) => ({ at, ...counts }),
            (error: unknown) => ({ at, error: messageOf(error) })
        )
    })
    const vacuumProbe = createVacuumProbe(cyclotronUrl)
    const vacuumSettings = await vacuumProbe.settings().catch((error: unknown) => ({ error: messageOf(error) }))
    const readVacuum = (): Promise<VacuumRead> => vacuumProbe.read()
    const vacuum: Sampling<VacuumRead> = sampleEvery(VACUUM_PROBE_EVERY_MS, readVacuum)
    const activity: Sampling<ActivitySample> = sampleEvery(QUEUE_PROBE_EVERY_MS, () =>
        readActivity(() => probe.activity())
    )
    // The edge stamps a count when it reads it, since the call to it can take longer than a sample's spacing.
    const readSample = async (): Promise<ReadSample | undefined> => readBytes?.().catch(() => undefined)
    // A step's read volume counts from the last sample before it, so the first one has to come before the drive.
    const firstRead = readBytes && (await readSample())
    const reads: Sampling<ReadSample | undefined> | undefined =
        readBytes && sampleEvery(QUEUE_PROBE_EVERY_MS, readSample)
    let stopping: Promise<Probed> | undefined
    return {
        commits: () => writer.taken(),
        queue: () => queue.taken(),
        stop: () =>
            (stopping ??= (async () => {
                const [writerSamples, queueSamples, activitySamples, vacuumSamples, readSamples] = await Promise.all([
                    writer.stop(),
                    queue.stop(),
                    activity.stop(),
                    vacuum.stop().then(async (taken) => [...taken, await readVacuum()]),
                    reads?.stop().then(async (taken) => [firstRead, ...taken, await readSample()]),
                ])
                await writerProbe.end()
                return {
                    writer: writerSamples,
                    queue: queueSamples,
                    activity: activitySamples,
                    vacuum: vacuumSamples,
                    vacuumSettings,
                    ...(readSamples && {
                        reads: readSamples.filter((sample): sample is ReadSample => sample !== undefined),
                    }),
                }
            })()),
    }
}

function producerConfigOf(env: NodeJS.ProcessEnv): ProducerGlobalConfig {
    const settings = Object.entries(env).flatMap(([key, value]) =>
        key.startsWith(LOAD_PRODUCER_SETTING_PREFIX) && value
            ? [[key.slice(LOAD_PRODUCER_SETTING_PREFIX.length).replace(/_/g, '.').toLowerCase(), value]]
            : []
    )
    return { 'message.timeout.ms': DELIVERY_TIMEOUT_MS, ...Object.fromEntries(settings) }
}

function seedingUrlOf(spec: RoleSpec): string {
    const databaseUrl = postgresUrlOf(spec)
    if (!databaseUrl) {
        return databaseUrl
    }
    const url = new URL(databaseUrl)
    url.searchParams.set('statement_timeout', String(SEED_STATEMENT_TIMEOUT_MS))
    return url.toString()
}

function keepLogTails(stateDir: string, specs: RoleSpec[]): (evidenceDir: string) => Promise<void> {
    const sizeOf = (file: string): number => (existsSync(file) ? statSync(file).size : 0)
    const logs = specs.map((spec) => {
        const file = path.join(stateDir, `${nameOf(spec)}.log`)
        return { file, offset: sizeOf(file) }
    })
    return async (evidenceDir) => {
        mkdirSync(path.join(evidenceDir, 'logs'), { recursive: true })
        for (const { file, offset } of logs) {
            const tail = path.join(evidenceDir, 'logs', path.basename(file))
            const size = sizeOf(file)
            if (size > offset) {
                await pipeline(createReadStream(file, { start: offset, end: size - 1 }), createWriteStream(tail))
            } else {
                writeFileSync(tail, '')
            }
        }
    }
}

async function errorOf(write: () => Promise<void> | void): Promise<string | undefined> {
    try {
        await write()
        return undefined
    } catch (error) {
        return messageOf(error)
    }
}

type OpenPool = {
    ending: boolean
    end(): Promise<void>
    _clients: { connection: { stream: { destroy(): void } } }[]
}

function destroyConnections(postgres: PostgresRouter): void {
    const { pools } = postgres as unknown as { pools: Map<unknown, OpenPool> }
    for (const pool of new Set(pools.values())) {
        if (!pool.ending) {
            void pool.end().catch(() => undefined)
        }
        pool._clients.forEach((client) => client.connection.stream.destroy())
    }
}

class SeedingCutShort extends Error {}

function messageOf(error: unknown): string {
    return error instanceof Error ? error.message : String(error)
}

const stackOf = (error: unknown): string => (error instanceof Error && error.stack) || messageOf(error)

async function seedWithin(
    loaded: LoadedCard,
    seedingUrl: string,
    signal: AbortSignal,
    withinMs: number
): Promise<SeedState> {
    if (signal.aborted) {
        throw new Error('seeding was interrupted')
    }
    const deadline = AbortSignal.timeout(withinMs)
    const stop = AbortSignal.any([signal, deadline])
    const postgres = new PostgresRouter(
        { DATABASE_URL: seedingUrl, POSTGRES_CONNECTION_POOL_SIZE: 2 },
        'posthog-scenarios'
    )
    const stage = (async () => {
        try {
            return await seed(loaded, postgres, stop)
        } finally {
            await postgres.end()
        }
    })()
    let onStop = (): void => undefined
    const stopped = new Promise<never>((_, reject) => {
        onStop = () => reject(stop.reason)
        stop.addEventListener('abort', onStop, { once: true })
    })
    try {
        return await Promise.race([stage, stopped])
    } catch (error) {
        if (!stop.aborted) {
            throw error
        }
        stage.catch(() => undefined)
        destroyConnections(postgres)
        const why = deadline.aborted ? `seeding did not finish within ${withinMs} ms` : 'seeding was interrupted'
        throw new SeedingCutShort(`${why}; its connections were destroyed, restart required`)
    } finally {
        stop.removeEventListener('abort', onStop)
    }
}

const drivenStepsOf = (
    steps: readonly DrivenStep[],
    driveStartedAt: number,
    ramps: boolean
): (Step & { offeredUnits?: number })[] =>
    steps.map(({ scale, startedAt, endedAt, offeredUnits }) => ({
        scale,
        fromMs: startedAt - driveStartedAt,
        toMs: endedAt - driveStartedAt,
        ...(ramps && { offeredUnits }),
    }))

const firstStepOf = (drive: DriveWindow, [first]: Step[]): DriveWindow => ({
    ...drive,
    endedAt: Math.min(drive.endedAt, drive.startedAt + first.toMs),
})

const admittedWindowOf = (
    drive: LoadedCard['card']['drive'],
    window: DriveWindow,
    [first]: readonly DrivenStep[]
): DriveWindow =>
    drive.stopOnBreak && first
        ? { startedAt: first.startedAt, endedAt: first.endedAt }
        : firstStepOf(window, stepsOf(drive))

const runWindowOf = (from: number, to: number): RunWindow => ({
    from: new Date(from).toISOString(),
    to: new Date(to).toISOString(),
})

function windowsOf(
    drive: DriveWindow,
    timeline: readonly ValveTimelineEntry[]
): Pick<RunResult, 'warmUp' | 'baseline'> {
    const { baseline } = phasesOf(drive, timeline)
    return {
        ...(drive.warmedAt !== undefined && { warmUp: runWindowOf(drive.startedAt, baseline.from) }),
        baseline: runWindowOf(baseline.from, baseline.to),
    }
}

function cdpApiUrlsOf(environment: Environment): string[] {
    const urls = environment
        .roles()
        .filter(({ name }) => name === 'cdp-api')
        .map(({ url }) => url)
    if (urls.length === 0) {
        throw new Error('no cdp-api replica is running to take the intake offers')
    }
    return urls
}

function roundRobin(urls: readonly string[]): () => string {
    let next = 0
    return () => urls[next++ % urls.length]
}

function localTarget(
    environment: Environment,
    env: NodeJS.ProcessEnv,
    stateDir: string,
    seedWithinMs: number,
    aurora: boolean
): RunTarget {
    return {
        name: 'local',
        open(loaded) {
            const { profile } = loaded
            const edgeUrl = environment.edgeUrl()
            const secrets = secretsOf(env)
            const specs = roleSpecs(
                env,
                { url: edgeUrl },
                secrets,
                stateDir,
                profile.settings,
                undefined,
                profile.replicas
            )
            const writeLogTails = keepLogTails(stateDir, specs)
            const jwt = new ScopedServiceJwt(
                PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_EMAIL,
                secrets.transactionalEmailJwtSecret
            )
            const groups = consumerGroupsOf(specs)
            const eventsTopic = groups[0].topics[0]
            const cyclotronUrl = cyclotronUrlOf(specs[0])
            const drainsFeedback = profile.feedback !== undefined
            const drainedGroups = drainedGroupsOf(groups, drainsFeedback)
            const probe = createCyclotronProbe(
                cyclotronUrl,
                async () => {
                    const lags = await Promise.all(drainedGroups.map(({ group }) => environment.groupLag(group)))
                    return lags.reduce((total, lag) => total + lag, 0)
                },
                writerUrlOf(env, profile.settings)
            )
            let producer: KafkaProducerWrapper | undefined
            return {
                truth: edgeTruth(edgeUrl),
                drainsFeedback,
                probe,
                counters: createCounterProbe(clickhouseOf(env)),
                residentBacklog: () => residentBacklogOf(profile, stateDir, cyclotronUrl),
                fetchRetries: fetchRetriesOf(specs.find(({ role }) => role === 'cdp-cyclotron-worker-hogflow')!),
                groups,
                async connect() {
                    producer = await KafkaProducerWrapper.createWithConfig(undefined, producerConfigOf(specs[0].env))
                },
                seed: (signal) => seedWithin(loaded, seedingUrlOf(specs[0]), signal, seedWithinMs),
                probes: (teams) =>
                    startProbes(cyclotronUrl, probe, teams, aurora, environment.readBytes?.bind(environment)),
                async offers() {
                    if (!producer) {
                        throw new Error('the load producer is not connected')
                    }
                    const cdpApi = { nextUrl: roundRobin(cdpApiUrlsOf(environment)), jwt }
                    await planFeedback(edgeUrl, profile.feedback)
                    const sesFeedback = await watchSesFeedback({
                        edgeUrl,
                        lag: () => environment.groupLag(SES_WEBHOOKS_GROUP),
                    })
                    return { emit: kafkaEmit(producer, eventsTopic), cdpApi, sesFeedback }
                },
                writeLogTails,
                async close() {
                    await producer?.disconnect()
                },
            }
        },
    }
}

export type RunnerOptions = {
    seedWithinMs?: number
    topologyWithinMs?: number
    topologyEveryMs?: number
    target?: RunTarget
    counterRead?: CounterRead
    alertScrapeIntervalMs?: number
}

export function createRunner(
    environment: Environment,
    env: NodeJS.ProcessEnv = process.env,
    {
        seedWithinMs = SEED_WITHIN_MS,
        topologyWithinMs = TOPOLOGY_WITHIN_MS,
        topologyEveryMs = TOPOLOGY_EVERY_MS,
        target,
        counterRead = COUNTER_READ,
        alertScrapeIntervalMs,
    }: RunnerOptions = {}
): Runner {
    const stateDir = defaultStateDir(env)
    const manifest = runManifestOf(env)
    const runTarget = target ?? localTarget(environment, env, stateDir, seedWithinMs, manifest !== undefined)
    let restartRequired: Error | undefined
    let ranManifest = false
    const host = manifest ? CLOUD_RUN_HOST_LABEL : os.hostname()

    const settledWiring = async (
        targets: string[],
        groups: ConsumerGroup[],
        signal: AbortSignal
    ): Promise<{ wiring: Wiring; nodes: string[]; missing: string[] }> => {
        const deadline = Date.now() + topologyWithinMs
        let previousHash: string | undefined
        let last: { wiring: Wiring; nodes: string[]; missing: string[] } | undefined
        for (;;) {
            const bound = AbortSignal.any([signal, AbortSignal.timeout(Math.max(deadline - Date.now(), 0))])
            const read = await environment.wiring(bound).then(
                (wiring) => ({ wiring }),
                (error: unknown) => ({ error })
            )
            if (signal.aborted) {
                throw new Error('the run was interrupted while it read its topology')
            }
            const late = Date.now() >= deadline
            if ('error' in read) {
                if (late && last) {
                    return last
                }
                if (late) {
                    throw read.error
                }
            } else {
                const nodes = nodesOf(read.wiring, EDGE_HOSTS)
                const missing = missingTargets(targets, nodes)
                const absent = absentGroupsOf(read.wiring, groups)
                const complete = missing.length === 0 && absent.length === 0
                const settled = complete && read.wiring.hash === previousHash
                last = { wiring: read.wiring, nodes, missing }
                if (settled || late) {
                    return last
                }
                previousHash = complete ? read.wiring.hash : undefined
            }
            await sleep(topologyEveryMs, undefined, { signal })
        }
    }

    const writerCpuFor = async (bars: Named[], window: DriveWindow, signal: AbortSignal): Promise<WriterCpu> => {
        if (!bars.some(({ name }) => name === 'writer_cpu_under')) {
            return []
        }
        if (manifest === undefined) {
            return { unsourced: 'the local stack has no Aurora writer to read CPU from' }
        }
        return environment.writerCpu(manifest, window, signal).catch((error: unknown) => ({
            unread: `the writer CPU read failed: ${messageOf(error)}`,
        }))
    }

    function writeSaved(
        verdict: RunVerdict,
        loaded: LoadedCard,
        provenance: Provenance,
        pair: ScorecardPair | undefined
    ): Promise<string | undefined> {
        return errorOf(() =>
            writeJson(verdict.evidenceDir, SAVED_RUN_FILE, {
                ...verdict,
                host,
                event: scorecardOf(verdict, loaded, provenance, pair),
            } satisfies SavedRun)
        )
    }

    const stage = {
        // A pair's control resets with its faulted run's routing, so the two runs differ in the fault alone.
        async judge(
            loaded: LoadedCard,
            signal: AbortSignal,
            role?: PairRole,
            routing: Routing = routingOf(loaded.card)
        ): Promise<Judged> {
            if (restartRequired !== undefined) {
                throw restartRequired
            }
            const { card, profile } = loaded
            const ownsManifest = manifest !== undefined && role !== 'control'
            if (ownsManifest && ranManifest) {
                throw new Error(
                    `This runner already ran run ${manifest.runId} from its run manifest; a run host runs one card per manifest.`
                )
            }
            ranManifest ||= ownsManifest
            const runId = ownsManifest ? manifest.runId : (manifest?.controlRunId ?? randomUUID())
            const startedAt = new Date().toISOString()
            const evidenceDir = path.join(stateDir, runId)
            const opened = runTarget.open(loaded, runId)
            const judge = createJudge(opened)
            const valves = createValves()
            const live = openLiveLog(evidenceDir)
            live.write({ type: 'start', at: Date.now(), runId, cardId: card.id, cardHash: loaded.cardHash })
            let outcome: Outcome = {
                status: 'invalid',
                statusReason: 'not started',
                invariants: [],
                measurements: [],
                admissions: [],
                bars: [],
            }
            let health: { stop(): Promise<DependencyLoss[]> } | undefined
            let dependencies: DependencyLoss[] = []
            let sampler: Sampler | undefined
            let sampled: Sampled = { samples: [], missed: [], host: [] }
            let probes: Probes | undefined
            let probed: Probed = { writer: [], queue: [] }
            let alerting: Alerts | undefined
            let alerted: AlertsRead | undefined
            const judging = new AbortController()
            let pendingJudgments = (): Promise<void> => Promise.resolve()
            let driven: DriveWindow | undefined
            let counters: CounterReading | undefined
            let offered: Offered | undefined
            let recorded: Wiring | undefined
            let runConfig: RunConfig | undefined
            const writerCpuReads: (DriveWindow & { read: WriterCpu })[] = []
            let phase: RunStop['phase'] = 'connect'
            const enter = (next: Exclude<RunStop['phase'], 'connect'>, at = Date.now(), driveForMs?: number): void => {
                phase = next
                live.write({ type: 'phase', at, phase: next, ...(driveForMs !== undefined && { driveForMs }) })
            }
            const readWriterCpu = async (window: DriveWindow, readSignal: AbortSignal): Promise<WriterCpu> => {
                const read = await writerCpuFor(card.bars, window, readSignal)
                if (card.bars.some(({ name }) => name === 'writer_cpu_under')) {
                    writerCpuReads.push({ startedAt: window.startedAt, endedAt: window.endedAt, read })
                }
                return read
            }
            try {
                await opened.connect()
                enter('reset')
                await environment
                    .reset(profile.settings, profile.replicas, { ...routing, liveness: card.liveness })
                    .catch((error: unknown) => {
                        restartRequired = new Error(
                            `The reset before run ${runId} failed and stopped the environment: ${messageOf(error)}. Restart the runner, then run the card again.`
                        )
                        throw error
                    })
                runConfig = await environment.runConfig()
                enter('seed')
                const seeded = await opened.seed(signal).catch((error: unknown) => {
                    if (error instanceof SeedingCutShort) {
                        restartRequired = new Error(
                            `The seeding stage of run ${runId} was cut short and its connections were destroyed, so a write it sent may still land in the next card. Restart the runner, then run the card again.`
                        )
                    }
                    throw error
                })
                await judge.open(seeded)
                const exitsBefore = environment.exits().length
                const { wiring, nodes, missing } = await settledWiring(
                    card.valves.map(({ target }) => target),
                    opened.groups,
                    signal
                )
                recorded = wiring
                if (missing.length > 0) {
                    throw new Error(
                        `the card targets ${missing.join(', ')}, which this run's topology does not have; it found ${nodes.join(', ')}`
                    )
                }
                health = watchDependencies(
                    () => environment.dependencyHealth().then(({ down }) => down),
                    HEALTH_INTERVAL_MS
                )
                const targets = environment
                    .roles()
                    .map(({ name, replica, metricsUrl }) => ({ role: name, replica, metricsUrl }))
                sampler = await startSampler(targets)
                alerting =
                    loaded.alerts &&
                    (await startAlerts({
                        alerts: loaded.alerts,
                        targets,
                        scrapeIntervalMs: alertScrapeIntervalMs,
                        onTransition: ({ at, latest, rule, instance, tier, state, value }) =>
                            live.write({
                                type: 'alert',
                                at,
                                ...(latest !== undefined && { latest }),
                                rule,
                                instance,
                                ...(tier !== undefined && { tier }),
                                state,
                                value,
                            }),
                    }))
                probes = await opened.probes(seeded.teamIds)
                const offers = await opened.offers()
                const driveStartedAt = Date.now()
                enter('drive', driveStartedAt, durationMs(card.drive.for))
                const sampling = { sampler, probes }
                void live.follow({
                    timeline: () => valves.timeline(),
                    samples: () => sampling.sampler.taken(),
                    queue: () => sampling.probes.queue(),
                    writer: () => sampling.probes.commits(),
                    journal: () => judge.evidence().journal,
                    truth: opened.truth,
                })
                await valves.start(card.valves, {
                    environment,
                    probe: opened.probe,
                    teams: seeded.teamIds,
                    commits: probes.commits,
                    manifest,
                    seed: card.seed,
                    startedAt: driveStartedAt,
                    endsAt: driveStartedAt + durationMs(card.drive.for),
                    terminationGraceMs:
                        profile.terminationGrace === undefined ? undefined : durationMs(profile.terminationGrace),
                })
                const windowOpen = new AbortController()
                void sleep(Math.max(0, driveStartedAt + durationMs(card.drive.for) - Date.now()), undefined, {
                    signal: windowOpen.signal,
                })
                    .then(() => valves.releaseAll())
                    .catch(() => undefined)
                const liveSignal = AbortSignal.any([signal, judging.signal])
                const watch = card.drive.stopOnBreak
                    ? watchRamp(
                          {
                              minOffered: card.drive.minOffered,
                              bars: card.bars,
                              gates: card.gates,
                              judgesRefusals: card.invariants.some(({ name }) => name === 'refused_at_intake'),
                              driveStartedAt,
                              hostCpuCeiling: profile.host?.cpuCeiling,
                              journal: () => judge.evidence().journal,
                              samples: () => sampling.sampler.taken(),
                              host: () => sampling.sampler.host(),
                              queue: () => sampling.probes.queue(),
                              admission: loaded.admission,
                              writerCpu: (window) => readWriterCpu(window, liveSignal),
                              targetLimit: opened.limit,
                          },
                          liveSignal
                      )
                    : undefined
                pendingJudgments = () => watch?.pending() ?? Promise.resolve()
                const recorder = watch
                    ? {
                          record: (unit: JournalEntry) => {
                              judge.record(unit)
                              watch.record(unit)
                          },
                      }
                    : judge
                const units = await drive(loaded, seeded, recorder, AbortSignal.any([signal, valves.refusal]), {
                    ...offers,
                    runId,
                    startedAt: driveStartedAt,
                    halt: watch?.halt,
                    gate: watch?.gate,
                }).finally(() => windowOpen.abort())
                const steps = drivenStepsOf(units.steps, driveStartedAt, card.drive.stopOnBreak === true)
                const driveWindow: DriveWindow = {
                    startedAt: driveStartedAt,
                    endedAt: Math.min(Date.now(), units.steps.at(-1)?.endedAt ?? Infinity),
                    ...(card.drive.warmUp !== undefined && {
                        warmedAt: driveStartedAt + durationMs(card.drive.warmUp),
                    }),
                }
                driven = driveWindow
                offered = { targetUnits: units.targetUnits, offeredUnits: units.offeredUnits }
                await valves.releaseAll()
                enter('converge')
                const converged = await judge.converge(durationMs(card.convergeWithin), signal)
                await pendingJudgments()
                const stop = watch?.stopped()
                enter('judge')
                const judgedAt = Date.now()
                probed = await probes.stop()
                sampled = await sampler.stop()
                await live.stop()
                dependencies = await health.stop()
                alerted = await alerting?.finish(driveWindow, valves.timeline(), judgedAt)
                const janitorResets = janitorResetsOf({ ...sampled, sampledFrom: sampler.sampledFrom })
                const unobserved = unobservedValvesOf(valves.timeline(), driveWindow)
                const checked = await judge.check(card.invariants, card.gates, { janitorResets, unobserved }, signal)
                const { unread, feedbackInFlight } = judge.evidence()
                const convergence: Convergence = {
                    ...converged,
                    ...(unread !== undefined && { unread }),
                    ...(feedbackInFlight !== undefined && { feedbackInFlight }),
                }
                const invariants = judgedInvariantsOf(checked, convergence)
                counters = card.measure.some(({ name }) => name === counterDrift.name)
                    ? await (opened.counters
                          ? readCounters(
                                opened.counters,
                                { teams: seeded.teamIds, from: Date.parse(startedAt) },
                                counterRead,
                                signal
                            )
                          : { unread: `the ${runTarget.name} target has no counter read` })
                    : undefined
                const evidence = {
                    ...judge.evidence(),
                    counters,
                    converged: converged.converged,
                    ...sampled,
                    ...probed,
                    sampledFrom: sampler.sampledFrom,
                    drive: driveWindow,
                    steps,
                    timeline: valves.timeline(),
                    unobserved,
                    exits: environment.exits().slice(exitsBefore),
                    ...(units.interrupted && { interrupted: true as const }),
                }
                const measurements = measure(card.measure, evidence)
                const admissions = admissionsOf(
                    loaded.admission,
                    baselineOf({ ...evidence, drive: admittedWindowOf(card.drive, driveWindow, units.steps) }),
                    units.steps[0]?.scale
                )
                const barEvidence = {
                    ...evidence,
                    hostCpuCeiling: profile.host?.cpuCeiling,
                    writerCpu: await readWriterCpu(driveWindow, signal),
                    settled: watch?.settled(),
                }
                const bars = judgeBars(card.bars, barEvidence)
                const ramp = card.drive.stopOnBreak
                    ? rampOf({
                          planned: stepsOf(card.drive),
                          steps: units.steps,
                          minOffered: card.drive.minOffered,
                          stop,
                          bars,
                          invariants,
                          gates: card.gates,
                          journal: evidence.journal,
                          admissions,
                          convergence,
                          rates: stepRatesOf(
                              units.steps,
                              evidence,
                              {
                                  lost: card.invariants.some(({ name }) => name === 'at_least_once'),
                                  duplicates: card.invariants.some(({ name }) => name === 'duplicate_sends'),
                              },
                              convergence
                          ),
                          readings: stepReadingsOf(card.bars, barEvidence),
                      })
                    : undefined
                const verdict = statusOf({
                    admissions,
                    minOffered: card.drive.minOffered,
                    units,
                    down: dependencies,
                    convergence,
                    invariants,
                    timeline: valves.timeline(),
                    exits: environment.exits().slice(exitsBefore),
                    writer: probed.writer,
                    drive: driveWindow,
                    bars,
                    ramp,
                })
                outcome = {
                    ...verdict,
                    ...windowsOf(admittedWindowOf(card.drive, driveWindow, units.steps), evidence.timeline),
                    units,
                    convergence,
                    janitorResets,
                    invariants,
                    measurements,
                    admissions,
                    bars,
                    ...(ramp && { ramp }),
                    ...(alerted && { alerts: alerted.coverage }),
                }
                if (signal.aborted) {
                    outcome = { ...outcome, status: 'invalid', statusReason: 'the run was interrupted' }
                } else if (valves.refusal.aborted) {
                    outcome = {
                        ...outcome,
                        status: 'invalid',
                        statusReason: unobservedReasonOf(valves.refusal.reason as ValveTimelineEntry),
                    }
                }
            } catch (error) {
                outcome = {
                    ...outcome,
                    status: 'invalid',
                    statusReason: `the run stopped: ${messageOf(error)}`,
                    stopped: { phase, stack: stackOf(error) },
                }
            } finally {
                judging.abort()
                await pendingJudgments()
                await valves.releaseAll()
                await alerting?.close()
                dependencies = (await health?.stop()) ?? dependencies
                probed = (await probes?.stop()) ?? probed
                sampled = (await sampler?.stop()) ?? sampled
                await live.stop()
                try {
                    await opened.close()
                } catch (error) {
                    restartRequired = new Error(
                        `The load producer of run ${runId} did not disconnect and may still send its buffered messages into this card. Restart the runner, then run the card again.`
                    )
                    const failed = `the load producer did not disconnect: ${messageOf(error)}`
                    outcome = {
                        ...outcome,
                        status: 'invalid',
                        statusReason: outcome.status === 'passed' ? failed : `${outcome.statusReason}; ${failed}`,
                    }
                }
            }
            const verdict: RunVerdict = {
                runId,
                ...outcome,
                cardId: card.id,
                cardHash: loaded.cardHash,
                profileHash: loaded.profileHash,
                ...(recorded && recorded.processes.length > 0 ? { topologyHash: recorded.hash } : {}),
                ...(runConfig?.configHash != null && { configHash: runConfig.configHash }),
                ...(runConfig?.services != null && { services: runConfig.services }),
                origin: 'local-agent',
                target: runTarget.name,
                timeline: valves.timeline(),
                startedAt,
                endedAt: new Date().toISOString(),
                evidenceDir,
            }
            const evidenceError = await errorOf(async () => {
                await opened.writeLogTails(evidenceDir)
                const { journal, truth } = judge.evidence()
                writeJson(evidenceDir, 'journal.json', journal)
                writeJson(evidenceDir, 'truth.json', truth)
                writeJson(evidenceDir, 'faults.json', { seed: card.seed, faults: valves.fired() })
                writeJson(evidenceDir, 'metrics.json', sampled)
                if (loaded.admission.load) {
                    writeJson(evidenceDir, 'load-targets.json', loaded.admission.load)
                }
                writeJson(evidenceDir, 'probes.json', { drive: driven ?? null, ...probed, dependencies })
                if (writerCpuReads.length > 0) {
                    writeJson(evidenceDir, 'writer-cpu.json', writerCpuReads)
                }
                if (counters !== undefined) {
                    writeJson(evidenceDir, 'counters.json', counters)
                }
                if (alerted !== undefined) {
                    writeFileSync(
                        path.join(evidenceDir, ALERTS_FILE),
                        alerted.lines.map((line) => `${JSON.stringify(line)}\n`).join('')
                    )
                }
                if (recorded) {
                    writeJson(evidenceDir, TOPOLOGY_FILE, { ...recorded, hosts: hostsOf(truth) })
                }
            })
            return { verdict, queue: probed.queue, drive: driven, units: offered, loaded, live, evidenceError }
        },

        async save(judged: Judged, pair?: ScorecardPair): Promise<Saved> {
            using live = judged.live
            const { loaded, verdict } = judged
            const provenance = provenanceOf()
            const saveError =
                judged.evidenceError === undefined ? await writeSaved(verdict, loaded, provenance, pair) : undefined
            const result = withEvidenceError(verdict, judged.evidenceError ?? saveError)
            live.write({
                type: 'end',
                at: Date.now(),
                status: result.status,
                statusReason: result.statusReason,
                ...(result.stopped && { stopped: result.stopped }),
            })
            return {
                result,
                scorecard: scorecardOf(result, loaded, provenance, pair),
                pair,
                loaded,
                provenance,
                saveError,
                written: judged.evidenceError === undefined && saveError === undefined,
            }
        },

        async resave(saved: Saved, pair: ScorecardPair): Promise<Saved> {
            const { loaded, provenance } = saved
            const rewriteError = saved.written ? await writeSaved(saved.result, loaded, provenance, pair) : undefined
            const result = withEvidenceError(saved.result, rewriteError)
            return { ...saved, result, scorecard: scorecardOf(result, loaded, provenance, pair), pair }
        },

        async publish({ result, scorecard, pair }: Saved, signal: AbortSignal): Promise<RunResult> {
            const written = await publish(scorecard, env, signal)
            const reported = await reportToStore({ scorecard, host }, env)
            return {
                ...result,
                recorded: written.recorded,
                captured: written.captured,
                scorecardError: written.problem,
                stored: reported.stored || undefined,
                storeError: reported.problem,
                ...(pair && { pair }),
            }
        },
    }

    return {
        async up(signal) {
            await environment.up(signal)
        },

        async run(loaded, signal) {
            return stage.publish(await stage.save(await stage.judge(loaded, signal)), signal)
        },

        async runPair(loaded, signal) {
            const control = await stage.judge(controlOf(loaded), signal, 'control', routingOf(loaded.card))
            const faulted = signal.aborted
                ? { missing: 'the run was interrupted before the faulted run' }
                : await stage.judge(loaded, signal).catch((error: unknown) => ({ missing: messageOf(error) }))
            const pair = pairOf(loaded, control, faulted)
            const saved = [await stage.save(control, { ...pair, role: 'control' })]
            if (!('missing' in faulted)) {
                saved.push(await stage.save(faulted, { ...pair, role: 'faulted' }))
            }
            const [savedControl, savedFaulted] = saved
            const reread = saved.some(({ saveError }) => saveError !== undefined)
                ? pairOf(
                      loaded,
                      { ...control, evidenceError: control.evidenceError ?? savedControl.saveError },
                      'missing' in faulted
                          ? faulted
                          : { ...faulted, evidenceError: faulted.evidenceError ?? savedFaulted?.saveError }
                  )
                : undefined
            const read = []
            for (const run of saved) {
                read.push(reread && run.pair ? await stage.resave(run, { ...reread, role: run.pair.role }) : run)
            }
            const results = []
            for (const run of read) {
                results.push(await stage.publish(run, signal))
            }
            return results
        },

        async down() {
            await environment.down()
        },
    }
}
