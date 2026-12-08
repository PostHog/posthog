import { readFileSync } from 'fs'
import path from 'path'
import { parse } from 'yaml'
import { z } from 'zod'

import type { AdmissionTargets, DerivedLoad } from '../cards/load-targets'
import { Card, Profile, stepsOf } from '../cards/schema'
import type { Role } from '../environment/roles'
import type { RoleExit } from '../environment/supervisor'
import type { BarResult } from '../judge/bars'
import type { Convergence, InvariantResult } from '../judge/judge'
import type { Baseline } from '../judge/measurements'
import type { WriterSample } from '../probe/writer-probe'
import type { ValveTimelineEntry } from '../valves/valves'
import { Admission, Verdict, admissionsOf, judgedInvariantsOf, statusOf } from './status'

const HELD: Verdict = {
    admissions: [],
    minOffered: 0.9,
    units: { targetUnits: 60, offeredUnits: 60, steps: [] },
    down: [],
    convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000 },
    invariants: [{ name: 'at_least_once', passed: true, observed: 0, unitIds: [] }],
    timeline: [],
    exits: [],
    writer: [],
    drive: { startedAt: Date.UTC(2026, 0, 5, 10, 0, 0), endedAt: Date.UTC(2026, 0, 5, 10, 0, 50) },
    bars: [],
}

const yamlOf = (...file: string[]): unknown => parse(readFileSync(path.join(__dirname, '..', ...file), 'utf8'))
const FAILOVER_AT_SCALE = Card.parse(yamlOf('cards', 'cyclotron-failover-at-scale.yaml'))
const { traffic } = Profile.parse(yamlOf('profiles', `${FAILOVER_AT_SCALE.profile}.yaml`))
const unitsPerSecond = FAILOVER_AT_SCALE.drive.traffic.reduce(
    (sum, { name }) => sum + z.object({ ratePerSecond: z.number() }).parse(traffic[name]).ratePerSecond,
    0
)
const failoverSteps = stepsOf(FAILOVER_AT_SCALE.drive)
const FAILOVER_TARGET = failoverSteps.reduce(
    (sum, { scale, fromMs, toMs }) => sum + (unitsPerSecond * scale * (toMs - fromMs)) / 1000,
    0
)
const IN_FLIGHT_AT_CUTOFF = Math.ceil(unitsPerSecond * failoverSteps.at(-1)!.scale)
const FAILOVER_SHORT_BY_ONE_PERCENT = Math.floor(FAILOVER_TARGET * 0.99)

const REFUSED_LOAD: Admission = { name: 'load', passed: false, reason: 'email claims 1/s, not within 10% of 4/s' }

const BROKEN = { name: 'at_least_once', passed: false, observed: 2, violation: 'run-1 email: lost', unitIds: ['run-1'] }

const IN_FLIGHT = 'feedback in flight at the final read: the edge was still posting the feedback of 2 sends'

const UNJUDGED: InvariantResult = {
    name: 'no_loss',
    passed: false,
    observed: 0,
    unitIds: [],
    unjudged: 'the truth could not be read: socket hang up',
}

const EMAIL_WORKER = 'cdp-cyclotron-worker-email'
const HOGFLOW_WORKER = 'cdp-cyclotron-worker-hogflow'
const EVENTS_CONSUMER = 'cdp-processed-events'

const at = (second: number): string => new Date(Date.UTC(2026, 0, 5, 10, 0, second)).toISOString()

const killed = (role: string, applied: number, released?: number): ValveTimelineEntry => ({
    valve: 'role.kill',
    target: role,
    requestedAt: at(0),
    appliedAt: at(applied),
    observedAt: at(applied),
    releasedAt: released === undefined ? undefined : at(released),
})

const failedOver: ValveTimelineEntry = {
    valve: 'pg.failover',
    target: 'cyclotron',
    requestedAt: at(0),
    intentAt: at(10),
    appliedAt: at(10),
    observedAt: at(12),
    releaseIntentAt: at(30),
    releasedAt: at(32),
}

const dropped = (from: number, to: number): ValveTimelineEntry => ({
    valve: 'pg.drop_connections',
    target: 'postgres',
    requestedAt: at(0),
    intentAt: at(from),
    appliedAt: at(from),
    observedAt: at(from),
    releasedAt: at(to),
})

const probed = (failing: (second: number) => string | false): WriterSample[] =>
    Array.from({ length: 56 }, (_, second) => {
        const failure = failing(second)
        const sample = { at: Date.parse(at(second)), monoMs: second * 1000, latencyMs: 5 }
        return failure === false
            ? { ...sample, ok: true }
            : { ...sample, ok: false, ...(failure === 'timeout' ? {} : { sqlstate: failure }) }
    })

const exited = (role: Role, second: number, byValve = false, replica = 0): RoleExit => ({
    role,
    replica,
    at: at(second),
    code: null,
    signal: 'SIGKILL',
    byValve,
})

const exitedWithError = (role: Role, second: number): RoleExit => ({ ...exited(role, second), code: 1, signal: null })

describe('statusOf', () => {
    const UNSOURCED: BarResult = {
        name: 'writer_cpu_under',
        unit: '%',
        limit: 70,
        passed: false,
        unjudged: 'the local stack has no Aurora writer to read CPU from',
    }

    it.each<[string, Partial<Verdict>, string, string]>([
        ['every invariant held', {}, 'passed', 'every invariant held'],
        ['an invariant failed', { invariants: [BROKEN] }, 'failed', 'at_least_once failed: run-1 email: lost'],
        [
            'the stack did not converge',
            { convergence: { converged: false, unfinishedJobs: 4, unrecorded: ['run-1', 'run-2'], tookMs: 120000 } },
            'failed',
            'not converged: 4 unfinished jobs, 2 units without a delivery record',
        ],
        [
            'the generator offered under minOffered',
            { units: { targetUnits: 60, offeredUnits: 53, steps: [] }, invariants: [BROKEN] },
            'invalid',
            'the generator offered 53 of 60 units, under minOffered 0.9',
        ],
        [
            'cyclotron-failover-at-scale short only by the units it sent in the last second before its cutoff',
            {
                minOffered: FAILOVER_AT_SCALE.drive.minOffered,
                units: { targetUnits: FAILOVER_TARGET, offeredUnits: FAILOVER_TARGET - IN_FLIGHT_AT_CUTOFF, steps: [] },
            },
            'passed',
            'every invariant held',
        ],
        [
            'cyclotron-failover-at-scale short by 1% of its units, more than were in flight at its cutoff',
            {
                minOffered: FAILOVER_AT_SCALE.drive.minOffered,
                units: { targetUnits: FAILOVER_TARGET, offeredUnits: FAILOVER_SHORT_BY_ONE_PERCENT, steps: [] },
            },
            'invalid',
            `the generator offered ${FAILOVER_SHORT_BY_ONE_PERCENT} of ${FAILOVER_TARGET} units, under minOffered 0.999`,
        ],
        [
            'a ramp that broke at a step before a later step fell short of minOffered',
            {
                units: { targetUnits: 60, offeredUnits: 53, steps: [] },
                ramp: { end: 'broke', sustainedScale: 1, reason: 'writer_cpu_under broke at the 2x step' },
            },
            'failed',
            'the ramp broke: writer_cpu_under broke at the 2x step',
        ],
        [
            'a role was killed by its valve and every invariant held',
            { timeline: [killed(EMAIL_WORKER, 10, 11)], exits: [exited(EMAIL_WORKER, 10, true)] },
            'passed',
            'every invariant held',
        ],
        [
            'a role exited without a valve causing it',
            { exits: [exited(HOGFLOW_WORKER, 20)] },
            'failed',
            `${HOGFLOW_WORKER} exited (SIGKILL) without a valve causing it`,
        ],
        [
            'its liveness probe killed a role while its reads were throttled',
            {
                timeline: [{ ...failedOver, valve: 'pg.read_throttle', target: 'reader' }],
                exits: [{ ...exited(EVENTS_CONSUMER, 20), byLiveness: true }],
            },
            'failed',
            `${EVENTS_CONSUMER} was killed by its liveness probe, while pg.read_throttle on reader was applied`,
        ],
        [
            'its liveness probe stopped a role cleanly while its connections were dropped',
            {
                timeline: [dropped(18, 22)],
                exits: [{ ...exited(EVENTS_CONSUMER, 20), code: 0, signal: null, byLiveness: true }],
            },
            'failed',
            `${EVENTS_CONSUMER} was killed by its liveness probe, while pg.drop_connections on postgres was applied`,
        ],
        [
            'a second replica exited while its role was killed on replica 0',
            {
                timeline: [killed(EMAIL_WORKER, 10, 11)],
                exits: [exited(EMAIL_WORKER, 10, true), exited(EMAIL_WORKER, 10, false, 1)],
            },
            'failed',
            `${EMAIL_WORKER}-1 exited (SIGKILL) without a valve causing it`,
        ],
        [
            'a valve was never observed',
            { timeline: [{ valve: 'role.kill', target: EMAIL_WORKER, requestedAt: at(0), error: 'never applied' }] },
            'invalid',
            `role.kill on ${EMAIL_WORKER} was not observed: never applied`,
        ],
        [
            'an invariant could not be judged',
            { invariants: [UNJUDGED] },
            'invalid',
            'no_loss was not judged: the truth could not be read: socket hang up',
        ],
        [
            'an invariant could not be judged only because a valve was never observed',
            {
                timeline: [{ valve: 'role.kill', target: EMAIL_WORKER, requestedAt: at(0), error: 'never applied' }],
                invariants: [{ ...UNJUDGED, unjudged: `role.kill on ${EMAIL_WORKER} was not observed: never applied` }],
            },
            'invalid',
            `role.kill on ${EMAIL_WORKER} was not observed: never applied`,
        ],
        [
            'an invariant failed while another could not be judged',
            { invariants: [BROKEN, UNJUDGED] },
            'failed',
            'no_loss was not judged: the truth could not be read: socket hang up; at_least_once failed: run-1 email: lost',
        ],
        [
            'a valve applied only after the drive ended',
            {
                timeline: [
                    {
                        ...failedOver,
                        intentAt: at(52),
                        appliedAt: at(52),
                        observedAt: at(53),
                        releaseIntentAt: at(54),
                        releasedAt: at(55),
                    },
                ],
            },
            'invalid',
            'pg.failover on cyclotron was not observed: applied after the drive ended',
        ],
        [
            'a valve that failed to apply after the drive ended',
            {
                timeline: [
                    {
                        valve: 'role.freeze',
                        target: EMAIL_WORKER,
                        requestedAt: at(51),
                        intentAt: at(52),
                        error: `${EMAIL_WORKER} is not running`,
                    },
                ],
            },
            'invalid',
            `role.freeze on ${EMAIL_WORKER} was not observed: ${EMAIL_WORKER} is not running`,
        ],
        [
            'a valve that applied after the drive ended but was never observed',
            {
                timeline: [
                    {
                        valve: 'role.kill',
                        target: EMAIL_WORKER,
                        requestedAt: at(51),
                        intentAt: at(52),
                        appliedAt: at(52),
                        releasedAt: at(52),
                        error: `${EMAIL_WORKER} is not running`,
                    },
                ],
            },
            'invalid',
            `role.kill on ${EMAIL_WORKER} was not observed: ${EMAIL_WORKER} is not running`,
        ],
        [
            'an invariant failed while a valve was never observed',
            {
                timeline: [{ valve: 'role.kill', target: EMAIL_WORKER, requestedAt: at(0), error: 'never applied' }],
                invariants: [BROKEN],
            },
            'failed',
            `role.kill on ${EMAIL_WORKER} was not observed: never applied; at_least_once failed: run-1 email: lost`,
        ],
        [
            'a bar broke at a ramp step while every invariant held',
            {
                bars: [
                    {
                        name: 'pickup_p99_under',
                        unit: 's',
                        limit: 5,
                        passed: false,
                        breakingPoint: {
                            scale: 10,
                            at: at(30),
                            offeredPerSecond: 12.34,
                            key: 'hogflow',
                            value: 10,
                            part: 'role:cdp-cyclotron-worker-hogflow',
                        },
                    },
                ],
            },
            'failed',
            'pickup_p99_under broke at the 10x step, 12.3 units/s offered: hogflow 10 s',
        ],
        [
            'a ramp that stopped at a harness limit in the step where a bar broke',
            {
                bars: [
                    {
                        name: 'pickup_p99_under',
                        unit: 's',
                        limit: 5,
                        passed: false,
                        breakingPoint: { scale: 5, at: at(30), offeredPerSecond: 0, value: 10, part: 'role:x' },
                    },
                ],
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 2,
                    reason: 'the generator offered 0 of 600 units in the 5x step, under minOffered 0.9',
                },
            },
            'invalid',
            'the ramp hit a harness limit: the generator offered 0 of 600 units in the 5x step, under minOffered 0.9',
        ],
        [
            'a ramp that broke before a later step whose bar could not be judged',
            {
                bars: [
                    {
                        name: 'pickup_p99_under',
                        unit: 's',
                        limit: 5,
                        passed: false,
                        breakingPoint: { scale: 2, at: at(30), offeredPerSecond: 2, value: 10, part: 'role:x' },
                    },
                    {
                        name: 'writer_cpu_under',
                        unit: '%',
                        limit: 70,
                        passed: false,
                        unjudged: 'no writer CPU reading in the 5x step',
                        harnessLimit: { scale: 5, by: 'run_host' },
                    },
                ],
                ramp: { end: 'broke', sustainedScale: 1, reason: 'pickup_p99_under broke at the 2x step' },
            },
            'failed',
            'the ramp broke: pickup_p99_under broke at the 2x step',
        ],
        [
            'a ramp whose intake broke mid-ramp and whose judge could not read the final state',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: null,
                    unrecorded: ['run-1'],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
                invariants: [
                    { ...BROKEN, crossedBy: 'run-1' },
                    { name: 'refused_at_intake', passed: false, observed: 3, unitIds: ['run-9'], crossedBy: 'run-9' },
                ],
                ramp: { end: 'broke', sustainedScale: 1, reason: 'refused_at_intake broke at the 2x step' },
            },
            'failed',
            'the ramp broke: refused_at_intake broke at the 2x step; the judge could not read the final state: The operation was aborted due to timeout',
        ],
        [
            'a run that held while SES feedback was still in flight at the final read',
            { convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 } },
            'invalid',
            IN_FLIGHT,
        ],
        [
            'a ramp that held to its ceiling while SES feedback was still in flight at the final read',
            {
                convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 },
                ramp: { end: 'ceiling', sustainedScale: 10, reason: 'every step held up to the 10x ceiling' },
            },
            'invalid',
            IN_FLIGHT,
        ],
        [
            'a ramp whose intake broke mid-ramp while SES feedback was still in flight, on a card without no_loss',
            {
                convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 },
                invariants: [
                    { name: 'refused_at_intake', passed: false, observed: 3, unitIds: ['run-9'], crossedBy: 'run-9' },
                ],
                ramp: { end: 'broke', sustainedScale: 1, reason: 'refused_at_intake broke at the 2x step' },
            },
            'failed',
            `the ramp broke: refused_at_intake broke at the 2x step; ${IN_FLIGHT}`,
        ],
        [
            'a ramp whose intake broke mid-ramp while SES feedback was still in flight at the final read',
            {
                convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 },
                invariants: [
                    { ...BROKEN, crossedBy: 'run-1' },
                    { name: 'refused_at_intake', passed: false, observed: 3, unitIds: ['run-9'], crossedBy: 'run-9' },
                    { ...UNJUDGED, unjudged: IN_FLIGHT },
                ],
                ramp: { end: 'broke', sustainedScale: 1, reason: 'refused_at_intake broke at the 2x step' },
            },
            'failed',
            `the ramp broke: refused_at_intake broke at the 2x step; no_loss was not judged: ${IN_FLIGHT}`,
        ],
        [
            'a ramp that hit a harness limit while SES feedback was still in flight at the final read',
            {
                convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 },
                invariants: [
                    { ...BROKEN, crossedBy: 'run-1' },
                    { ...UNJUDGED, unjudged: IN_FLIGHT },
                ],
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 1,
                    reason: 'the generator offered 0 of 600 units in the 2x step, under minOffered 0.9',
                },
            },
            'invalid',
            `the ramp hit a harness limit: the generator offered 0 of 600 units in the 2x step, under minOffered 0.9; no_loss was not judged: ${IN_FLIGHT}`,
        ],
        [
            'a ramp that hit a harness limit and did not converge with no job left',
            {
                convergence: { converged: false, unfinishedJobs: 0, unrecorded: [], tookMs: 120_000 },
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 1,
                    reason: 'the generator offered 0 of 600 units in the 2x step, under minOffered 0.9',
                },
            },
            'invalid',
            'the ramp hit a harness limit: the generator offered 0 of 600 units in the 2x step, under minOffered 0.9',
        ],
        [
            'a run that held but whose judge could not read the final state',
            {
                convergence: {
                    converged: true,
                    unfinishedJobs: 0,
                    unrecorded: [],
                    tookMs: 1000,
                    unread: 'The operation was aborted due to timeout',
                },
            },
            'invalid',
            'the judge could not read the final state: The operation was aborted due to timeout',
        ],
        [
            'a run whose judge could not read the job count at the deadline',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: null,
                    unrecorded: ['run-1'],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
            },
            'invalid',
            'the judge could not read the final state: The operation was aborted due to timeout',
        ],
        [
            'a run whose backlog did not drain, though its judge could not read the final truth',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: 5,
                    unrecorded: [],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
            },
            'failed',
            'the judge could not read the final state: The operation was aborted due to timeout; not converged: 5 unfinished jobs, 0 units without a delivery record',
        ],
        [
            'a run whose queue drained with a delivery missing, though a later read failed',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: 0,
                    unrecorded: ['run-1'],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
                invariants: [BROKEN],
            },
            'failed',
            'the judge could not read the final state: The operation was aborted due to timeout; not converged: 0 unfinished jobs, 1 units without a delivery record; at_least_once failed: run-1 email: lost',
        ],
        [
            'a ramp that held but whose judge could not read the job count at the deadline',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: null,
                    unrecorded: ['run-1'],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
                ramp: { end: 'ceiling', sustainedScale: 10, reason: 'every step held up to the 10x ceiling' },
            },
            'invalid',
            'the judge could not read the final state: The operation was aborted due to timeout',
        ],
        [
            'a ramp that held with a delivery missing after its queue drained, though a later read failed',
            {
                convergence: {
                    converged: false,
                    unfinishedJobs: 0,
                    unrecorded: ['run-1'],
                    tookMs: 120_000,
                    unread: 'The operation was aborted due to timeout',
                },
                invariants: [BROKEN],
                ramp: { end: 'ceiling', sustainedScale: 10, reason: 'every step held up to the 10x ceiling' },
            },
            'failed',
            'not converged: 0 unfinished jobs, 1 units without a delivery record; at_least_once failed: run-1 email: lost; the judge could not read the final state: The operation was aborted due to timeout',
        ],
        [
            'a ramp that stopped at a harness limit before the step whose unit broke an invariant',
            {
                invariants: [{ ...BROKEN, crossedBy: 'run-1' }],
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 1,
                    reason: 'the generator offered 200 of 240 units in the 2x step, under minOffered 0.9',
                },
            },
            'invalid',
            'the ramp hit a harness limit: the generator offered 200 of 240 units in the 2x step, under minOffered 0.9',
        ],
        [
            'a ramp that stopped at a harness limit at the step whose accepted unit never delivered',
            {
                convergence: { converged: false, unfinishedJobs: 1, unrecorded: ['run-1'], tookMs: 120_000 },
                invariants: [{ ...BROKEN, crossedBy: 'run-1' }],
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 1,
                    reason: 'the generator offered 200 of 240 units in the 2x step, under minOffered 0.9',
                },
            },
            'invalid',
            'the ramp hit a harness limit: the generator offered 200 of 240 units in the 2x step, under minOffered 0.9',
        ],
        [
            'a ramp that held up to its ceiling',
            { ramp: { end: 'ceiling', sustainedScale: 5, reason: 'every step held up to the 5x ceiling' } },
            'passed',
            'every invariant held',
        ],
        [
            'a ramp that ran to its ceiling but lost deliveries and sent duplicates under the hard limit',
            {
                convergence: { converged: false, unfinishedJobs: 0, unrecorded: ['run-1', 'run-2'], tookMs: 120_000 },
                invariants: [
                    { ...BROKEN, crossedBy: 'run-1' },
                    { name: 'duplicate_sends', passed: false, observed: 1, unitIds: ['run-3'], crossedBy: 'run-3' },
                ],
                ramp: {
                    end: 'ceiling',
                    sustainedScale: 5,
                    reason: 'every step held up to the 5x ceiling',
                    rates: [
                        {
                            index: 0,
                            scale: 1,
                            expected: 120,
                            lost: 0,
                            lossRate: 0,
                            sent: 119,
                            duplicates: 1,
                            duplicateRate: 1 / 119,
                            refused: 0,
                            refusedRate: 0,
                        },
                        {
                            index: 1,
                            scale: 2,
                            expected: 240,
                            lost: 2,
                            lossRate: 2 / 240,
                            sent: 238,
                            duplicates: 0,
                            duplicateRate: 0,
                            refused: 0,
                            refusedRate: 0,
                        },
                    ],
                },
            },
            'failed',
            'the ramp ran to its last step, but lost 2 of 360 deliveries (0.56%): 2 in the 2x step; sent 1 duplicate of 357 deliveries (0.28%): 1 in the 1x step',
        ],
        [
            'a ramp that ran to its ceiling with a confirmed duplicate while SES feedback was still in flight',
            {
                convergence: { converged: true, unfinishedJobs: 0, unrecorded: [], tookMs: 1000, feedbackInFlight: 2 },
                invariants: [
                    { name: 'duplicate_sends', passed: false, observed: 1, unitIds: ['run-3'], crossedBy: 'run-3' },
                    { ...UNJUDGED, unjudged: IN_FLIGHT },
                ],
                ramp: {
                    end: 'ceiling',
                    sustainedScale: 1,
                    reason: 'every step held up to the 1x ceiling',
                    rates: [
                        {
                            index: 0,
                            scale: 1,
                            expected: 120,
                            lost: 0,
                            lossRate: 0,
                            sent: 120,
                            duplicates: 1,
                            duplicateRate: 1 / 120,
                            refused: 0,
                            refusedRate: 0,
                        },
                    ],
                },
            },
            'failed',
            `the ramp ran to its last step, but sent 1 duplicate of 120 deliveries (0.83%): 1 in the 1x step; no_loss was not judged: ${IN_FLIGHT}`,
        ],
        [
            'a ramp that ran to its ceiling with duplicates the janitor resets allow',
            {
                ramp: {
                    end: 'ceiling',
                    sustainedScale: 5,
                    reason: 'every step held up to the 5x ceiling',
                    rates: [
                        {
                            index: 0,
                            scale: 1,
                            expected: 120,
                            lost: 0,
                            lossRate: 0,
                            sent: 120,
                            duplicates: 1,
                            duplicateRate: 1 / 120,
                            refused: 0,
                            refusedRate: 0,
                        },
                    ],
                },
                invariants: [{ name: 'duplicate_sends', passed: true, observed: 1, unitIds: ['run-3'] }],
            },
            'passed',
            'every invariant held',
        ],
        [
            'a ramp that ran to its ceiling whose last delivery arrived only after the convergence deadline',
            {
                convergence: { converged: false, unfinishedJobs: 0, unrecorded: ['run-1'], tookMs: 120_000 },
                invariants: [{ name: 'at_least_once', passed: true, observed: 0, unitIds: [] }],
                ramp: { end: 'ceiling', sustainedScale: 5, reason: 'every step held up to the 5x ceiling' },
            },
            'failed',
            'not converged: 0 unfinished jobs, 1 units without a delivery record',
        ],
        [
            'a ramp that ran to its ceiling on a card that does not judge at_least_once, with units left unrecorded',
            {
                convergence: { converged: false, unfinishedJobs: 0, unrecorded: ['run-1', 'run-2'], tookMs: 120_000 },
                invariants: [{ name: 'duplicate_sends', passed: true, observed: 0, unitIds: [] }],
                ramp: { end: 'ceiling', sustainedScale: 5, reason: 'every step held up to the 5x ceiling' },
            },
            'failed',
            'not converged: 0 unfinished jobs, 2 units without a delivery record',
        ],
        [
            'a ramp that held up to its ceiling with a bar the stack has no source for',
            {
                ramp: {
                    end: 'ceiling',
                    sustainedScale: 5,
                    reason: 'every judged bar held up to the 5x ceiling; writer_cpu_under was not judged: the local stack has no Aurora writer to read CPU from',
                },
                bars: [UNSOURCED],
            },
            'invalid',
            'writer_cpu_under was not judged: the local stack has no Aurora writer to read CPU from',
        ],
        [
            'a ramp that broke with a bar the stack has no source for',
            {
                ramp: { end: 'broke', sustainedScale: 1, reason: 'pickup_p99_under broke at the 2x step' },
                bars: [UNSOURCED],
            },
            'failed',
            'the ramp broke: pickup_p99_under broke at the 2x step; writer_cpu_under was not judged: the local stack has no Aurora writer to read CPU from',
        ],
        [
            'a ramp that stopped at a harness limit while an invariant no unit crossed failed',
            {
                invariants: [
                    {
                        name: 'resident_backlog_intact',
                        passed: false,
                        observed: 3,
                        violation: '3 rows lost',
                        unitIds: [],
                    },
                ],
                ramp: {
                    end: 'harness_limit',
                    sustainedScale: 1,
                    reason: 'the generator offered 200 of 240 units in the 2x step, under minOffered 0.9',
                },
            },
            'failed',
            'resident_backlog_intact failed: 3 rows lost',
        ],
        [
            'a bar could not be judged',
            {
                bars: [
                    {
                        name: 'writer_cpu_under',
                        unit: '%',
                        limit: 70,
                        passed: false,
                        unjudged: 'no writer CPU reading off a run host in the 1x step',
                    },
                ],
            },
            'invalid',
            'writer_cpu_under was not judged: no writer CPU reading off a run host in the 1x step',
        ],
        [
            'a valve was observed but not released',
            {
                timeline: [
                    { ...killed(EMAIL_WORKER, 10), valve: 'ses.throttle', target: 'ses', error: 'edge answered 500' },
                ],
                invariants: [BROKEN],
            },
            'invalid',
            'ses.throttle on ses was not released: edge answered 500',
        ],
        [
            'a role crashed on its own, so the valve on it found nothing running',
            {
                timeline: [
                    {
                        valve: 'role.kill',
                        target: EMAIL_WORKER,
                        requestedAt: at(0),
                        error: `${EMAIL_WORKER} is not running`,
                    },
                ],
                exits: [exited(EMAIL_WORKER, 20)],
            },
            'failed',
            `${EMAIL_WORKER} exited (SIGKILL) without a valve causing it; role.kill on ${EMAIL_WORKER} was not observed: ${EMAIL_WORKER} is not running`,
        ],
        [
            'another role crashed while a valve was never observed',
            {
                timeline: [{ valve: 'role.kill', target: EMAIL_WORKER, requestedAt: at(0), error: 'never applied' }],
                exits: [exited(HOGFLOW_WORKER, 20)],
            },
            'failed',
            `${HOGFLOW_WORKER} exited (SIGKILL) without a valve causing it; role.kill on ${EMAIL_WORKER} was not observed: never applied`,
        ],
        [
            'the baseline load missed its target',
            {
                admissions: [REFUSED_LOAD, { name: 'host', passed: false, reason: 'host CPU 95% busy' }],
                invariants: [BROKEN],
            },
            'invalid',
            'the load admission failed: email claims 1/s, not within 10% of 4/s; the host admission failed: host CPU 95% busy',
        ],
        [
            'every admission passed',
            { admissions: [{ name: 'load', passed: true, reason: 'every baseline rate within 10% of its target' }] },
            'passed',
            'every invariant held',
        ],
        [
            'pg.failover could not fail back',
            {
                timeline: [{ ...failedOver, releaseError: 'the fail-back request was refused: InternalFailure' }],
                invariants: [BROKEN],
            },
            'invalid',
            'pg.failover on cyclotron did not fail back: the fail-back request was refused: InternalFailure',
        ],
        [
            'the writer probe failed five times in a row before the failover',
            {
                timeline: [failedOver],
                writer: probed((second) => (second >= 3 && second <= 7 ? 'timeout' : false)),
                invariants: [BROKEN],
            },
            'invalid',
            `Cyclotron interrupted without a valve: 5 writer probes failed in a row before any valve applied, at ${at(7)}`,
        ],
        [
            'the writer probe lost its connection once after the drive and the fail-back',
            { timeline: [failedOver], writer: probed((second) => (second === 52 ? '08006' : false)) },
            'invalid',
            `Cyclotron interrupted without a valve: a writer probe lost its connection (SQLSTATE 08006) after the drive and every valve ended, at ${at(52)}`,
        ],
        [
            'the writer probe lost its connection after the drive but before a late valve applied',
            {
                timeline: [
                    {
                        ...failedOver,
                        intentAt: at(54),
                        appliedAt: at(54),
                        observedAt: at(54),
                        releaseIntentAt: undefined,
                        releasedAt: at(55),
                    },
                ],
                writer: probed((second) => (second === 52 ? '08006' : false)),
            },
            'invalid',
            `Cyclotron interrupted without a valve: a writer probe lost its connection (SQLSTATE 08006) before any valve applied, at ${at(52)}`,
        ],
        [
            'a card without a valve whose writer probe lost its connection across the drive end',
            {
                writer: [{ at: Date.parse(at(49)), monoMs: 49_000, ok: false, latencyMs: 2000, sqlstate: '57P01' }],
            },
            'invalid',
            `Cyclotron interrupted without a valve: a writer probe lost its connection (SQLSTATE 57P01) with no valve applied, at ${at(49)}`,
        ],
        [
            'the writer probe timed out once before the failover and lost its connection during it',
            {
                timeline: [failedOver],
                writer: probed((second) => (second === 3 ? 'timeout' : second >= 10 && second <= 20 ? '57P01' : false)),
            },
            'passed',
            'every invariant held',
        ],
        [
            'a role exited during the failover',
            { timeline: [failedOver], exits: [exited(HOGFLOW_WORKER, 15)] },
            'failed',
            `${HOGFLOW_WORKER} exited (SIGKILL) without a valve causing it, while pg.failover on cyclotron was applied`,
        ],
        [
            "a role exited with an error while the roles' Postgres connections were dropped",
            { timeline: [dropped(10, 40)], exits: [exitedWithError(HOGFLOW_WORKER, 25)] },
            'passed',
            'every invariant held',
        ],
        [
            'a role exited with an error just after the connection drop released',
            { timeline: [dropped(10, 40)], exits: [exitedWithError(HOGFLOW_WORKER, 44)] },
            'passed',
            'every invariant held',
        ],
        [
            'a role exited with an error well after the connection drop released',
            { timeline: [dropped(10, 40)], exits: [exitedWithError(HOGFLOW_WORKER, 46)] },
            'failed',
            `${HOGFLOW_WORKER} exited (code 1) without a valve causing it`,
        ],
        [
            'a role exited with an error before the connection drop applied',
            { timeline: [dropped(10, 40)], exits: [exitedWithError(HOGFLOW_WORKER, 8)] },
            'failed',
            `${HOGFLOW_WORKER} exited (code 1) without a valve causing it`,
        ],
        [
            'a role exited with an error after the connection drop failed to apply',
            {
                timeline: [
                    {
                        valve: 'pg.drop_connections',
                        target: 'postgres',
                        requestedAt: at(0),
                        intentAt: at(10),
                        error: 'the first sweep failed',
                    },
                ],
                exits: [exitedWithError(HOGFLOW_WORKER, 25)],
            },
            'failed',
            `${HOGFLOW_WORKER} exited (code 1) without a valve causing it; pg.drop_connections on postgres was not observed: the first sweep failed`,
        ],
        [
            'a role that writes to Cyclotron exited with an error during the failover',
            { timeline: [failedOver], exits: [exitedWithError('cdp-processed-events', 15)] },
            'passed',
            'every invariant held',
        ],
        [
            'a role that writes to Cyclotron exited with an error before the failover was observed, and again after the fail-back began',
            {
                timeline: [{ ...failedOver, observedAt: at(24), releaseIntentAt: at(30), releasedAt: at(46) }],
                exits: [exitedWithError('cdp-processed-events', 20), exitedWithError('cdp-processed-events', 41)],
            },
            'passed',
            'every invariant held',
        ],
        [
            'a role that never opens Cyclotron exited with an error during the failover',
            { timeline: [failedOver], exits: [exitedWithError('cdp-ses-webhooks', 15)] },
            'failed',
            'cdp-ses-webhooks exited (code 1) without a valve causing it, while pg.failover on cyclotron was applied',
        ],
        [
            'a role that never opens Cyclotron exited with an error while the writer was down',
            {
                timeline: [{ ...failedOver, valve: 'pg.writer_down' }],
                exits: [exitedWithError('cdp-ses-webhooks', 15)],
            },
            'failed',
            'cdp-ses-webhooks exited (code 1) without a valve causing it, while pg.writer_down on cyclotron was applied',
        ],
        [
            'a role that writes to Cyclotron was killed during the failover, and tsx reported the kill as an exit code',
            {
                timeline: [failedOver],
                exits: [{ ...exitedWithError('cdp-processed-events', 15), code: 137 }],
            },
            'failed',
            'cdp-processed-events exited (code 137) without a valve causing it, while pg.failover on cyclotron was applied',
        ],
        [
            'a role that writes to Cyclotron exited with an error 3 seconds after the fail-back finished',
            { timeline: [failedOver], exits: [exitedWithError('cdp-processed-events', 35)] },
            'passed',
            'every invariant held',
        ],
        [
            'a role that writes to Cyclotron exited with an error well after the fail-back',
            { timeline: [failedOver], exits: [exitedWithError('cdp-processed-events', 40)] },
            'failed',
            'cdp-processed-events exited (code 1) without a valve causing it',
        ],
        [
            'a role failed to start while the connections were dropped',
            {
                timeline: [dropped(10, 40)],
                exits: [{ ...exited(HOGFLOW_WORKER, 25), signal: null, error: 'spawn ENOENT' }],
            },
            'failed',
            `${HOGFLOW_WORKER} exited (code null) without a valve causing it, while pg.drop_connections on postgres was applied`,
        ],
        [
            'a role was killed by a signal while the connections were dropped',
            { timeline: [dropped(10, 40)], exits: [exited(HOGFLOW_WORKER, 25)] },
            'failed',
            `${HOGFLOW_WORKER} exited (SIGKILL) without a valve causing it, while pg.drop_connections on postgres was applied`,
        ],
        [
            'a role was killed while the connections were dropped, and tsx reported the kill as an exit code',
            { timeline: [dropped(10, 40)], exits: [{ ...exitedWithError(HOGFLOW_WORKER, 25), code: 137 }] },
            'failed',
            `${HOGFLOW_WORKER} exited (code 137) without a valve causing it, while pg.drop_connections on postgres was applied`,
        ],
        [
            'a dependency went away',
            {
                down: [
                    { name: 'provider-edge', at: Date.parse(at(20)), reason: 'refused', runnerBusy: 0.1, kind: 'gone' },
                ],
                invariants: [BROKEN],
                admissions: [REFUSED_LOAD],
            },
            'invalid',
            `dependencies went away: provider-edge at ${at(20)} (refused)`,
        ],
    ])('%s', (_story, change, status, statusReason) => {
        expect(statusOf({ ...HELD, ...change })).toEqual({ status, statusReason, restarts: expect.any(Array) })
    })

    it('lists the exits a valve caused without killing them, and leaves out the rest', () => {
        const restart = exitedWithError('cdp-processed-events', 15)

        const { restarts } = statusOf({
            ...HELD,
            timeline: [failedOver, killed(EMAIL_WORKER, 20, 21)],
            exits: [restart, exitedWithError('cdp-ses-webhooks', 15), exited(EMAIL_WORKER, 20, true)],
        })

        expect(restarts).toEqual([restart])
    })

    it.each<[string, Convergence['unfinishedJobs'], string[]]>([
        [
            'drops the checks that read deliveries when the judge could not read the job count at the deadline',
            null,
            ['duplicate_sends'],
        ],
        [
            'keeps every check when the judge read the job count',
            0,
            ['at_least_once', 'bounced_suppressed', 'duplicate_sends', 'no_loss'],
        ],
    ])('%s', (_story, unfinishedJobs, judged) => {
        const checked = ['at_least_once', 'bounced_suppressed', 'duplicate_sends', 'no_loss'].map(
            (name): InvariantResult => ({ name, passed: false, observed: 1, unitIds: ['run-1'] })
        )

        expect(judgedInvariantsOf(checked, { unfinishedJobs }).map(({ name }) => name)).toEqual(judged)
    })

    const BASELINE: Baseline = {
        seconds: 600,
        scrapedSeconds: 600,
        claimsPerSecond: { email: 3.8, hogflow: 2 },
        newJobsPerSecond: 5.5,
        hostBusyShare: 0.62,
    }
    const LOAD: DerivedLoad = {
        targets: { claimsPerSecond: { email: 4 }, newJobsPerSecond: 5 },
        tolerance: 0.1,
        derived: [],
    }

    it.each<[string, AdmissionTargets, Partial<Baseline>, Admission[]]>([
        ['admits nothing for a profile that sets neither', {}, {}, []],
        [
            'admits a baseline within the tolerance of every target',
            { load: LOAD },
            {},
            [{ name: 'load', passed: true, reason: 'every baseline rate within 10% of its target' }],
        ],
        [
            'refuses a baseline that missed a queue and the new jobs',
            { load: { ...LOAD, targets: { claimsPerSecond: { email: 4, hogflow: 3 }, newJobsPerSecond: 5 } } },
            { newJobsPerSecond: 6 },
            [
                {
                    name: 'load',
                    passed: false,
                    reason: 'hogflow claims 2/s, not within 10% of 3/s, new jobs 6/s, not within 10% of 5/s',
                },
            ],
        ],
        [
            'refuses claim targets when the role metrics covered too little of the baseline',
            { load: LOAD },
            { scrapedSeconds: 10, claimsPerSecond: {} },
            [
                {
                    name: 'load',
                    passed: false,
                    reason: 'the role metrics covered 10s of the baseline, under the 30s minimum',
                },
            ],
        ],
        [
            'refuses a run whose valve came before any baseline',
            { load: LOAD },
            { seconds: 0 },
            [{ name: 'load', passed: false, reason: 'the drive had no baseline before its valve' }],
        ],
        [
            'refuses both admissions when the baseline was too short to measure',
            { load: LOAD, host: { cpuCeiling: 0.7 } },
            { seconds: 4.2 },
            [
                {
                    name: 'load',
                    passed: false,
                    reason: 'the baseline was too short to measure: 4.2s, under the 30s minimum',
                },
                {
                    name: 'host',
                    passed: false,
                    reason: 'the baseline was too short to measure: 4.2s, under the 30s minimum',
                },
            ],
        ],
        [
            'admits a host under its CPU ceiling',
            { host: { cpuCeiling: 0.7 } },
            {},
            [{ name: 'host', passed: true, reason: 'host CPU 62% busy in the baseline, under the 70% ceiling' }],
        ],
        [
            'refuses a host at its CPU ceiling',
            { host: { cpuCeiling: 0.62 } },
            {},
            [{ name: 'host', passed: false, reason: 'host CPU 62% busy in the baseline, over the 62% ceiling' }],
        ],
        [
            'refuses a host without CPU samples',
            { host: { cpuCeiling: 0.7 } },
            { hostBusyShare: undefined },
            [{ name: 'host', passed: false, reason: 'no host CPU sample covers the baseline' }],
        ],
    ])('%s', (_story, profile, baseline, admissions) => {
        expect(admissionsOf(profile, { ...BASELINE, ...baseline })).toEqual(admissions)
    })

    it('admits a ramp that opens at 10x against targets measured at 1x', () => {
        expect(
            admissionsOf({ load: LOAD }, { ...BASELINE, claimsPerSecond: { email: 38 }, newJobsPerSecond: 55 }, 10)
        ).toEqual([{ name: 'load', passed: true, reason: 'every baseline rate within 10% of its target' }])
    })
})
