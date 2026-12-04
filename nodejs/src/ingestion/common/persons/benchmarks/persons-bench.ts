/**
 * Drives the person steps the way the analytics pipeline does (prefetch, then every token:distinct_id
 * group concurrently with its events in order, then the flush and the release) against the in-memory
 * PersonHog, and reports calls per 1,000 events, the leader's write verdicts, wall time and CPU.
 *
 *   npx tsx src/ingestion/common/persons/benchmarks/persons-bench.ts [scenario...]
 *
 * BENCH_SNAPSHOT=<path> writes the final persons, so two implementations can be compared on one seed.
 * BENCH_BACKEND=real runs against the PersonHog at PERSONHOG_ADDR instead (the router proxies identity), with
 * team ids from BENCH_TEAM_OFFSET so that runs do not share persons.
 */
import { DateTime } from 'luxon'
import { writeFileSync } from 'node:fs'
import { performance } from 'node:perf_hooks'

import { PersonHogClient } from '~/common/personhog/client'
import { createIdentityClients } from '~/common/personhog/identity-clients'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { FakePersonhog, FakePersonhogLatency } from '~/ingestion/common/persons/_tests/fake-personhog'
import { PluginEvent, Properties } from '~/plugin-scaffold'
import { Team } from '~/types'

import { createBenchTarget } from './persons-bench-target'

export interface BenchEvent {
    team: Team
    event: PluginEvent
    timestamp: DateTime
    processPerson: boolean
}

export interface BenchBatch {
    /** Fired without waiting, as the pipeline's prefetch step does. */
    prefetch(events: BenchEvent[]): void
    process(event: BenchEvent): Promise<string | undefined>
}

export interface BenchTarget {
    beginBatch(batchId: number): BenchBatch
    flush(): Promise<void>
    releaseBatch(batchId: number): void
}

interface Mix {
    /** Anonymous users only: the event carries $process_person_profile=false. */
    personless: number
    plain: number
    setOnceInitial: number
    setFiltered: number
    setChanged: number
    setSame: number
    unset: number
}

interface Scenario {
    name: string
    teams: number
    usersPerTeam: number
    zipf: number
    events: number
    batchSize: number
    concurrentBatches: number
    /** Chance per event that an anonymous user identifies. */
    identifyRate: number
    lastSeenTeamShare: number
    mix: Mix
    latency: FakePersonhogLatency
}

const DEFAULT_MIX: Mix = {
    personless: 0.3,
    plain: 0.3,
    setOnceInitial: 0.2,
    setFiltered: 0.1,
    setChanged: 0.03,
    setSame: 0.065,
    unset: 0.005,
}

const BASE: Omit<Scenario, 'name'> = {
    teams: 20,
    usersPerTeam: 5_000,
    zipf: 1.05,
    events: 100_000,
    batchSize: 500,
    concurrentBatches: 3,
    identifyRate: 0.01,
    lastSeenTeamShare: 0.5,
    mix: DEFAULT_MIX,
    latency: { identity: 0, leaderRead: 0, leaderWrite: 0, merge: 0 },
}

const NETWORK_LATENCY: FakePersonhogLatency = { identity: 2, leaderRead: 1, leaderWrite: 2, merge: 15 }

const SCENARIOS: Record<string, Scenario> = {
    // Zero latency: what the client itself costs in CPU.
    cpu: { ...BASE, name: 'cpu' },
    // Sequential batches, for comparing final state across implementations.
    deterministic: { ...BASE, name: 'deterministic', concurrentBatches: 1, events: 50_000 },
    mixed: { ...BASE, name: 'mixed', latency: NETWORK_LATENCY },
    'plain-heavy': {
        ...BASE,
        name: 'plain-heavy',
        latency: NETWORK_LATENCY,
        mix: { ...DEFAULT_MIX, personless: 0.2, plain: 0.6, setOnceInitial: 0.1, setFiltered: 0.05, setSame: 0.045 },
    },
    'merge-heavy': {
        ...BASE,
        name: 'merge-heavy',
        latency: NETWORK_LATENCY,
        identifyRate: 0.05,
        usersPerTeam: 20_000,
    },
    // Sized for a local debug-build PersonHog.
    real: { ...BASE, name: 'real', teams: 5, usersPerTeam: 2_000, events: 20_000 },
}

/** mulberry32: small, fast and seedable, so both implementations see the same events. */
function rng(seed: number): () => number {
    let state = seed >>> 0
    return () => {
        state = (state + 0x6d2b79f5) >>> 0
        let t = state
        t = Math.imul(t ^ (t >>> 15), t | 1)
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296
    }
}

function zipfSampler(n: number, s: number, random: () => number): () => number {
    const cdf = new Float64Array(n)
    let total = 0
    for (let i = 0; i < n; i++) {
        total += 1 / Math.pow(i + 1, s)
        cdf[i] = total
    }
    return () => {
        const target = random() * total
        let low = 0
        let high = n - 1
        while (low < high) {
            const mid = (low + high) >> 1
            if (cdf[mid] < target) {
                low = mid + 1
            } else {
                high = mid
            }
        }
        return low
    }
}

function eventUuid(index: number): string {
    const hex = index.toString(16).padStart(12, '0')
    return `00000000-0000-4000-8000-${hex}`
}

interface User {
    anonId: string
    userId: string
    identified: boolean
    planCounter: number
}

function generateEvents(scenario: Scenario, seed: number): BenchEvent[] {
    const random = rng(seed)
    const pickUser = zipfSampler(scenario.usersPerTeam, scenario.zipf, random)
    const teams: Team[] = []
    const users: User[][] = []
    const teamOffset = Number(process.env.BENCH_TEAM_OFFSET ?? 0)
    for (let t = 0; t < scenario.teams; t++) {
        const teamId = teamOffset + t + 1
        teams.push({
            id: teamId,
            project_id: teamId,
            uuid: `team-${teamId}`,
            person_processing_opt_out: false,
            extra_settings: { person_last_seen_at_enabled: t < scenario.teams * scenario.lastSeenTeamShare },
        } as unknown as Team)
        users.push(
            Array.from({ length: scenario.usersPerTeam }, (_, i) => ({
                anonId: `anon-${teamId}-${i}`,
                userId: `user-${teamId}-${i}`,
                identified: false,
                planCounter: 0,
            }))
        )
    }
    const start = DateTime.fromISO('2026-11-01T00:00:00Z', { zone: 'utc' })
    const events: BenchEvent[] = []
    const { mix } = scenario
    for (let index = 0; index < scenario.events; index++) {
        const team = teams[Math.floor(random() * teams.length)]
        const user = users[team.id - teamOffset - 1][pickUser()]
        const timestamp = start.plus({ milliseconds: index * 50 })
        let name = '$pageview'
        let distinctId = user.identified ? user.userId : user.anonId
        let properties: Properties = {}
        let processPerson = true
        if (!user.identified && random() < scenario.identifyRate) {
            name = '$identify'
            distinctId = user.userId
            properties = { $anon_distinct_id: user.anonId, $set: { email: `${user.userId}@example.com` } }
            user.identified = true
        } else {
            let roll = random()
            if (!user.identified && roll < mix.personless) {
                processPerson = false
                properties = { $process_person_profile: false }
            } else if ((roll -= mix.personless) < mix.plain) {
                properties = {}
            } else if ((roll -= mix.plain) < mix.setOnceInitial) {
                properties = {
                    $set_once: { $initial_referrer: 'direct', $initial_os: 'Mac OS X', $initial_browser: 'Chrome' },
                }
            } else if ((roll -= mix.setOnceInitial) < mix.setFiltered) {
                properties = {
                    $set: { $current_url: `https://example.com/page/${Math.floor(random() * 20)}`, $browser: 'Chrome' },
                }
            } else if ((roll -= mix.setFiltered) < mix.setChanged) {
                name = 'plan changed'
                properties = { $set: { plan: `plan-${user.planCounter++}` } }
            } else if ((roll -= mix.setChanged) < mix.setSame) {
                properties = { $set: { email: `${user.userId}@example.com` } }
            } else {
                properties = { $unset: ['plan'] }
            }
        }
        events.push({
            team,
            timestamp,
            processPerson,
            event: {
                distinct_id: distinctId,
                ip: null,
                site_url: '',
                team_id: team.id,
                now: timestamp.toISO()!,
                event: name,
                uuid: eventUuid(index),
                properties,
                timestamp: timestamp.toISO()!,
            },
        })
    }
    return events
}

function percentile(values: number[], p: number): number {
    if (values.length === 0) {
        return 0
    }
    const sorted = [...values].sort((a, b) => a - b)
    return sorted[Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length))]
}

async function runBatch(target: BenchTarget, batchId: number, events: BenchEvent[]): Promise<number> {
    const started = performance.now()
    const batch = target.beginBatch(batchId)
    batch.prefetch(events)
    const groups = new Map<string, BenchEvent[]>()
    for (const event of events) {
        const key = `${event.team.id}:${event.event.distinct_id}`
        const group = groups.get(key)
        if (group) {
            group.push(event)
        } else {
            groups.set(key, [event])
        }
    }
    await Promise.all(
        [...groups.values()].map(async (group) => {
            for (const event of group) {
                await batch.process(event)
            }
        })
    )
    try {
        await target.flush()
    } finally {
        target.releaseBatch(batchId)
    }
    return performance.now() - started
}

interface BenchBackend {
    repository: PersonHogPersonWriteRepository
    calls: Record<string, number>
    /** Leader write verdicts; the real leader answers only whether a write changed the person. */
    verdicts: Record<string, number>
    resolvedKeys: () => number
    fake?: FakePersonhog
    close: () => void
}

function fakeBackend(scenario: Scenario): BenchBackend {
    const fake = new FakePersonhog(scenario.latency)
    return {
        repository: fake.asRepository(),
        calls: fake.calls,
        verdicts: fake.verdicts,
        resolvedKeys: () => fake.resolvedKeys,
        fake,
        close: () => undefined,
    }
}

function realBackend(): BenchBackend {
    const addr = process.env.PERSONHOG_ADDR
    if (!addr) {
        throw new Error('BENCH_BACKEND=real needs PERSONHOG_ADDR')
    }
    const router = PersonHogClient.fromConfig({ addr, timeoutMs: 10_000, clientName: 'persons-bench' })
    const identity = createIdentityClients({ addr, timeoutMs: 10_000, clientName: 'persons-bench' })
    const real = new PersonHogPersonWriteRepository(router, identity.identity, 'persons-bench')
    const calls: Record<string, number> = {}
    const verdicts: Record<string, number> = { updated: 0, unchanged: 0 }
    let resolvedKeys = 0
    const repository = new Proxy(real, {
        get(target, property, receiver) {
            const value = Reflect.get(target, property, receiver)
            if (typeof value !== 'function') {
                return value
            }
            return (...args: unknown[]) => {
                const method = String(property)
                calls[method] = (calls[method] ?? 0) + 1
                if (method.startsWith('resolve')) {
                    resolvedKeys += (args[0] as unknown[]).length
                }
                const result = value.apply(target, args)
                if (method === 'updatePersonProperties') {
                    ;(result as Promise<{ updated: boolean }>).then(
                        (answer) => (verdicts[answer.updated ? 'updated' : 'unchanged'] += 1),
                        () => undefined
                    )
                }
                return result
            }
        },
    })
    return {
        repository,
        calls,
        verdicts,
        resolvedKeys: () => resolvedKeys,
        close: () => {
            router.close()
            identity.close()
        },
    }
}

async function runScenario(scenario: Scenario, seed: number): Promise<Record<string, unknown>> {
    if (process.env.BENCH_CONCURRENT_BATCHES) {
        scenario = { ...scenario, concurrentBatches: Number(process.env.BENCH_CONCURRENT_BATCHES) }
    }
    const events = generateEvents(scenario, seed)
    const backend = process.env.BENCH_BACKEND === 'real' ? realBackend() : fakeBackend(scenario)
    const target = createBenchTarget(backend.repository)
    const batches: BenchEvent[][] = []
    for (let offset = 0; offset < events.length; offset += scenario.batchSize) {
        batches.push(events.slice(offset, offset + scenario.batchSize))
    }

    const batchMs: number[] = []
    const cpuBefore = process.cpuUsage()
    const started = performance.now()
    let next = 0
    const lanes = Array.from({ length: scenario.concurrentBatches }, async () => {
        while (next < batches.length) {
            const batchId = next++
            batchMs.push(await runBatch(target, batchId, batches[batchId]))
        }
    })
    await Promise.all(lanes)
    const wallMs = performance.now() - started
    const cpu = process.cpuUsage(cpuBefore)

    const perThousand = (count: number): number => Math.round((count / events.length) * 1000 * 10) / 10
    backend.close()
    const writes = backend.calls.updatePersonProperties ?? 0
    const report = {
        scenario: scenario.name,
        events: events.length,
        personless: events.filter((event) => !event.processPerson).length,
        identifies: events.filter((event) => event.event.event === '$identify').length,
        wallMs: Math.round(wallMs),
        eventsPerSec: Math.round(events.length / (wallMs / 1000)),
        cpuUsPerEvent: Math.round(((cpu.user + cpu.system) / events.length) * 10) / 10,
        batchMsP50: Math.round(percentile(batchMs, 50)),
        batchMsP99: Math.round(percentile(batchMs, 99)),
        callsPer1kEvents: Object.fromEntries(
            Object.entries(backend.calls).map(([method, count]) => [method, perThousand(count)])
        ),
        totalCallsPer1kEvents: perThousand(Object.values(backend.calls).reduce((sum, count) => sum + count, 0)),
        resolvedKeysPer1kEvents: perThousand(backend.resolvedKeys()),
        writeVerdicts: { ...backend.verdicts },
        writesChangingNothingPct:
            writes === 0 ? 0 : Math.round(((writes - backend.verdicts.updated) / writes) * 1000) / 10,
    }
    const snapshotPath = process.env.BENCH_SNAPSHOT
    if (snapshotPath && backend.fake) {
        const persons = backend.fake
            .snapshot()
            .map(({ person, distinctIds }) => ({
                team: person.team_id,
                distinctIds,
                properties: person.properties,
                isIdentified: person.is_identified,
                lastSeenAt: person.last_seen_at?.toISO() ?? null,
                createdAt: person.created_at.toISO(),
            }))
            .sort((a, b) => a.team - b.team || a.distinctIds[0].localeCompare(b.distinctIds[0]))
        writeFileSync(`${snapshotPath}.${scenario.name}.json`, JSON.stringify(persons, null, 1))
    }
    return report
}

async function main(): Promise<void> {
    const names = process.argv.slice(2)
    const seed = Number(process.env.BENCH_SEED ?? 42)
    const selected = names.length > 0 ? names : Object.keys(SCENARIOS)
    for (const name of selected) {
        const scenario = SCENARIOS[name]
        if (!scenario) {
            throw new Error(`unknown scenario ${name}; known: ${Object.keys(SCENARIOS).join(', ')}`)
        }
        const report = await runScenario(scenario, seed)
        console.log(JSON.stringify(report))
    }
}

void main().then(
    () => process.exit(0),
    (error) => {
        console.error(error)
        process.exit(1)
    }
)
