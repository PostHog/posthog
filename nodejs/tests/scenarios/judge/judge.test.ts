import { SESv2Client, SendEmailCommand } from '@aws-sdk/client-sesv2'
import { mkdtempSync, rmSync } from 'fs'
import http from 'http'
import { AddressInfo } from 'net'
import os from 'os'
import path from 'path'

import { EmailTrackingCodeSigner } from '~/cdp/services/messaging/helpers/tracking-code'
import { internalFetch } from '~/common/utils/request'

import type { ResidentBacklog } from '../backlog/backlog'
import type { Backlog } from '../cards'
import { ProviderEdge, TruthRecord, UNIT_EMAIL_DOMAIN, startProviderEdge } from '../provider-edge'
import { TRUTH_PAGE_LIMIT, Truth } from '../provider-edge/truth'
import { atLeastOnce } from './invariants'
import { FollowUpAnswer, JournalEntry, Judge, RunEvidence, createJudge } from './judge'
import { TruthRead, TruthSource, edgeTruth } from './truth'

const TRACKING_KEYS = 'scenario-tracking-key'
const UNIT = 'run-a-1'
const NO_RESETS: RunEvidence = { janitorResets: 0, unobserved: [] }
const SEED = { teamIds: [7] }
const NEVER_ABORTED = new AbortController().signal
const NOBODY_LISTENING = 'http://127.0.0.1:1/public/m/ses_webhook'

describe('judge', () => {
    let edge: ProviderEdge
    let edgeRecords: Truth
    let ses: SESv2Client
    let unfinishedJobs: number
    let clockMs: number
    let probeTakesMs: number
    let resident: ResidentBacklog | undefined
    let truthFails: string | undefined
    let truthLoses: number | undefined
    let duringProbe: (() => Promise<unknown>) | undefined
    let duringFinalPage: (() => Promise<unknown>) | undefined
    let duringPage: (() => Promise<unknown>) | undefined
    let duringHead: ((read: TruthRead | undefined, feedbackInFlight: number) => Promise<unknown> | void) | undefined
    let drainsFeedback: boolean
    let polls: number
    let probeAnswers: number
    let finalMs: number | undefined
    let judge: Judge
    let caDir: string

    beforeAll(() => {
        caDir = mkdtempSync(path.join(os.tmpdir(), 'judge-edge-'))
    })

    afterAll(() => {
        rmSync(caDir, { recursive: true, force: true })
    })

    const judgeOf = (): Judge => {
        const source = edgeTruth(edge.url, { finalMs })
        return createJudge({
            truth: {
                head: async (read) => {
                    await duringHead?.(read, source.feedbackInFlight?.() ?? 0)
                    return source.head(read)
                },
                feedbackInFlight: () => source.feedbackInFlight?.() ?? 0,
                after: async (cursor, read) => {
                    if (read?.final) {
                        await duringFinalPage?.()
                    } else {
                        await duringPage?.()
                    }
                    if (truthFails === undefined) {
                        return edgeTruth(edge.url)
                            .after(cursor, read)
                            .then((page) => ({
                                ...page,
                                records: page.records.filter(({ seq }) => seq !== truthLoses),
                            }))
                    }
                    clockMs += probeTakesMs
                    return Promise.reject(new Error(truthFails))
                },
            },
            probe: {
                unfinishedJobs: async () => {
                    clockMs += probeTakesMs
                    polls += 1
                    await duringProbe?.()
                    return polls > probeAnswers
                        ? Promise.reject(new Error('The operation was aborted due to timeout'))
                        : Promise.resolve(unfinishedJobs)
                },
            },
            fetchRetries: 3,
            residentBacklog: () => Promise.resolve(resident!),
            finalRead: { attempts: 2, backoffMs: 0 },
            pollMs: 10,
            now: () => clockMs,
            drainsFeedback,
        })
    }

    beforeEach(async () => {
        edgeRecords = new Truth()
        edge = await startProviderEdge({
            port: 0,
            trackingKeys: TRACKING_KEYS,
            caDir,
            feedbackUrl: NOBODY_LISTENING,
            truth: edgeRecords,
        })
        ses = new SESv2Client({
            endpoint: edge.url,
            region: 'us-east-1',
            credentials: { accessKeyId: 'edge', secretAccessKey: 'edge' },
            maxAttempts: 1,
        })
        unfinishedJobs = 0
        clockMs = 0
        probeTakesMs = 10
        resident = undefined
        truthFails = undefined
        truthLoses = undefined
        duringProbe = undefined
        duringFinalPage = undefined
        duringPage = undefined
        duringHead = undefined
        drainsFeedback = false
        polls = 0
        probeAnswers = Infinity
        finalMs = undefined
        judge = judgeOf()
        await judge.open(SEED)
    })

    afterEach(async () => {
        ses.destroy()
        await edge.close()
    })

    const deliver = (
        unitId: string,
        actionId = 'email',
        flowId = 'flow-1',
        cc: string[] = [],
        invocationId = `invocation-${unitId}`,
        configurationSet?: string
    ): Promise<unknown> =>
        ses
            .send(
                new SendEmailCommand({
                    ConfigurationSetName: configurationSet,
                    FromEmailAddress: 'flows@www.example.com',
                    Destination: { ToAddresses: [`${unitId}@${UNIT_EMAIL_DOMAIN}`], CcAddresses: cc },
                    Content: {
                        Simple: {
                            Subject: { Data: 'Scenario delivery' },
                            Body: { Text: { Data: 'Scenario delivery' } },
                            Headers: [
                                {
                                    Name: 'X-PostHog-Tracking-Code',
                                    Value: new EmailTrackingCodeSigner(TRACKING_KEYS, '').generate({
                                        functionId: flowId,
                                        id: invocationId,
                                        teamId: 7,
                                        state: { actionId },
                                    }),
                                },
                            ],
                        },
                    },
                })
            )
            .catch((error: Error) => error)

    const rejectNextSend = (): Promise<unknown> =>
        internalFetch(`${edge.url}/_faults`, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } }),
        })

    const answerNextSendWith = (status: number, type: string): void => {
        edge.addFault({
            name: `ses.${type}`,
            answer: { kind: 'status', answer: { status, type, message: type } },
            dose: { count: 1 },
        })
    }

    const dropNextSend = (): void => {
        edge.addFault({ name: 'ses.drop', answer: { kind: 'drop-connection' }, dose: { count: 1 } })
    }

    const dropNextSendUnanswered = (): void => {
        edge.addFault({ name: 'ses.ambiguous', answer: { kind: 'ambiguous', accepted: false }, dose: { count: 1 } })
    }

    const offered = (answer: JournalEntry['answer'] = { accepted: true }): JournalEntry => ({
        unitId: UNIT,
        kind: 'event',
        teamId: 7,
        offeredAt: Date.now(),
        answer,
        expect: { deliveries: ['email'] },
    })

    it.each<[string, JournalEntry, () => Promise<unknown>, object]>([
        ['delivered once', offered(), () => deliver(UNIT), { passed: true, observed: 0, unitIds: [] }],
        [
            'delivered on a retry after a retried status',
            offered(),
            async () => {
                answerNextSendWith(503, 'ServiceUnavailable')
                await deliver(UNIT)
                await deliver(UNIT)
            },
            { passed: true, observed: 0 },
        ],
        [
            'ended on purpose by a terminal fault',
            offered(),
            async () => {
                await rejectNextSend()
                await deliver(UNIT)
            },
            { passed: true, observed: 0 },
        ],
        [
            'refused by the intake, so nothing is expected',
            offered({ accepted: false, transportError: 'broker down' }),
            () => Promise.resolve(),
            { passed: true, observed: 0 },
        ],
        [
            'never received by the edge',
            offered(),
            () => deliver('run-b-1'),
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: the edge never received it`,
                unitIds: [UNIT],
            },
        ],
        [
            'delivered for another action only',
            offered(),
            () => deliver(UNIT, 'webhook'),
            { passed: false, observed: 1, unitIds: [UNIT] },
        ],
        [
            'answered only with a retried status',
            offered(),
            async () => {
                answerNextSendWith(503, 'ServiceUnavailable')
                await deliver(UNIT)
            },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: the last of 1 attempts was answered 503`,
                unitIds: [UNIT],
            },
        ],
        [
            'answered only with a throttling status',
            offered(),
            async () => {
                answerNextSendWith(429, 'TooManyRequestsException')
                await deliver(UNIT)
            },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: the last of 1 attempts was answered 429`,
                unitIds: [UNIT],
            },
        ],
        [
            'answered only with a bare 429 that names no error type',
            offered(),
            async () => {
                answerNextSendWith(429, '')
                await deliver(UNIT)
            },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: the last of 1 attempts was answered 429`,
                unitIds: [UNIT],
            },
        ],
        [
            'answered only with a throttling error type on a 400',
            offered(),
            async () => {
                answerNextSendWith(400, 'ThrottlingException')
                await deliver(UNIT)
            },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: the last of 1 attempts was answered 400`,
                unitIds: [UNIT],
            },
        ],
        [
            'whose only attempt lost its connection after the edge read it, which the email service never resends',
            offered(),
            async () => {
                dropNextSend()
                await deliver(UNIT)
            },
            { passed: true, observed: 0, unitIds: [] },
        ],
    ])('at_least_once for a unit %s', async (_story, entry, act, expected) => {
        judge.record(entry)
        await act()

        const [result] = await judge.check([{ name: 'at_least_once', params: {} }], {}, NO_RESETS)

        expect(result).toMatchObject({ name: 'at_least_once', ...expected })
    })

    it.each<[string, number[], boolean]>([
        ['a redirect, which fetch does not follow or retry, on the only attempt', [302], true],
        ['a status fetch does not retry, on the only attempt', [400], true],
        ['a request timeout, which fetch retries, on the only attempt', [408], false],
        ['a server error on fewer attempts than fetch makes', [503, 503], false],
        ['a server error on every attempt fetch makes', [503, 503, 503], true],
    ])('at_least_once for a webhook a fault answered with %s', (_story, statuses, passed) => {
        const attempts = statuses.map(
            (status, i): TruthRecord => ({
                seq: i + 1,
                at: new Date().toISOString(),
                kind: 'webhook',
                status,
                fault: 'dest.status',
                unitId: UNIT,
                actionId: 'webhook',
                detail: {},
            })
        )

        const result = atLeastOnce.check(
            {
                journal: [{ ...offered(), expect: { deliveries: ['webhook'] } }],
                truth: attempts,
                fetchRetries: 3,
                janitorResets: 0,
                boundary: { truthFrom: 0, horizon: { seq: 0, at: 0 }, unobserved: [] },
            },
            undefined,
            {}
        )

        expect(result.passed).toBe(passed)
    })

    const deliverTwice = async (unitId: string): Promise<void> => {
        await deliver(unitId)
        await deliver(unitId)
    }

    it.each<[string, () => Promise<unknown>, number, number | undefined, object]>([
        ['delivered once', () => deliver(UNIT), 0, undefined, { passed: true, observed: 0, unitIds: [] }],
        [
            'accepted only on a retry',
            async () => {
                answerNextSendWith(503, 'ServiceUnavailable')
                await deliver(UNIT)
                await deliver(UNIT)
            },
            0,
            undefined,
            { passed: true, observed: 0 },
        ],
        [
            'accepted twice with no job reset',
            () => deliverTwice(UNIT),
            0,
            undefined,
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: accepted 2 times; 1 duplicate against 0 jobs the janitor reset`,
                unitIds: [UNIT],
            },
        ],
        ['accepted twice under a gate of one', () => deliverTwice(UNIT), 0, 1, { passed: true, observed: 1, gate: 1 }],
        [
            'accepted twice, as two others were, with three jobs reset',
            async () => {
                await deliverTwice(UNIT)
                await deliverTwice('run-a-2')
                await deliverTwice('run-a-3')
            },
            3,
            undefined,
            { passed: true, observed: 3 },
        ],
        [
            'accepted twice, as two others were, with one job reset under a gate of one',
            async () => {
                await deliverTwice(UNIT)
                await deliverTwice('run-a-2')
                await deliverTwice('run-a-3')
            },
            1,
            1,
            {
                passed: false,
                observed: 3,
                gate: 1,
                violation: `${UNIT} email: accepted 2 times; 3 duplicates against 1 job the janitor reset plus a gate of 1`,
            },
        ],
        [
            'accepted three times with two jobs reset',
            async () => {
                await deliverTwice(UNIT)
                await deliver(UNIT)
            },
            2,
            undefined,
            { passed: true, observed: 2, unitIds: [UNIT] },
        ],
        [
            'accepted three times with one job reset',
            async () => {
                await deliverTwice(UNIT)
                await deliver(UNIT)
            },
            1,
            undefined,
            {
                passed: false,
                observed: 2,
                violation: `${UNIT} email: accepted 3 times; 2 duplicates against 1 job the janitor reset`,
                unitIds: [UNIT],
                crossedBy: UNIT,
            },
        ],
    ])('duplicate_sends for a unit %s', async (_story, act, janitorResets, gate, expected) => {
        judge.record(offered())
        await act()

        const [result] = await judge.check(
            [{ name: 'duplicate_sends', params: {} }],
            gate === undefined ? {} : { duplicate_sends: gate },
            { ...NO_RESETS, janitorResets }
        )

        expect(result).toMatchObject({ name: 'duplicate_sends', ...expected })
    })

    it.each<[string, () => Promise<unknown>, number, object]>([
        ['sent once', () => deliver(UNIT), 0, { passed: true, observed: 0, unitIds: [] }],
        [
            'sent once from each of two flows',
            async () => {
                await deliver(UNIT)
                await deliver(UNIT, 'email', 'follow-up-flow')
            },
            0,
            { passed: true, observed: 0, unitIds: [] },
        ],
        [
            'throttled, then accepted',
            async () => {
                answerNextSendWith(429, 'TooManyRequestsException')
                await deliver(UNIT)
                await deliver(UNIT)
            },
            0,
            { passed: true, observed: 0 },
        ],
        [
            'dropped unanswered, then sent again',
            async () => {
                dropNextSendUnanswered()
                await deliver(UNIT)
                await deliver(UNIT)
            },
            0,
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: sent to SES 1 more time after a request that may have sent it; 1 resend against 0 jobs the janitor reset`,
                unitIds: [UNIT],
                crossedBy: UNIT,
            },
        ],
        [
            'answered 500, then sent twice more',
            async () => {
                answerNextSendWith(500, 'InternalFailure')
                await deliver(UNIT)
                await deliverTwice(UNIT)
            },
            0,
            { passed: false, observed: 2, unitIds: [UNIT] },
        ],
        ['accepted, then sent again after one job reset', () => deliverTwice(UNIT), 1, { passed: true, observed: 1 }],
    ])('resent_after_possible_send for a unit %s', async (_story, act, janitorResets, expected) => {
        judge.record(offered())
        await act()

        const [result] = await judge.check(
            [{ name: 'resent_after_possible_send', params: {} }],
            {},
            {
                ...NO_RESETS,
                janitorResets,
            }
        )

        expect(result).toMatchObject({ name: 'resent_after_possible_send', ...expected })
    })

    it('crosses the duplicate_sends gate at the step whose unit counted every extra acceptance', async () => {
        const units = [
            { ...offered(), unitId: UNIT, offeredAt: 1_000, step: 0 },
            { ...offered(), unitId: 'run-a-2', offeredAt: 2_000, step: 1 },
        ]
        units.forEach((unit) => judge.record(unit))
        await deliverTwice(UNIT)
        await deliver(UNIT)
        await deliverTwice('run-a-2')

        const [result] = await judge.check([{ name: 'duplicate_sends', params: {} }], { duplicate_sends: 1 }, NO_RESETS)

        expect({
            passed: result.passed,
            observed: result.observed,
            crossedAtStep: units.find(({ unitId }) => unitId === result.crossedBy)?.step,
        }).toEqual({ passed: false, observed: 3, crossedAtStep: 0 })
    })

    it.each<[string, JournalEntry['kind'], JournalEntry['answer'], number | undefined, object]>([
        ['accepted', 'transactional', { accepted: true }, undefined, { passed: true, observed: 0, unitIds: [] }],
        [
            'refused with a status',
            'transactional',
            { accepted: false, status: 422, outcome: 'recipient_suppressed' },
            undefined,
            {
                passed: false,
                observed: 1,
                violation: `${UNIT}: the intake answered 422 recipient_suppressed`,
                unitIds: [UNIT],
                crossedBy: UNIT,
            },
        ],
        [
            'never reached',
            'transactional',
            { accepted: false, transportError: 'connect ECONNREFUSED' },
            undefined,
            {
                passed: false,
                observed: 1,
                violation: `${UNIT}: the intake could not be reached: connect ECONNREFUSED`,
            },
        ],
        [
            'refused under a gate of one',
            'transactional',
            { accepted: false, status: 503 },
            1,
            { passed: true, observed: 1 },
        ],
        [
            'of events the runner could not produce, which no intake answered',
            'event',
            { accepted: false, transportError: 'Local: Message timed out' },
            undefined,
            { passed: true, observed: 0, unitIds: [] },
        ],
    ])('refused_at_intake for a unit %s', async (_story, kind, answer, gate, expected) => {
        judge.record({ ...offered(answer), kind })

        const [result] = await judge.check(
            [{ name: 'refused_at_intake', params: {} }],
            gate === undefined ? {} : { refused_at_intake: gate },
            NO_RESETS
        )

        expect(result).toMatchObject({ name: 'refused_at_intake', ...expected })
    })

    const ADDRESS = `${UNIT}@${UNIT_EMAIL_DOMAIN}`
    const CC = 'manager@example.com'
    const SCHEDULED_PAST_THE_HORIZON = 1_000_000

    it.each<[string, JournalEntry, () => Promise<unknown>, Record<string, unknown>, object]>([
        ['delivered once', offered(), () => deliver(UNIT), {}, { passed: true, observed: 0, missing: [], extra: [] }],
        [
            'resent: accepted twice with no valve applied',
            offered(),
            () => deliverTwice(UNIT),
            {},
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1 (one invocation id sent it each time: a lease reclaim, a retry inside the job, or a new job under the same id)`,
                missing: [],
                extra: [UNIT],
            },
        ],
        [
            'dropped, while a unit of another run was accepted',
            offered(),
            () => deliver('run-b-1'),
            {},
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email: accepted 0 times by the recovery horizon, expected 1`,
                missing: [UNIT],
                extra: [],
            },
        ],
        [
            'accepted once after a retried status',
            offered(),
            async () => {
                answerNextSendWith(503, 'ServiceUnavailable')
                await deliverTwice(UNIT)
            },
            {},
            { passed: true, observed: 0 },
        ],
        [
            'with a follow-up the intake accepted, accepted once from each flow',
            { ...offered(), followUp: { accepted: true } },
            async () => {
                await deliver(UNIT)
                await deliver(UNIT, 'email', 'follow-up-flow')
            },
            {},
            { passed: true, observed: 0 },
        ],
        [
            'with a follow-up the intake accepted, whose first flow never sent and follow-up SES dropped unanswered',
            { ...offered(), followUp: { accepted: true } },
            async () => {
                dropNextSendUnanswered()
                await deliver(UNIT, 'email', 'follow-up-flow')
            },
            {},
            { passed: false, observed: 1, missing: [UNIT], extra: [] },
        ],
        [
            'with a follow-up the intake accepted, whose first flow was accepted and then dropped unanswered on a replay, and follow-up never',
            { ...offered(), followUp: { accepted: true } },
            async () => {
                await deliver(UNIT)
                dropNextSendUnanswered()
                await deliver(UNIT)
            },
            {},
            { passed: false, missing: [UNIT], extra: [] },
        ],
        [
            'with a follow-up the intake accepted, whose first flow sent twice and follow-up never',
            { ...offered(), followUp: { accepted: true } },
            () => deliverTwice(UNIT),
            {},
            {
                passed: false,
                observed: 2,
                violation: `${UNIT} email to ${ADDRESS}: accepted from 1 flow by the recovery horizon, expected 2; ${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1 (one invocation id sent it each time: a lease reclaim, a retry inside the job, or a new job under the same id)`,
                missing: [UNIT],
                extra: [UNIT],
            },
        ],
        [
            'with a follow-up the intake accepted, whose first flow sent three times and follow-up never',
            { ...offered(), followUp: { accepted: true } },
            async () => {
                await deliverTwice(UNIT)
                await deliver(UNIT)
            },
            {},
            { passed: false, observed: 3, missing: [UNIT], extra: [UNIT] },
        ],
        [
            "with a follow-up the intake accepted, which reached only one of the first send's recipients",
            { ...offered(), followUp: { accepted: true } },
            async () => {
                await deliver(UNIT, 'email', 'flow-1', [CC])
                await deliver(UNIT, 'email', 'follow-up-flow')
            },
            {},
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email to ${CC}: accepted from 1 flow by the recovery horizon, expected 2`,
                missing: [UNIT],
                extra: [],
            },
        ],
        [
            'sent under an action the journal never listed',
            offered(),
            async () => {
                await deliver(UNIT)
                await deliver(UNIT, 'sms')
            },
            {},
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} sms to ${ADDRESS}: accepted 1 time, expected 0`,
                missing: [],
                extra: [UNIT],
            },
        ],
        [
            'whose intake reply was lost, accepted once',
            offered({ accepted: false, transportError: 'socket hang up' }),
            () => deliver(UNIT),
            {},
            { passed: true, observed: 0 },
        ],
        [
            'whose intake reply was lost, accepted twice',
            offered({ accepted: false, transportError: 'socket hang up' }),
            () => deliverTwice(UNIT),
            {},
            { passed: false, observed: 1, extra: [UNIT] },
        ],
        [
            'refused with a status, yet accepted',
            { ...offered({ accepted: false, status: 503 }), kind: 'transactional' },
            () => deliver(UNIT),
            {},
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email to ${ADDRESS}: accepted 1 time, expected 0`,
                extra: [UNIT],
            },
        ],
        [
            'that expects no email and was sent none',
            { ...offered(), expect: { deliveries: [] } },
            () => Promise.resolve(),
            {},
            { passed: true, observed: 0 },
        ],
        [
            'that expects no email, yet was sent one',
            { ...offered(), expect: { deliveries: [] } },
            () => deliver(UNIT),
            {},
            { passed: false, observed: 1, extra: [UNIT] },
        ],
        [
            'scheduled past the horizon and not sent yet',
            { ...offered(), expect: { deliveries: ['email'], dueAt: SCHEDULED_PAST_THE_HORIZON } },
            () => Promise.resolve(),
            {},
            { passed: true, observed: 0 },
        ],
        [
            'scheduled past the horizon, yet accepted early',
            { ...offered(), expect: { deliveries: ['email'], dueAt: SCHEDULED_PAST_THE_HORIZON } },
            () => deliver(UNIT),
            {},
            { passed: false, observed: 1, extra: [UNIT] },
        ],
        [
            'whose SES request was read and dropped unanswered, so it may have been sent',
            offered(),
            async () => {
                dropNextSendUnanswered()
                await deliver(UNIT)
            },
            {},
            { passed: true, observed: 0 },
        ],
        [
            'ended by a fault the caller never retries',
            offered(),
            async () => {
                await rejectNextSend()
                await deliver(UNIT)
            },
            {},
            { passed: false, observed: 1, missing: [UNIT] },
        ],
    ])('no_loss for a unit %s', async (_story, entry, act, params, expected) => {
        judge.record(entry)
        await act()
        await judge.converge(20, NEVER_ABORTED)

        const [result] = await judge.check([{ name: 'no_loss', params }], {}, NO_RESETS)

        expect(result).toMatchObject({ name: 'no_loss', ...expected })
    })

    it('no_loss misses an email throttled before the horizon whose retry SES drops unanswered after it', async () => {
        judge.record(offered())
        answerNextSendWith(429, 'TooManyRequestsException')
        await deliver(UNIT)
        await judge.converge(20, NEVER_ABORTED)
        dropNextSendUnanswered()
        await deliver(UNIT)

        const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

        expect(result).toMatchObject({ name: 'no_loss', passed: false, observed: 1, missing: [UNIT] })
    })

    const sendsFrom =
        (...sends: Array<[flowId: string, invocationId: string]>) =>
        async (): Promise<void> => {
            for (const [flowId, invocationId] of sends) {
                await deliver(UNIT, 'email', flowId, [], invocationId)
            }
        }

    it.each<[string, JournalEntry, () => Promise<unknown>, string]>([
        [
            'by one job',
            offered(),
            sendsFrom(['flow-1', 'invocation-a'], ['flow-1', 'invocation-a']),
            `${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1 (one invocation id sent it each time: a lease reclaim, a retry inside the job, or a new job under the same id)`,
        ],
        [
            'by two jobs',
            offered(),
            sendsFrom(['flow-1', 'invocation-a'], ['flow-1', 'invocation-b']),
            `${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1 (2 invocation ids sent it: a replay before the queue)`,
        ],
        [
            'by two jobs, one of them twice',
            offered(),
            sendsFrom(['flow-1', 'invocation-a'], ['flow-1', 'invocation-a'], ['flow-1', 'invocation-b']),
            `${UNIT} email to ${ADDRESS} from flow-1: accepted 3 times, expected 1 (2 invocation ids sent it, one of them more than once: a replay before the queue, and a lease reclaim, a retry inside the job, or a new job under the same id)`,
        ],
        [
            'by two jobs, both twice',
            offered(),
            sendsFrom(
                ['flow-1', 'invocation-a'],
                ['flow-1', 'invocation-a'],
                ['flow-1', 'invocation-b'],
                ['flow-1', 'invocation-b']
            ),
            `${UNIT} email to ${ADDRESS} from flow-1: accepted 4 times, expected 1 (2 invocation ids sent it, 2 of them more than once: a replay before the queue, and a lease reclaim, a retry inside the job, or a new job under the same id)`,
        ],
        [
            'from the flow that resent, not the flow whose one request copies the recipient',
            offered({ accepted: false, transportError: 'socket hang up' }),
            async () => {
                await deliver(UNIT, 'email', 'flow-1', [ADDRESS], 'invocation-a')
                await sendsFrom(['flow-2', 'invocation-b'], ['flow-2', 'invocation-c'])()
            },
            `${UNIT} email to ${ADDRESS} from flow-2: accepted 2 times, expected 1 (2 invocation ids sent it: a replay before the queue)`,
        ],
        [
            'never, when one request copies the recipient',
            offered(),
            () => deliver(UNIT, 'email', 'flow-1', [ADDRESS]),
            `${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1`,
        ],
        [
            'never, when two flows send once each',
            offered({ accepted: false, transportError: 'socket hang up' }),
            sendsFrom(['flow-1', 'invocation-a'], ['flow-2', 'invocation-b']),
            `${UNIT} email to ${ADDRESS}: accepted 2 times, expected 1`,
        ],
    ])('no_loss names the path that resent a unit %s', async (_story, entry, act, violation) => {
        judge.record(entry)
        await act()
        await judge.converge(20, NEVER_ABORTED)

        const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, { ...NO_RESETS, janitorResets: 1 })

        expect(result.violation).toBe(violation)
    })

    it('no_loss shows an extra effect whose path it names before one it cannot', async () => {
        const resentUnit = 'run-a-2'
        judge.record(offered())
        judge.record({ ...offered(), unitId: resentUnit })
        await deliver(UNIT, 'email', 'flow-1', [ADDRESS])
        await deliver(resentUnit, 'email', 'flow-1', [], 'invocation-a')
        await deliver(resentUnit, 'email', 'flow-1', [], 'invocation-b')
        await judge.converge(20, NEVER_ABORTED)

        const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

        expect(result.violation).toBe(
            `${resentUnit} email to ${resentUnit}@${UNIT_EMAIL_DOMAIN} from flow-1: accepted 2 times, expected 1 (2 invocation ids sent it: a replay before the queue)`
        )
    })

    const onFinalPages =
        (...sends: Array<() => Promise<unknown>>) =>
        async (): Promise<void> => {
            await deliver('run-b-1')
            duringFinalPage = () => sends.shift()?.() ?? Promise.resolve()
        }

    const recordOtherRuns = (records: number): void => {
        for (let i = 1; i <= records; i++) {
            edgeRecords.append({ kind: 'ses.send', status: 200, unitId: `run-c-${i}`, actionId: 'email', detail: {} })
        }
    }

    it.each<[string, () => Promise<unknown>, () => Promise<unknown>, object]>([
        [
            'its only send',
            () => Promise.resolve(),
            () => deliver(UNIT),
            {
                passed: false,
                violation: `${UNIT} email: accepted 0 times by the recovery horizon, expected 1`,
                missing: [UNIT],
            },
        ],
        ...(
            [
                ['a resend', () => deliver(UNIT)],
                ['a resend the edge accepts while the final read runs', onFinalPages(() => deliver(UNIT))],
            ] as const
        ).map(([story, after]): [string, () => Promise<unknown>, () => Promise<unknown>, object] => [
            story,
            () => deliver(UNIT),
            after,
            {
                passed: false,
                observed: 1,
                violation: `${UNIT} email to ${ADDRESS} from flow-1: accepted 2 times, expected 1 (one invocation id sent it each time: a lease reclaim, a retry inside the job, or a new job under the same id)`,
                missing: [],
                extra: [UNIT],
            },
        ]),
    ])(
        'counts a send after the recovery horizon as extra, never as delivered: %s',
        async (_story, before, after, expected) => {
            judge.record(offered())
            await before()
            await judge.converge(20, NEVER_ABORTED)
            await after()

            const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

            expect(result).toMatchObject(expected)
        }
    )

    it.each<[string, () => Promise<unknown>, Array<() => Promise<unknown>>, object]>([
        ['a resend', () => deliver(UNIT), [() => deliver(UNIT)], { passed: false, observed: 1, extra: [UNIT] }],
        [
            'a retried status, then the retry',
            () => Promise.resolve(),
            [
                () => {
                    answerNextSendWith(503, 'ServiceUnavailable')
                    return deliver(UNIT)
                },
                () => deliver(UNIT),
            ],
            { passed: true, observed: 0 },
        ],
        [
            'nothing of this run, while another run keeps sending',
            () => deliver(UNIT),
            Array.from({ length: 20 }, (_, i) => () => deliver(`run-b-${i + 1}`)),
            { passed: true, observed: 0 },
        ],
    ])(
        'counts what the edge accepted while convergence read a zero job count: %s',
        async (_story, before, duringCounts, expected) => {
            judge.record(offered())
            await before()
            duringProbe = () => duringCounts.shift()?.() ?? Promise.resolve()
            const convergence = await judge.converge(100, NEVER_ABORTED)

            const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

            expect({ convergence, result }).toMatchObject({ convergence: { converged: true }, result: expected })
        }
    )

    it.each<[string, () => Promise<unknown>, RunEvidence, string]>([
        [
            'convergence was interrupted',
            () => judge.converge(20, AbortSignal.abort()),
            NO_RESETS,
            'the run reached no recovery horizon: convergence was interrupted',
        ],
        [
            'the last truth read failed',
            async () => {
                await judge.converge(20, NEVER_ABORTED)
                await deliver('run-b-1')
                truthFails = 'The operation was aborted due to timeout'
            },
            NO_RESETS,
            'the truth could not be read: the truth read hit a harness limit at record 1 of 2: 2 of 2 attempts failed, the last with The operation was aborted due to timeout',
        ],
        [
            'the last truth read of convergence failed',
            async () => {
                duringProbe = () => {
                    truthFails = 'The operation was aborted due to timeout'
                    return Promise.resolve()
                }
                await judge.converge(20, NEVER_ABORTED)
                truthFails = undefined
            },
            NO_RESETS,
            'the run reached no recovery horizon: the last convergence read failed: The operation was aborted due to timeout',
        ],
        [
            'the edge accepted a resend of this run while a later final read ran, past the head that read took',
            async () => {
                await judge.converge(20, NEVER_ABORTED)
                await onFinalPages(
                    () => deliver('run-b-2'),
                    () => deliver(UNIT)
                )()
            },
            NO_RESETS,
            "the edge kept accepting this run's sends through 3 final reads of the truth",
        ],
        [
            "the edge accepted a resend of this run while a later final read's last page came back full and ended at its head",
            async () => {
                await judge.converge(20, NEVER_ABORTED)
                await onFinalPages(
                    () => Promise.resolve(recordOtherRuns(TRUTH_PAGE_LIMIT)),
                    () => deliver(UNIT)
                )()
            },
            NO_RESETS,
            "the edge kept accepting this run's sends through 3 final reads of the truth",
        ],
        [
            "the edge kept accepting this run's sends through every final read",
            async () => {
                await judge.converge(20, NEVER_ABORTED)
                await deliver('run-b-1')
                duringFinalPage = () => deliver(UNIT)
            },
            NO_RESETS,
            "the edge kept accepting this run's sends through 3 final reads of the truth",
        ],
        [
            'a valve was never observed',
            () => judge.converge(20, NEVER_ABORTED),
            { ...NO_RESETS, unobserved: ['role.kill on cdp-cyclotron-worker-email was not observed: never applied'] },
            'role.kill on cdp-cyclotron-worker-email was not observed: never applied',
        ],
        [
            'the edge accepted a unit of this run that the journal never recorded',
            async () => {
                await deliver('run-a-2')
                await judge.converge(20, NEVER_ABORTED)
            },
            NO_RESETS,
            'the journal is incomplete: the edge accepted run-a-2 email, which the journal never recorded',
        ],
        [
            'the truth it read skips a seq',
            async () => {
                truthLoses = 1
                await deliver('run-b-1')
                await judge.converge(20, NEVER_ABORTED)
            },
            NO_RESETS,
            'the truth skips from seq 0 to 2',
        ],
    ])('leaves no_loss unjudged when %s', async (_story, act, run, unjudged) => {
        judge.record(offered())
        await deliver(UNIT)
        await act()

        const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, run)

        expect(result).toMatchObject({ name: 'no_loss', passed: false, unjudged })
    })

    it("judges no_loss when only this run's SES feedback kept landing through every final read", async () => {
        judge.record(offered())
        await deliver(UNIT)
        await judge.converge(20, NEVER_ABORTED)
        await deliver('run-b-1')
        duringFinalPage = () =>
            Promise.resolve(
                edgeRecords.append({
                    kind: 'ses.feedback',
                    status: 200,
                    unitId: UNIT,
                    detail: {
                        feedback: {
                            eventType: 'Delivery',
                            snsMessageId: 'sns-1',
                            sesMessageId: 'ses-1',
                            postedAt: new Date(0).toISOString(),
                            durationMs: 1,
                        },
                    },
                })
            )

        const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

        expect({ result, unsettled: judge.evidence().unsettled }).toEqual({
            result: { name: 'no_loss', passed: true, observed: 0, missing: [], extra: [], unitIds: [] },
            unsettled: undefined,
        })
    })

    const TEAM = 2_100_000_000
    const BACKLOG: Backlog = {
        teams: 1,
        jobs: { hogflow: 4 },
        stateBytes: { p50: 100, p90: 200, p99: 300 },
        compressibility: 0.5,
        parkFor: '10080m',
        tolerance: 0,
    }
    const RESIDENT = { name: 'resident', backlog: BACKLOG }
    const seededFor = (profile: string, rows: ResidentBacklog['found']): ResidentBacklog['seeded'] => ({
        profile,
        backlog: BACKLOG,
        rows,
    })
    const group = (
        rows: number,
        changed: Partial<ResidentBacklog['found'][number]> = {}
    ): ResidentBacklog['found'][number] => ({
        teamId: TEAM,
        queue: 'hogflow',
        status: 'available',
        rows,
        transitions: 0,
        stateBytes: rows * 100,
        ...changed,
    })

    it.each<[string, ResidentBacklog | undefined, object]>([
        [
            'every seeded row is still there',
            { profile: RESIDENT, seeded: seededFor('resident', [group(4)]), found: [group(4)] },
            { passed: true, observed: 0 },
        ],
        [
            'a row was lost',
            {
                profile: RESIDENT,
                seeded: seededFor('resident', [group(4), group(4, { teamId: TEAM + 1 })]),
                found: [group(4), group(3, { teamId: TEAM + 1 })],
            },
            { passed: false, observed: 1, violation: 'team 2100000001 hogflow available: expected 4 rows, found 3' },
        ],
        [
            'a parked row woke and completed',
            {
                profile: RESIDENT,
                seeded: seededFor('resident', [group(4)]),
                found: [group(3), group(1, { status: 'completed', transitions: 2 })],
            },
            { passed: false, observed: 3, violation: 'team 2100000000 hogflow available: expected 4 rows, found 3' },
        ],
        [
            'a worker took a parked row and parked it again',
            {
                profile: RESIDENT,
                seeded: seededFor('resident', [group(4)]),
                found: [group(4, { transitions: 2 })],
            },
            {
                passed: false,
                observed: 2,
                violation:
                    'team 2100000000 hogflow available: the rows changed in place, expected 0 transitions and 400 state bytes, found 2 and 400',
            },
        ],
        [
            "a row's state was cut short",
            {
                profile: RESIDENT,
                seeded: seededFor('resident', [group(4)]),
                found: [group(4, { stateBytes: 310 })],
            },
            {
                passed: false,
                observed: 1,
                violation:
                    'team 2100000000 hogflow available: the rows changed in place, expected 0 transitions and 400 state bytes, found 0 and 310',
            },
        ],
        [
            'a row moved to another queue',
            {
                profile: RESIDENT,
                seeded: seededFor('resident', [group(4)]),
                found: [group(3), group(1, { queue: 'email' })],
            },
            { passed: false, observed: 2, violation: 'team 2100000000 email available: expected 0 rows, found 1' },
        ],
        [
            'the backlog was seeded for another profile',
            { profile: RESIDENT, seeded: seededFor('synthetic', [group(4)]), found: [group(4)] },
            {
                passed: false,
                violation:
                    'the resident backlog was seeded for profile synthetic; run seed-backlog with profile resident first',
            },
        ],
        [
            'the profile changed its backlog since the seed',
            {
                profile: { name: 'resident', backlog: { ...BACKLOG, jobs: { hogflow: 8 } } },
                seeded: seededFor('resident', [group(4)]),
                found: [group(4)],
            },
            {
                passed: false,
                violation:
                    'the resident backlog was seeded from another backlog than profile resident holds; run seed-backlog with it again',
            },
        ],
        [
            'no backlog was seeded',
            { profile: RESIDENT, found: [] },
            {
                passed: false,
                violation: 'no resident backlog was seeded; run seed-backlog with this profile first',
            },
        ],
    ])('resident_backlog_intact when %s', async (_story, backlog, expected) => {
        resident = backlog

        const [result] = await judge.check([{ name: 'resident_backlog_intact', params: {} }], {}, NO_RESETS)

        expect(result).toMatchObject({ name: 'resident_backlog_intact', ...expected })
    })

    it.each<[string, 'bounce' | 'rejected' | undefined, FollowUpAnswer | undefined, object]>([
        [
            'bounced, then refused as suppressed',
            'bounce',
            { accepted: false, status: 422, outcome: 'recipient_suppressed' },
            { passed: true, observed: 0, unitIds: [] },
        ],
        [
            'bounced, then not followed up',
            'bounce',
            { notSent: 'the edge recorded no SES feedback within 60s' },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT}: the follow-up was not sent: the edge recorded no SES feedback within 60s`,
                unitIds: [UNIT],
            },
        ],
        [
            'bounced, with no follow-up',
            'bounce',
            undefined,
            { passed: false, observed: 1, violation: `${UNIT}: no follow-up was offered`, unitIds: [UNIT] },
        ],
        [
            'bounced, then accepted again',
            'bounce',
            { accepted: true },
            { passed: false, observed: 1, violation: `${UNIT}: cdp-api accepted the follow-up` },
        ],
        [
            'bounced, then refused for another reason',
            'bounce',
            { accepted: false, status: 503 },
            { passed: false, observed: 1, violation: `${UNIT}: cdp-api answered the follow-up 503` },
        ],
        ['never bounced, then accepted again', undefined, { accepted: true }, { passed: true, observed: 0 }],
        [
            'never bounced, then not followed up',
            undefined,
            { notSent: 'the edge recorded no SES feedback within 60s' },
            {
                passed: false,
                observed: 1,
                violation: `${UNIT}: the follow-up was not sent: the edge recorded no SES feedback within 60s`,
            },
        ],
        [
            'rejected rather than bounced, then not followed up',
            'rejected',
            { notSent: 'the edge recorded no SES feedback within 60s' },
            { passed: true, observed: 0 },
        ],
    ])('bounced_suppressed for a unit %s', async (_story, rejectType, followUp, expected) => {
        if (rejectType) {
            await internalFetch(`${edge.url}/_faults`, {
                method: 'POST',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ name: 'ses.reject', params: { type: rejectType }, dose: { count: 1 } }),
            })
        }
        await deliver(UNIT)
        judge.record({ ...offered(), followUp })

        const [result] = await judge.check([{ name: 'bounced_suppressed', params: {} }], {}, NO_RESETS)

        expect(result).toMatchObject({ name: 'bounced_suppressed', ...expected })
    })

    it.each<[string, string[], object]>([
        ['after the last bounce', ['run-a-2', UNIT], { passed: true, observed: 0 }],
        ['before a later bounce', [UNIT, 'run-a-2'], { passed: false, observed: 1, unitIds: [UNIT] }],
    ])(
        'bounced_suppressed for a unit the edge took without a bounce %s, then not followed up',
        async (_story, deliveryOrder, expected) => {
            for (const unitId of deliveryOrder) {
                if (unitId === 'run-a-2') {
                    await internalFetch(`${edge.url}/_faults`, {
                        method: 'POST',
                        headers: { 'content-type': 'application/json' },
                        body: JSON.stringify({ name: 'ses.reject', params: { type: 'bounce' }, dose: { count: 1 } }),
                    })
                }
                await deliver(unitId)
            }
            judge.record({ ...offered(), followUp: { notSent: 'the edge took the first send without a bounce' } })

            const [result] = await judge.check([{ name: 'bounced_suppressed', params: {} }], {}, NO_RESETS)

            expect(result).toMatchObject(expected)
        }
    )

    it.each<[string, () => Judge]>([
        ['reopened', () => judge],
        ['opened fresh', judgeOf],
    ])('ignores what the edge recorded before a run %s', async (_story, nextJudge) => {
        await deliver(UNIT)
        judge = nextJudge()
        await judge.open(SEED)
        judge.record(offered())

        const [result] = await judge.check([{ name: 'at_least_once', params: {} }], {}, NO_RESETS)

        expect(result).toMatchObject({ passed: false, unitIds: [UNIT] })
    })

    it.each<[string, number, boolean, number, object]>([
        ['jobs are still unfinished', 3, true, 10, { converged: false, unfinishedJobs: 3, unrecorded: [] }],
        ['a delivery has no record', 0, false, 10, { converged: false, unfinishedJobs: 0, unrecorded: [UNIT] }],
        ['the queues are empty and every delivery is recorded', 0, true, 10, { converged: true, unfinishedJobs: 0 }],
        [
            'the last poll answers only after the deadline',
            0,
            true,
            200,
            { converged: false, unfinishedJobs: 0, unrecorded: [] },
        ],
    ])(
        'converges only when no job is unfinished and every delivery is recorded within the deadline: %s',
        async (_story, jobs, delivered, pollTakesMs, expected) => {
            unfinishedJobs = jobs
            probeTakesMs = pollTakesMs
            judge.record(offered())
            if (delivered) {
                await deliver(UNIT)
            }

            expect(await judge.converge(50, NEVER_ABORTED)).toMatchObject(expected)
        }
    )

    const withHeldWebhook = async (drains: boolean, test: (release: () => void) => Promise<void>): Promise<void> => {
        let release = (): void => undefined
        const answered = new Promise<void>((resolve) => {
            release = resolve
        })
        const webhook = http.createServer((_req, res) => void answered.then(() => res.end('queued')))
        await new Promise<void>((resolve) => webhook.listen(0, '127.0.0.1', resolve))
        try {
            ses.destroy()
            await edge.close()
            edgeRecords = new Truth()
            edge = await startProviderEdge({
                port: 0,
                trackingKeys: TRACKING_KEYS,
                caDir,
                feedbackUrl: `http://127.0.0.1:${(webhook.address() as AddressInfo).port}/public/m/ses_webhook`,
                truth: edgeRecords,
            })
            ses = new SESv2Client({
                endpoint: edge.url,
                region: 'us-east-1',
                credentials: { accessKeyId: 'edge', secretAccessKey: 'edge' },
                maxAttempts: 1,
            })
            drainsFeedback = drains
            judge = judgeOf()
            await judge.open(SEED)
            await internalFetch(`${edge.url}/_feedback`, {
                method: 'PUT',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ delivery: 1 }),
            })
            await test(release)
        } finally {
            release()
            await new Promise((resolve) => webhook.close(resolve))
        }
    }

    const DRAIN_HEADS_PER_CONVERGENCE_PASS = 2

    const convergesOnlyOnceTheWebhookAnswers = async (release: () => void): Promise<void> => {
        let drainsSeeingThePostPending = 0
        duringHead = (read, feedbackInFlight) => {
            if (read?.waitMs !== undefined && feedbackInFlight > 0) {
                drainsSeeingThePostPending += 1
            }
            if (drainsSeeingThePostPending === DRAIN_HEADS_PER_CONVERGENCE_PASS) {
                release()
            }
        }

        expect(await judge.converge(100, NEVER_ABORTED)).toMatchObject({ converged: true })
        expect(judge.evidence().truth.map(({ kind, status }) => [kind, status])).toEqual([
            ['ses.send', 200],
            ['ses.feedback', 200],
        ])
    }

    it('a profile with feedback shares converges only once the webhook answers the feedback post it holds', () =>
        withHeldWebhook(true, async (release) => {
            judge.record(offered())
            await deliver(UNIT, 'email', 'flow-1', [], `invocation-${UNIT}`, 'scenario-tracked')

            await convergesOnlyOnceTheWebhookAnswers(release)
        }))

    it('a profile without feedback shares converges while the webhook still holds its feedback post', () =>
        withHeldWebhook(false, async () => {
            judge.record(offered())
            await deliver(UNIT, 'email', 'flow-1', [], `invocation-${UNIT}`, 'scenario-tracked')

            expect(await judge.converge(10_000, NEVER_ABORTED)).toMatchObject({ converged: true })
            const { truth, horizonSeq } = judge.evidence()
            expect(truth.map(({ kind, status }) => [kind, status])).toEqual([['ses.send', 200]])
            expect(horizonSeq).toBe(truth.at(-1)?.seq)
        }))

    it('waits out the SES feedback of a send that landed while the judge read its truth', () =>
        withHeldWebhook(true, async (release) => {
            judge.record(offered())
            let pages = 0
            duringPage = async () => {
                pages += 1
                if (pages === 1) {
                    await deliver(UNIT, 'email', 'flow-1', [], `invocation-${UNIT}`, 'scenario-tracked')
                }
            }

            await convergesOnlyOnceTheWebhookAnswers(release)
        }))

    it('ends at its deadline with the truth it read and the read that failed, rather than throwing', async () => {
        judge.record(offered())
        await deliver(UNIT)
        truthFails = 'The operation was aborted due to timeout'

        const convergence = await judge.converge(50, NEVER_ABORTED)

        expect(convergence).toEqual({
            converged: false,
            unfinishedJobs: null,
            unrecorded: [UNIT],
            tookMs: expect.any(Number),
            unread: 'The operation was aborted due to timeout',
        })
    })

    const failTheTruthReadAfterTheCount = (): void => {
        duringProbe = () => {
            truthFails = 'The operation was aborted due to timeout'
            return Promise.resolve()
        }
    }

    it.each<[string, number, () => void, number, number | null]>([
        [
            'as unknown when its last job count fails after an earlier poll counted some',
            5,
            () => {
                probeAnswers = 1
            },
            50,
            null,
        ],
        ['it counted when the truth read after that count fails', 5, failTheTruthReadAfterTheCount, 20, 5],
        [
            'as unknown when it counted none and the truth read after that count fails',
            0,
            failTheTruthReadAfterTheCount,
            20,
            null,
        ],
    ])('reports the unfinished jobs %s', async (_story, jobs, failing, withinMs, reported) => {
        unfinishedJobs = jobs
        failing()
        judge.record(offered())
        await deliver(UNIT)

        const convergence = await judge.converge(withinMs, NEVER_ABORTED)

        expect(convergence).toEqual({
            converged: false,
            unfinishedJobs: reported,
            unrecorded: [],
            tookMs: expect.any(Number),
            unread: 'The operation was aborted due to timeout',
        })
    })

    it('judges on the truth it already read when its last read fails, and names the failed read', async () => {
        judge.record(offered())
        await deliver(UNIT)
        await judge.converge(50, NEVER_ABORTED)
        await deliver('run-a-2')
        truthFails = 'The operation was aborted due to timeout'

        const [result] = await judge.check([{ name: 'at_least_once', params: {} }], {}, NO_RESETS)

        expect({ result, unread: judge.evidence().unread }).toEqual({
            result: expect.objectContaining({ passed: true }),
            unread: 'the truth read hit a harness limit at record 1 of 2: 2 of 2 attempts failed, the last with The operation was aborted due to timeout',
        })
    })

    it('names the sends whose SES feedback was still in flight when its final truth read reached its deadline', async () => {
        const hanging = http.createServer(() => undefined)
        await new Promise<void>((resolve) => hanging.listen(0, '127.0.0.1', resolve))
        await edge.close()
        edge = await startProviderEdge({
            port: 0,
            trackingKeys: TRACKING_KEYS,
            caDir,
            feedbackUrl: `http://127.0.0.1:${(hanging.address() as AddressInfo).port}/public/m/ses_webhook`,
        })
        try {
            await internalFetch(`${edge.url}/_feedback`, {
                method: 'PUT',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ delivery: 1 }),
            })
            finalMs = 0
            judge = judgeOf()
            await judge.open(SEED)
            judge.record(offered())
            ses.destroy()
            ses = new SESv2Client({
                endpoint: edge.url,
                region: 'us-east-1',
                credentials: { accessKeyId: 'edge', secretAccessKey: 'edge' },
                maxAttempts: 1,
            })
            await ses.send(
                new SendEmailCommand({
                    FromEmailAddress: 'flows@www.example.com',
                    Destination: { ToAddresses: [`${UNIT}@${UNIT_EMAIL_DOMAIN}`] },
                    Content: { Simple: { Subject: { Data: 'Scenario' }, Body: { Text: { Data: 'Scenario' } } } },
                    ConfigurationSetName: 'scenario-tracking',
                })
            )
            await judge.converge(20, NEVER_ABORTED)

            const [result] = await judge.check([{ name: 'no_loss', params: {} }], {}, NO_RESETS)

            const reason = 'feedback in flight at the final read: the edge was still posting the feedback of 1 send'
            expect({ result, evidence: judge.evidence() }).toMatchObject({
                result: { name: 'no_loss', passed: false, unjudged: reason },
                evidence: { feedbackInFlight: 1, unsettled: reason },
            })
        } finally {
            hanging.closeAllConnections()
            await new Promise<void>((resolve) => hanging.close(() => resolve()))
        }
    })

    describe('reading a large truth', () => {
        const LARGE_TRUTH_RECORDS = 1_500_000
        const PAGE = 1000
        const POLL_BOUND_MS = 100
        const FINAL_BOUND_MS = 5000
        const SLOW_PAGE_MS = 300

        type PageFault = 'slow' | 'reset' | 'empty' | 'stale' | undefined

        let truth: Truth
        let edge: ProviderEdge
        let front: http.Server
        let faultOf: (after: number) => PageFault
        let heads: number
        let headsAnswered: number

        beforeEach(async () => {
            truth = new Truth()
            heads = 0
            headsAnswered = Infinity
            edge = await startProviderEdge({ port: 0, truth })
            front = http.createServer((req, res) => {
                const url = new URL(req.url ?? '/', edge.url)
                if (url.pathname === '/_truth/head' && ++heads > headsAnswered) {
                    res.writeHead(200, { 'content-type': 'application/json' })
                    res.end('{}')
                    return
                }
                const fault = url.pathname === '/_truth' ? faultOf(Number(url.searchParams.get('after'))) : undefined
                if (fault === 'reset') {
                    req.socket.destroy()
                }
                if (fault === 'empty' || fault === 'stale') {
                    const after = Number(url.searchParams.get('after'))
                    const records = fault === 'stale' ? truth.page(after - 1, 1).records : []
                    res.writeHead(200, { 'content-type': 'application/json' })
                    res.end(JSON.stringify({ records, next: after + 1 }))
                }
                if (fault !== undefined && fault !== 'slow') {
                    return
                }
                const forward = (): void => {
                    http.get(`${edge.url}${req.url}`, (answer) => {
                        res.writeHead(answer.statusCode ?? 502, answer.headers)
                        answer.pipe(res)
                    })
                }
                if (fault === 'slow') {
                    setTimeout(forward, SLOW_PAGE_MS)
                    return
                }
                forward()
            })
            await new Promise<void>((resolve) => front.listen(0, '127.0.0.1', resolve))
        })

        afterEach(async () => {
            front.closeAllConnections()
            await new Promise<void>((resolve) => front.close(() => resolve()))
            await edge.close()
        })

        const readOf = (records: TruthRecord[]): { read: number; inOrder: boolean } => ({
            read: records.length,
            inOrder: records.every(({ seq }, i) => seq === i + 1),
        })

        const append = (records: number): void => {
            for (let i = 1; i <= records; i++) {
                truth.append({ kind: 'ses.send', status: 200, unitId: `run-a-${i}`, actionId: 'email', detail: {} })
            }
        }

        const slowAt = (at: number) => (): ((after: number) => PageFault) => (after) =>
            after === at ? 'slow' : undefined

        const resettingOnce = (at: number) => (): ((after: number) => PageFault) => {
            let reset = false
            return (after) => (after === at && !reset && (reset = true) ? 'reset' : undefined)
        }

        const resettingFrom = (at: number) => (): ((after: number) => PageFault) => (after) =>
            after >= at ? 'reset' : undefined

        const recordingMoreOnTheFirstPage = (more: number) => (): ((after: number) => PageFault) => (after) => {
            if (after === 0) {
                append(more)
            }
            return undefined
        }

        const answeringFrom = (at: number, fault: PageFault) => (): ((after: number) => PageFault) => (after) =>
            after >= at ? fault : undefined

        const judgeOf = (backoffMs: number, around = (source: TruthSource): TruthSource => source): Judge =>
            createJudge({
                truth: around(
                    edgeTruth(`http://127.0.0.1:${(front.address() as AddressInfo).port}`, {
                        pollMs: POLL_BOUND_MS,
                        finalMs: FINAL_BOUND_MS,
                    })
                ),
                probe: { unfinishedJobs: () => Promise.resolve(0) },
                fetchRetries: 3,
                finalRead: { attempts: 3, backoffMs },
            })

        it.each<[string, number, () => (after: number) => PageFault, object]>([
            [
                'reads all of it when one page answers slower than a converge poll waits',
                LARGE_TRUTH_RECORDS,
                slowAt(LARGE_TRUTH_RECORDS / 2),
                { read: LARGE_TRUTH_RECORDS, unread: undefined },
            ],
            [
                'reads all of it when one page request fails once',
                3 * PAGE,
                resettingOnce(PAGE),
                { read: 3 * PAGE, unread: undefined },
            ],
            [
                'reads once more to a later head when the edge records more during the read, then stops',
                1.5 * PAGE,
                recordingMoreOnTheFirstPage(PAGE),
                { read: 2.5 * PAGE, unread: undefined },
            ],
            [
                'keeps what it read and names a harness limit when the edge stops answering',
                3 * PAGE,
                resettingFrom(2 * PAGE),
                {
                    read: 2 * PAGE,
                    unread: expect.stringMatching(
                        /^the truth read hit a harness limit at record 2000 of 3000: 3 of 3 attempts failed, the last with /
                    ),
                },
            ],
            [
                'keeps what it read and names a harness limit when the edge answers an empty page before the head',
                3 * PAGE,
                answeringFrom(2 * PAGE, 'empty'),
                {
                    read: 2 * PAGE,
                    unread: 'the truth read hit a harness limit at record 2000 of 3000: the edge answered no records past 2000',
                },
            ],
            [
                'keeps what it read and names a harness limit when the edge answers the last record again',
                3 * PAGE,
                answeringFrom(2 * PAGE, 'stale'),
                {
                    read: 2 * PAGE,
                    unread: 'the truth read hit a harness limit at record 2000 of 3000: the edge answered no records past 2000',
                },
            ],
        ])('%s', async (_story, records, fault, expected) => {
            faultOf = fault()
            const judge = judgeOf(0)
            await judge.open(SEED)
            append(records)

            await judge.check([], {}, NO_RESETS)

            const { truth: read, unread } = judge.evidence()
            expect({ ...readOf(read), unread }).toEqual({ ...expected, inOrder: true })
        })

        const stoppingAt =
            (at: number, run: AbortController) =>
            (after: number): PageFault => {
                if (after !== at) {
                    return undefined
                }
                run.abort()
                return undefined
            }

        it.each<[string, (run: AbortController) => (after: number) => PageFault, number, string | RegExp]>([
            [
                'before it starts',
                (run) => {
                    run.abort()
                    return () => undefined
                },
                0,
                'the truth read hit a harness limit at record 0: the run was stopped',
            ],
            [
                'between pages the edge answers',
                (run) => stoppingAt(PAGE, run),
                2 * PAGE,
                'the truth read hit a harness limit at record 2000 of 3000: the run was stopped',
            ],
        ])('stops the read when the run is stopped %s', async (_story, fault, records, expected) => {
            const run = new AbortController()
            const judge = judgeOf(600_000)
            await judge.open(SEED)
            append(3 * PAGE)
            faultOf = fault(run)

            await judge.check([], {}, NO_RESETS, run.signal)

            const { truth: read, unread } = judge.evidence()
            expect({ ...readOf(read), unread }).toEqual({
                read: records,
                inOrder: true,
                unread: typeof expected === 'string' ? expected : expect.stringMatching(expected),
            })
        })

        it('stops the read when the run is stopped while it waits to retry a failed page', async () => {
            const run = new AbortController()
            const stoppingOnceTheBackoffStarts = (source: TruthSource): TruthSource => ({
                ...source,
                after: (cursor, read) =>
                    source.after(cursor, read).catch((error: unknown) => {
                        setImmediate(() => run.abort())
                        throw error
                    }),
            })
            const judge = judgeOf(600_000, stoppingOnceTheBackoffStarts)
            await judge.open(SEED)
            append(3 * PAGE)
            faultOf = resettingFrom(2 * PAGE)()

            await judge.check([], {}, NO_RESETS, run.signal)

            const { truth: read, unread } = judge.evidence()
            expect({ ...readOf(read), unread }).toEqual({
                read: 2 * PAGE,
                inOrder: true,
                unread: expect.stringMatching(
                    /^the truth read hit a harness limit at record 2000 of 3000: 1 of 3 attempts failed, the last with /
                ),
            })
        })

        it('keeps what it read and names a harness limit when the edge answers no head', async () => {
            faultOf = () => undefined
            headsAnswered = 1
            const judge = judgeOf(0)
            await judge.open(SEED)
            append(PAGE)

            await judge.check([], {}, NO_RESETS)

            const { truth: read, unread } = judge.evidence()
            expect({ ...readOf(read), unread }).toEqual({
                read: 0,
                inOrder: true,
                unread: 'the truth read hit a harness limit at record 0: the edge answered no head',
            })
        })
    })
})
