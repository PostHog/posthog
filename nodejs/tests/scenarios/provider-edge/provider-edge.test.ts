import { CardFault, FaultHold, ProviderEdge, TruthHead, TruthPage, headWaitOf, holdOf, startProviderEdge } from '.'
import { Destination, SESv2Client, SendEmailCommand } from '@aws-sdk/client-sesv2'
import { createHash } from 'crypto'
import http from 'http'

import { EmailTrackingCodeSigner } from '~/cdp/services/messaging/helpers/tracking-code'
import { parseJSON } from '~/common/utils/json-parse'
import { internalFetch } from '~/common/utils/request'
import { waitForExpect } from '~/tests/helpers/expectations'

import { FaultRule, heldAnswerRule, ruleOf } from './faults'
import { Truth } from './truth'

const TRACKING_KEYS = 'scenario-tracking-key'
const ALICE = 'run-1-1@www.example.com'
const BOB = 'run-1-2@www.example.com'

describe('provider edge', () => {
    let edge: ProviderEdge
    let ses: SESv2Client
    let edgeTruth: Truth

    beforeEach(async () => {
        edgeTruth = new Truth()
        edge = await startProviderEdge({ port: 0, trackingKeys: TRACKING_KEYS, truth: edgeTruth })
        ses = new SESv2Client({
            endpoint: edge.url,
            region: 'us-east-1',
            credentials: { accessKeyId: 'edge', secretAccessKey: 'edge' },
            maxAttempts: 1,
        })
    })

    afterEach(async () => {
        ses.destroy()
        await edge.close()
    })

    const send = (to: string | Destination, trackingCode?: string): Promise<string> =>
        ses
            .send(
                new SendEmailCommand({
                    FromEmailAddress: 'flows@www.example.com',
                    Destination: typeof to === 'string' ? { ToAddresses: [to] } : to,
                    Content: {
                        Simple: {
                            Subject: { Data: 'Hello' },
                            Body: { Text: { Data: 'Hello there' } },
                            Headers: trackingCode ? [{ Name: 'X-PostHog-Tracking-Code', Value: trackingCode }] : [],
                        },
                    },
                })
            )
            .then(
                () => 'sent',
                (error: Error) => error.name
            )

    const sendEach = async (recipients: string[]): Promise<string[]> => {
        const outcomes: string[] = []
        for (const recipient of recipients) {
            outcomes.push(await send(recipient))
        }
        return outcomes
    }

    const call = async <T = unknown>(
        method: string,
        path: string,
        body?: object | null
    ): Promise<{ status: number; json: T }> => {
        const response = await internalFetch(`${edge.url}${path}`, {
            method,
            headers: { 'content-type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        })
        const text = await response.text()
        return { status: response.status, json: (text ? parseJSON(text) : undefined) as T }
    }

    const truth = async (query = ''): Promise<TruthPage> => (await call<TruthPage>('GET', `/_truth${query}`)).json

    const addFault = async (fault: object): Promise<string> => {
        const { status, json } = await call<{ id: string }>('POST', '/_faults', fault)
        expect(status).toBe(201)
        return json.id
    }

    it('records a send with the unit id from the recipient and the action and invocation ids from the signed tracking code', async () => {
        const trackingCode = new EmailTrackingCodeSigner(TRACKING_KEYS, 'https://track.example.com').generate({
            functionId: 'flow-1',
            id: 'invocation-1',
            teamId: 1,
            state: { actionId: 'email-step' },
        })

        expect(await send(ALICE, trackingCode)).toBe('sent')

        expect((await truth()).records).toEqual([
            expect.objectContaining({
                seq: 1,
                kind: 'ses.send',
                status: 200,
                unitId: 'run-1-1',
                actionId: 'email-step',
                invocationId: 'invocation-1',
            }),
        ])
    })

    it('records a send it reads and drops before answering as unanswered, with the fault that dropped it', async () => {
        await addFault({ name: 'ses.ambiguous', params: { accepted: false }, dose: { count: 1 } })

        expect(await send(ALICE)).toBe('Error')

        expect((await truth()).records).toEqual([
            expect.objectContaining({ kind: 'ses.send', status: 0, fault: 'ses.ambiguous', unitId: 'run-1-1' }),
        ])
    })

    it('leaves tracking unknown when the edge has no configuration sets', async () => {
        expect(await send(ALICE)).toBe('sent')

        expect((await truth()).records[0].detail.message!.tracked).toBeUndefined()
    })

    it('serves each sent attachment over the truth endpoint as its size and digest instead of its bytes', async () => {
        const invoice = Buffer.from('%PDF-1.4 invented invoice')
        const logo = Buffer.from('invented logo pixels')

        await ses.send(
            new SendEmailCommand({
                FromEmailAddress: 'flows@www.example.com',
                Destination: { ToAddresses: [ALICE] },
                Content: {
                    Simple: {
                        Subject: { Data: 'Hello' },
                        Body: { Html: { Data: '<img src="cid:logo">' } },
                        Attachments: [
                            { FileName: 'invoice.pdf', ContentType: 'application/pdf', RawContent: invoice },
                            {
                                FileName: 'logo.png',
                                ContentType: 'image/png',
                                ContentId: 'logo',
                                ContentDisposition: 'INLINE',
                                RawContent: logo,
                            },
                        ],
                    },
                },
            })
        )

        const sha256 = (bytes: Buffer): string => createHash('sha256').update(bytes).digest('hex')
        expect((await truth()).records[0].detail.message!.attachments).toEqual([
            {
                filename: 'invoice.pdf',
                contentType: 'application/pdf',
                inline: false,
                size: invoice.length,
                sha256: sha256(invoice),
            },
            {
                filename: 'logo.png',
                contentType: 'image/png',
                contentId: 'logo',
                inline: true,
                size: logo.length,
                sha256: sha256(logo),
            },
        ])
    })

    it('answers a request target that is not a URL with a 400', async () => {
        expect(await call('GET', '//edge:99999/')).toEqual({
            status: 400,
            json: { message: 'The request target is not a URL.' },
        })
    })

    const subject = { Simple: { Subject: { Data: 'Hello' } } }

    it.each<[string, object | null, string]>([
        [
            'an address list that is not a list',
            { FromEmailAddress: 'flows@www.example.com', Destination: { ToAddresses: ALICE }, Content: subject },
            'Destination.ToAddresses',
        ],
        [
            'a null body part',
            {
                FromEmailAddress: 'flows@www.example.com',
                Destination: { ToAddresses: [ALICE] },
                Content: { Simple: { Subject: { Data: 'Hello' }, Body: { Text: null } } },
            },
            'Content.Simple.Body.Text',
        ],
        ['no sender', { Destination: { ToAddresses: [ALICE] }, Content: subject }, 'FromEmailAddress'],
        ['a body that is not an object', null, 'request'],
    ])('records a send with %s as a 400 naming the field', async (_name, body, field) => {
        const { status } = await call('POST', '/v2/email/outbound-emails', body)

        expect(status).toBe(400)
        expect((await truth()).records).toEqual([
            expect.objectContaining({ status: 400, detail: { error: expect.stringContaining(`${field}: `) } }),
        ])
    })

    it('keeps serving after a client aborts its upload', async () => {
        await new Promise<void>((resolve) => {
            const upload = http.request(`${edge.url}/_faults`, {
                method: 'POST',
                headers: { 'content-length': '1000' },
            })
            upload.on('error', () => resolve())
            upload.write('{"name"', () => upload.destroy())
        })

        expect((await call('GET', '/_health')).json).toEqual({ ok: true })
    })

    it('rejects startup on a port another listener holds', async () => {
        await expect(startProviderEdge({ port: Number(new URL(edge.url).port) })).rejects.toThrow('EADDRINUSE')
    })

    it('correlates and matches a recipient with a display name by its bare address', async () => {
        await addFault({
            name: 'ses.reject',
            params: { type: 'rejected' },
            match: { recipient: ALICE },
            dose: { count: 1 },
        })

        expect(await sendEach([`"Alice" <${ALICE}>`, `"Alice" <${ALICE}> (work)`])).toEqual(['MessageRejected', 'sent'])

        expect((await truth()).records.map((record) => record.unitId)).toEqual(['run-1-1', 'run-1-1'])
    })

    it('applies a share at every crossing even where the product rounds just below it', async () => {
        await addFault({ name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 0.58 } })

        const outcomes = await sendEach(Array.from({ length: 50 }, () => ALICE))

        expect(outcomes.filter((outcome) => outcome === 'MessageRejected')).toHaveLength(29)
    })

    it.each([
        ['a counted dose', { count: 2 }, ['MessageRejected', 'sent', 'MessageRejected', 'sent']],
        ['a share', { share: 0.5 }, ['sent', 'sent', 'MessageRejected', 'sent']],
    ])('rejects %s of the sends to the matched recipient', async (_name, dose, expected) => {
        await addFault({ name: 'ses.reject', params: { type: 'rejected' }, match: { recipient: ALICE }, dose })

        expect(await sendEach([ALICE, BOB, ALICE, ALICE])).toEqual(expected)
        expect((await truth()).records.map((record) => [record.unitId, record.status, record.fault])).toEqual(
            expected.map((outcome, index) => [
                index === 1 ? 'run-1-2' : 'run-1-1',
                outcome === 'sent' ? 200 : 400,
                outcome === 'sent' ? undefined : 'ses.reject',
            ])
        )
    })

    it('holds the next send for an armed accept boundary before a seeded share sees it', async () => {
        const hold = edge.hold(heldAnswerRule())
        edge.addFault({
            ...ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 1 } }),
            pick: '1:0',
        })

        let answered = false
        const answer = send(ALICE).finally(() => (answered = true))
        const accepted = await hold.accepted!(AbortSignal.timeout(2000))
        const pending = !answered
        await hold.release()

        expect({ accepted, pending, answer: await answer }).toEqual({ accepted: true, pending: true, answer: 'sent' })
    })

    it('gives a unit its own first draw when an earlier run sent the same ordinal first', async () => {
        const seeded = {
            ...ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 0.5 } }),
            pick: '6:0',
        }
        const alone = edge.addFault(seeded)
        const firstDraw = await send('run-2-7@www.example.com')
        edge.removeFault(alone)
        edge.addFault(seeded)
        await send('run-1-7@www.example.com')

        expect({ firstDraw, afterEarlierRun: await send('run-2-7@www.example.com') }).toEqual({
            firstDraw: 'MessageRejected',
            afterEarlierRun: 'MessageRejected',
        })
    })

    it('stops applying a fault once its time window passes', async () => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        try {
            await addFault({ name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 1 }, for: '30s' })
            expect(await send(ALICE)).toBe('MessageRejected')

            clock.mockReturnValue(start + 30_000)

            expect(await send(ALICE)).toBe('sent')
        } finally {
            clock.mockRestore()
        }
    })

    it('answers sends over the throttle rate with the throttling error the email worker reschedules', async () => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        try {
            await addFault({ name: 'ses.throttle', params: { rate: 2 } })
            expect(await sendEach([ALICE, BOB, ALICE])).toEqual(['sent', 'sent', 'TooManyRequestsException'])

            clock.mockReturnValue(start + 1000)

            expect(await sendEach([ALICE, BOB, ALICE])).toEqual(['sent', 'sent', 'TooManyRequestsException'])
            expect((await truth()).records.map((record) => [record.unitId, record.status, record.fault])).toEqual([
                ['run-1-1', 200, undefined],
                ['run-1-2', 200, undefined],
                ['run-1-1', 429, 'ses.throttle'],
                ['run-1-1', 200, undefined],
                ['run-1-2', 200, undefined],
                ['run-1-1', 429, 'ses.throttle'],
            ])
        } finally {
            clock.mockRestore()
        }
    })

    it.each<[string, CardFault[], string[], string[]]>([
        [
            'counts only the sends that go out against the throttle rate',
            [
                { name: 'ses.throttle', params: { rate: 1 } },
                { name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } },
            ],
            [ALICE, ALICE, ALICE],
            ['MessageRejected', 'sent', 'TooManyRequestsException'],
        ],
        [
            'counts an accepted ambiguous send against the throttle rate, because SES took it',
            [
                { name: 'ses.throttle', params: { rate: 1 } },
                { name: 'ses.ambiguous', params: { accepted: true }, dose: { count: 1 } },
            ],
            [ALICE, ALICE],
            ['Error', 'TooManyRequestsException'],
        ],
        [
            'does not count a refused ambiguous send against the throttle rate',
            [
                { name: 'ses.throttle', params: { rate: 1 } },
                { name: 'ses.ambiguous', params: { accepted: false }, dose: { count: 1 } },
            ],
            [ALICE, ALICE],
            ['Error', 'sent'],
        ],
        [
            'answers a send over the throttle rate with the throttle, though a rejection added before it matches',
            [
                { name: 'ses.reject', params: { type: 'rejected' }, match: { recipient: BOB }, dose: { share: 1 } },
                { name: 'ses.throttle', params: { rate: 1 } },
            ],
            [ALICE, BOB],
            ['sent', 'TooManyRequestsException'],
        ],
    ])('%s', async (_story, faults, recipients, outcomes) => {
        const clock = jest.spyOn(Date, 'now').mockReturnValue(Date.now())
        try {
            for (const fault of faults) {
                await addFault(fault)
            }

            expect(await sendEach(recipients)).toEqual(outcomes)
        } finally {
            clock.mockRestore()
        }
    })

    const rejectFor = (recipient: string): CardFault => ({
        name: 'ses.reject',
        params: { type: 'rejected' },
        match: { recipient },
        dose: { share: 1 },
    })

    it.each<[string, (forAlice: string) => string, string[]]>([
        ['one fault by its id', (forAlice) => `/_faults/${forAlice}`, ['sent', 'MessageRejected']],
        ['every fault', () => '/_faults', ['sent', 'sent']],
    ])('stops applying %s once the edge removes it', async (_name, pathOf, outcomes) => {
        const forAlice = await addFault(rejectFor(ALICE))
        await addFault(rejectFor(BOB))
        expect(await sendEach([ALICE, BOB])).toEqual(['MessageRejected', 'MessageRejected'])

        expect((await call('DELETE', pathOf(forAlice))).status).toBe(204)

        expect(await sendEach([ALICE, BOB])).toEqual(outcomes)
    })

    it.each<[string, (rule: FaultRule) => () => Promise<unknown>]>([
        [
            'its valve releases',
            (rule) => {
                const hold = edge.hold(rule)
                return () => hold.release()
            },
        ],
        [
            'the edge clears its faults',
            (rule) => {
                edge.addFault(rule)
                return () => Promise.resolve(edge.clearFaults())
            },
        ],
        [
            'the control API removes it by id',
            (rule) => {
                const id = edge.addFault(rule)
                return () => call('DELETE', `/_faults/${id}`)
            },
        ],
        [
            'the control API clears every fault',
            (rule) => {
                edge.addFault(rule)
                return () => call('DELETE', '/_faults')
            },
        ],
    ])('answers a send it holds once %s', async (_path, park) => {
        const remove = park(heldAnswerRule())
        const answer = send(ALICE)
        await waitForExpect(() => expect(edge.sent).toHaveLength(1), 2000, 5)

        await remove()

        expect(await answer).toBe('sent')
    })

    it.each<[string, boolean]>([
        ['reports a send it took when the drive ends while it waits', true],
        ['reports no send when the drive ends before it took one', false],
    ])('%s', async (_story, sends) => {
        const hold = edge.hold(heldAnswerRule())
        const drive = new AbortController()
        const waiting = hold.accepted!(drive.signal)
        const append = edgeTruth.append.bind(edgeTruth)
        edgeTruth.append = (record) => {
            const appended = append(record)
            drive.abort()
            return appended
        }
        const answer = sends ? send(ALICE) : Promise.resolve(undefined)
        if (!sends) {
            drive.abort()
        }

        const accepted = await waiting
        await hold.release()

        expect({ accepted, answer: await answer }).toEqual({ accepted: sends, answer: sends ? 'sent' : undefined })
    })

    it.each<[string, Destination]>([
        ['cc', { ToAddresses: [ALICE], CcAddresses: [BOB] }],
        ['bcc', { ToAddresses: [ALICE], BccAddresses: [BOB] }],
    ])('applies a fault to a send whose %s addresses hold the matched recipient', async (_name, destination) => {
        await addFault(rejectFor(BOB))

        expect(await send(destination)).toBe('MessageRejected')
    })

    it('answers a fault id it no longer holds with a 404', async () => {
        const id = await addFault(rejectFor(ALICE))
        await call('DELETE', `/_faults/${id}`)

        expect((await call('DELETE', `/_faults/${id}`)).status).toBe(404)
    })

    it('keeps the truth when the faults are cleared', async () => {
        await addFault(rejectFor(ALICE))
        await sendEach([ALICE, BOB])
        await call('DELETE', '/_faults')
        await send(ALICE)

        expect((await truth()).records.map((record) => record.seq)).toEqual([1, 2, 3])
    })

    it.each<[string, { sendAt: number; releaseAt?: number }, boolean]>([
        ['observes a held fault from a send in the last moment of its window', { sendAt: 9_999 }, true],
        ['does not observe a held fault from a send after its window', { sendAt: 10_001 }, false],
        ['observes a held fault from a send just before the drive released it', { sendAt: 5, releaseAt: 6 }, true],
    ])('%s', async (_story, { sendAt, releaseAt }, observedFault) => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        const released = new AbortController()
        try {
            const held = edge.hold(ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } }))
            const observed = held.observed(released.signal)
            clock.mockReturnValue(start + sendAt)
            const answer = await send(ALICE)
            if (releaseAt !== undefined) {
                clock.mockReturnValue(start + releaseAt)
                released.abort()
            }
            clock.mockReturnValue(start + 10_001)

            expect({ answer, observed: await observed }).toEqual({ answer: 'MessageRejected', observed: observedFault })
        } finally {
            clock.mockRestore()
        }
    })

    it('does not observe a fault the edge first applied after the drive released its hold', async () => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        try {
            const faultId = edge.addFault(
                ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } })
            )
            let readArrives = (): void => undefined
            const answered = new Promise<void>((resolve) => (readArrives = resolve))
            const held = holdOf({
                firstAppliedAt: () => answered.then(() => edge.firstAppliedAt(faultId)),
                remove: () => Promise.resolve(edge.removeFault(faultId)),
            })
            const released = new AbortController()
            const observed = held.observed(released.signal)
            clock.mockReturnValue(start + 5)
            released.abort()
            clock.mockReturnValue(start + 6)
            const answer = await send(ALICE)
            readArrives()

            expect({ answer, observed: await observed }).toEqual({ answer: 'MessageRejected', observed: false })
        } finally {
            clock.mockRestore()
        }
    })

    it.each<[string, (hold: FaultHold) => Promise<boolean>]>([
        ['observed', (hold) => hold.observed()],
        ['accepted', (hold) => hold.accepted!(new AbortController().signal)],
    ])(
        'keeps a fault %s once it read it applied, when the faults are cleared before another read',
        async (_, waitOn) => {
            const faultId = edge.addFault(
                ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } })
            )
            const answer = await send(ALICE)
            const held = holdOf({
                firstAppliedAt: () => {
                    const appliedAt = edge.firstAppliedAt(faultId)
                    edge.clearFaults()
                    return Promise.resolve(appliedAt)
                },
                remove: () => Promise.resolve(edge.removeFault(faultId)),
            })

            expect({ answer, held: await waitOn(held) }).toEqual({ answer: 'MessageRejected', held: true })
        }
    )

    const observedUntil = (hold: FaultHold, holdEnds: AbortSignal): Promise<boolean> => hold.observed(holdEnds)
    const acceptedUntil = (hold: FaultHold, holdEnds: AbortSignal): Promise<boolean> => hold.accepted!(holdEnds)

    it.each<[string, string, string, (hold: FaultHold, holdEnds: AbortSignal) => Promise<boolean>, number, boolean]>([
        ['keeps', 'observed', 'before', observedUntil, 0, true],
        ['keeps', 'accepted', 'before', acceptedUntil, 0, true],
        ['does not count', 'observed', 'after', observedUntil, 1_000, false],
        ['does not count', 'accepted', 'after', acceptedUntil, 1_000, false],
    ])(
        '%s a fault %s that applied %s the hold ended, while a read was on its way back',
        async (_, __, ___, waitOn, appliedFromEndMs, expected) => {
            let answerFirstRead: (() => void) | undefined
            const appliedAt = Date.now() + appliedFromEndMs
            const held = holdOf({
                firstAppliedAt: () =>
                    answerFirstRead === undefined
                        ? new Promise((resolve) => (answerFirstRead = () => resolve(undefined)))
                        : Promise.resolve(appliedAt),
                remove: () => Promise.resolve(),
            })
            const holdEnds = new AbortController()
            const waiting = waitOn(held, holdEnds.signal)
            holdEnds.abort()
            answerFirstRead!()

            expect(await waiting).toBe(expected)
        }
    )

    it.each<[string, (hold: FaultHold, holdEnds: AbortSignal) => Promise<boolean>]>([
        ['observed', observedUntil],
        ['accepted', acceptedUntil],
    ])(
        'stops reading a fault %s after one more read once the hold ended, even within the same millisecond',
        async (_, waitOn) => {
            const clock = jest.spyOn(Date, 'now').mockReturnValue(Date.now())
            try {
                let answerFirstRead: (() => void) | undefined
                let readsAfterTheEnd = 0
                const held = holdOf({
                    firstAppliedAt: () => {
                        if (answerFirstRead === undefined) {
                            return new Promise((resolve) => (answerFirstRead = () => resolve(undefined)))
                        }
                        readsAfterTheEnd += 1
                        return readsAfterTheEnd > 5
                            ? Promise.reject(new Error('still reading after the hold ended'))
                            : Promise.resolve(undefined)
                    },
                    remove: () => Promise.resolve(),
                })
                const holdEnds = new AbortController()
                const waiting = waitOn(held, holdEnds.signal)
                holdEnds.abort()
                answerFirstRead!()

                expect({ applied: await waiting, readsAfterTheEnd }).toEqual({ applied: false, readsAfterTheEnd: 1 })
            } finally {
                clock.mockRestore()
            }
        }
    )

    it('does not observe a fault for a drive that ended before its observation began', async () => {
        const held = edge.hold(ruleOf({ name: 'ses.reject', params: { type: 'rejected' }, dose: { count: 1 } }))
        const answer = await send(ALICE)

        expect({ answer, observed: await held.observed(AbortSignal.abort()) }).toEqual({
            answer: 'MessageRejected',
            observed: false,
        })
    })

    it.each<[string, string | null, number]>([
        ['no wait when the head names none', null, 0],
        ['the wait the head names', '5000', 5000],
        ['the longest wait a timer holds when the head names more', String(2 ** 31), 2 ** 31 - 1],
    ])('waits for feedback on a truth head read for %s', (_story, param, waitMs) => {
        expect(headWaitOf(param)).toBe(waitMs)
    })

    it.each<[string, string, TruthPage | TruthHead]>([
        [
            'after a sequence number up to the limit',
            '?after=1&limit=1',
            { records: [expect.objectContaining({ seq: 2, unitId: 'run-1-2' })], next: 2 },
        ],
        ['past its end as an empty page', '?after=3', { records: [], next: 3 }],
        [
            'with the default limit when the limit is zero',
            '?after=1&limit=0',
            { records: [expect.objectContaining({ seq: 2 }), expect.objectContaining({ seq: 3 })], next: 3 },
        ],
        ['as only its head', '/head', { head: 3, feedbackInFlight: 0 }],
    ])('pages the truth %s', async (_name, query, page) => {
        await sendEach([ALICE, BOB, ALICE])

        expect(await truth(query)).toEqual(page)
    })

    it.each([
        ['a fault no card can name', { name: 'ses.status', params: { status: 500 }, dose: { count: 1 } }, 'name'],
        ['a fault without a dose', { name: 'ses.reject', params: { type: 'rejected' } }, 'dose'],
        ['a share above one', { name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 2 } }, 'dose'],
        ['a throttle rate below one per second', { name: 'ses.throttle', params: { rate: 0.5 } }, 'params.rate'],
        [
            'a bounce on an edge that cannot sign feedback',
            { name: 'ses.reject', params: { type: 'bounce' }, dose: { count: 1 } },
            'params.type',
        ],
        [
            'a destination status that is not a final answer',
            { name: 'dest.status', params: { code: 100 }, dose: { count: 1 } },
            'params.code',
        ],
    ])('refuses %s and names the field', async (_name, fault, field) => {
        const { status, json } = await call<{ problems: string[] }>('POST', '/_faults', fault)

        expect(status).toBe(400)
        expect(json.problems).toEqual(expect.arrayContaining([expect.stringMatching(new RegExp(`^${field}`))]))
        expect(await send(ALICE)).toBe('sent')
    })
})
