import { register } from 'prom-client'
import { v5 as uuidv5 } from 'uuid'

import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { pinDate } from '~/tests/helpers/pin-date'
import { createRecordingIngestionOutputs } from '~/tests/helpers/recording-ingestion-outputs'

import { EMAIL_STATUS_OUTPUT, EmailStatusOutput } from '../../outputs/outputs'
import { CyclotronJobInvocation, CyclotronJobInvocationResult } from '../../types'
import { TRANSACTIONAL_EMAIL_EVENT } from '../hogflows/hogflow-sensitivity'
import {
    EmailStatus,
    EmailStatusRow,
    EmailStatusService,
    EmailStatusUpdate,
    RefusedSendReason,
    buildEmailStatusRow,
} from './email-status.service'

const failedWrites = async (status: EmailStatus): Promise<number> =>
    (await register.getSingleMetric('cdp_email_status_write_failed')!.get()).values.find(
        (v) => v.labels.status === status
    )?.value ?? 0

describe('EmailStatusService', () => {
    const createdAt = Date.UTC(2026, 0, 2, 3, 4, 5, 678)
    const messageId = new UUIDT(createdAt).toString()
    const keyedMessageId = uuidv5('a-key', '6ba7b811-9dad-11d1-80b4-00c04fd430c8')
    const triggerTime = new Date(Date.UTC(2026, 0, 2, 3, 9, 0, 250))
    const now = Date.UTC(2026, 0, 2, 4, 0, 0, 0)

    beforeEach(() => pinDate(now))
    afterEach(() => jest.useRealTimers())

    it.each([
        ['the message id', messageId, undefined, '2026-01-02 03:04:05.678000'],
        ['the message id, whatever time the writer carries', messageId, triggerTime, '2026-01-02 03:04:05.678000'],
        ['the carried time for a keyed message id', keyedMessageId, triggerTime, '2026-01-02 03:09:00.250000'],
    ])(
        'builds a row whose created_at comes from %s and whose version leads with the status rank',
        (_desc, id, messageCreatedAt, expectedCreatedAt) => {
            const statusAt = new Date(Date.UTC(2026, 0, 3, 10, 0, 0, 123))

            expect(
                buildEmailStatusRow({
                    teamId: 2,
                    messageId: id,
                    status: 'bounced',
                    reason: 'hard',
                    statusAt,
                    messageCreatedAt,
                })
            ).toEqual({
                team_id: 2,
                message_id: id,
                status: 'bounced',
                // 6 * 2^48 + status_at in ms, as a decimal string for ClickHouse's UInt64.
                version: (6n * 2n ** 48n + BigInt(statusAt.getTime())).toString(),
                created_at: expectedCreatedAt,
                status_at: '2026-01-03 10:00:00.123000',
                reason: 'hard',
                recipient: '',
                function_id: '',
                sending_domain: '',
            })
        }
    )

    it('ranks every status above the previous one even when it is timestamped earlier', () => {
        const updates: Pick<EmailStatusUpdate, 'status' | 'reason' | 'runOutcome'>[] = [
            { status: 'queued' },
            { status: 'failed', reason: 'hog_error', runOutcome: true },
            { status: 'failed', reason: 'provider_error' },
            { status: 'sent' },
            { status: 'failed', reason: 'provider_rejected' },
            { status: 'delivered' },
            { status: 'bounced', reason: 'hard' },
            { status: 'complained' },
        ]
        const versions = updates.map((update, index) =>
            BigInt(
                buildEmailStatusRow({
                    teamId: 2,
                    messageId,
                    ...update,
                    // Each later status carries an earlier time, as a late webhook or a clock skew would.
                    statusAt: new Date(createdAt + (updates.length - index) * 60_000),
                }).version
            )
        )

        expect(versions).toEqual([...versions].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0)))
        expect(new Set(versions).size).toEqual(updates.length)
    })

    describe('run outcomes', () => {
        const runResult = (
            triggerEvent: string,
            outcome: Partial<Pick<CyclotronJobInvocationResult, 'error' | 'canceled' | 'finished'>>,
            id = messageId
        ): CyclotronJobInvocationResult =>
            ({
                invocation: {
                    id,
                    teamId: 2,
                    functionId: 'flow-id',
                    hogFlow: { id: 'flow-id' },
                    state: { event: { event: triggerEvent, timestamp: triggerTime.toISOString() } },
                },
                finished: true,
                ...outcome,
            }) as unknown as CyclotronJobInvocationResult

        const producedRows = async (results: CyclotronJobInvocationResult[]): Promise<Record<string, any>[]> => {
            const produce = jest.fn().mockResolvedValue(undefined)
            const service = new EmailStatusService({ produce } as unknown as IngestionOutputs<EmailStatusOutput>, {
                EMAIL_STATUS_ENABLED: true,
            })
            service.queueInvocationResults(results)
            await service.flush()
            return produce.mock.calls.map(([, message]) => parseJSON(message.value.toString()))
        }

        it.each([
            [
                'records an errored transactional run as failed',
                TRANSACTIONAL_EMAIL_EVENT,
                { error: 'Template not found' },
                'hog_error',
            ],
            [
                'records a transactional run that timed out as failed',
                TRANSACTIONAL_EMAIL_EVENT,
                { error: new Error('Execution timed out') },
                'timeout',
            ],
            [
                'records a canceled transactional run as failed',
                TRANSACTIONAL_EMAIL_EVENT,
                { canceled: true },
                'canceled',
            ],
            ['records nothing for a transactional run that finished', TRANSACTIONAL_EMAIL_EVENT, {}, null],
            [
                'records nothing for a transactional run that is still in flight',
                TRANSACTIONAL_EMAIL_EVENT,
                { finished: false },
                null,
            ],
            ['records nothing for an errored workflow run', '$pageview', { error: 'Template not found' }, null],
            ['records nothing for a canceled workflow run', '$pageview', { canceled: true }, null],
        ])('%s', async (_desc, triggerEvent, outcome, reason) => {
            const rows = await producedRows([runResult(triggerEvent, outcome)])

            expect(rows).toEqual(
                reason ? [expect.objectContaining({ team_id: 2, message_id: messageId, status: 'failed', reason })] : []
            )
        })

        it('dates the failed row of a keyed run by its trigger event', async () => {
            const rows = await producedRows([
                runResult(TRANSACTIONAL_EMAIL_EVENT, { error: 'Template not found' }, keyedMessageId),
            ])

            expect(rows).toEqual([
                expect.objectContaining({ message_id: keyedMessageId, created_at: '2026-01-02 03:09:00.250000' }),
            ])
        })

        it.each([
            ['a sent email as sent', 'sent', undefined],
            // The transactional workflow aborts on a failed step, so a rejected send also fails its run.
            ['the reason of a send the provider rejected', 'failed', 'provider_error'],
        ] as const)('keeps %s when its run fails afterwards', async (_desc, status, reason) => {
            const step = buildEmailStatusRow({
                teamId: 2,
                messageId,
                status,
                reason,
                statusAt: new Date(createdAt + 1_000),
            })
            // The run fails after the step, so its row carries a later time.
            const [failed] = await producedRows([runResult(TRANSACTIONAL_EMAIL_EVENT, { error: 'Template not found' })])

            const latest = [step, failed].reduce((a, b) => (BigInt(b.version) > BigInt(a.version) ? b : a))
            expect(failed.status_at > step.status_at).toBe(true)
            expect(latest).toEqual(step)
        })
    })

    it.each([
        ['no creation time', undefined],
        ['an invalid creation time', new Date(NaN)],
    ])('drops and counts a row of a keyed message that carries %s', async (_desc, messageCreatedAt) => {
        const kafka = createRecordingIngestionOutputs([EMAIL_STATUS_OUTPUT])
        const service = new EmailStatusService(kafka.outputs, { EMAIL_STATUS_ENABLED: true })
        const before = await failedWrites('queued')

        service.queue({ teamId: 2, messageId: keyedMessageId, status: 'queued', messageCreatedAt })
        await service.flush()

        expect(kafka.produced(EMAIL_STATUS_OUTPUT)).toEqual([])
        expect(await failedWrites('queued')).toBe(before + 1)
    })

    it.each([
        ['in the far future', new Date(Date.UTC(2200, 0, 1))],
        ['more than an hour ahead of the clock', new Date(now + 2 * 60 * 60 * 1000)],
        ['older than the status tables keep', new Date(now - 32 * 24 * 60 * 60 * 1000)],
    ])('drops and counts a row of a keyed message whose carried time is %s', async (_desc, messageCreatedAt) => {
        const kafka = createRecordingIngestionOutputs([EMAIL_STATUS_OUTPUT])
        const service = new EmailStatusService(kafka.outputs, { EMAIL_STATUS_ENABLED: true })
        const before = await failedWrites('delivered')

        service.queue({ teamId: 2, messageId: keyedMessageId, status: 'delivered', messageCreatedAt })
        await service.flush()

        expect(kafka.produced(EMAIL_STATUS_OUTPUT)).toEqual([])
        expect(await failedWrites('delivered')).toBe(before + 1)
    })

    it('writes both rows of a refused send in one message at one moment', async () => {
        const PinnedDate = Date
        let clock = now
        global.Date = class extends PinnedDate {
            constructor(...args: ConstructorParameters<DateConstructor> | []) {
                if (args.length === 0) {
                    clock += 1
                    super(clock)
                } else {
                    super(...(args as ConstructorParameters<DateConstructor>))
                }
            }
        } as DateConstructor
        const kafka = createRecordingIngestionOutputs([EMAIL_STATUS_OUTPUT])
        const service = new EmailStatusService(kafka.outputs, { EMAIL_STATUS_ENABLED: true })

        try {
            service.queueRefusedSend({
                teamId: 2,
                messageId,
                recipient: 'refused@example.com',
                functionId: 'flow-1',
                reason: 'transactional_email_paused',
                messageCreatedAt: undefined,
                capped: true,
            })
        } finally {
            global.Date = PinnedDate
        }
        await service.flush()

        expect(kafka.messages(EMAIL_STATUS_OUTPUT)).toHaveLength(1)
        expect(kafka.produced(EMAIL_STATUS_OUTPUT).map((row) => [row.status, row.status_at])).toEqual([
            ['failed', '2026-01-02 04:00:00.001000'],
            ['queued', '2026-01-02 04:00:00.001000'],
        ])
    })

    it.each([
        ['Kafka acknowledges', true],
        ['Kafka rejects', false],
    ])(
        'drops and counts a refused send while the refused sends in flight are at their cap, and takes refusals again once %s the held write',
        async (_desc, acknowledged) => {
            const recipientsProduced: string[] = []
            const settleWrites: (() => void)[] = []
            const produce = (_output: string, message: { value: Buffer }): Promise<void> => {
                recipientsProduced.push(parseJSON(message.value.toString().split('\n')[0]).recipient)
                return new Promise<void>((resolve, reject) =>
                    settleWrites.push(acknowledged ? resolve : () => reject(new Error('broker down')))
                )
            }
            const service = new EmailStatusService(
                { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
                { EMAIL_STATUS_ENABLED: true },
                0,
                1
            )
            const refuse = (recipient: string): string =>
                service.queueRefusedSend({
                    teamId: 2,
                    messageId: new UUIDT().toString(),
                    recipient,
                    functionId: 'flow-1',
                    reason: 'transactional_email_paused',
                    messageCreatedAt: undefined,
                    capped: true,
                })
            const failedBefore = await failedWrites('failed')
            const queuedBefore = await failedWrites('queued')

            refuse('first@example.com')
            refuse('second@example.com')
            await service.flush()

            expect(recipientsProduced).toEqual(['first@example.com'])

            refuse('while-held@example.com')
            await service.flush()

            expect(recipientsProduced).toEqual(['first@example.com'])
            expect([await failedWrites('failed'), await failedWrites('queued')]).toEqual([
                failedBefore + 2,
                queuedBefore + 2,
            ])

            settleWrites[0]()
            await new Promise((resolve) => setImmediate(resolve))
            refuse('third@example.com')
            await service.flush()

            expect(recipientsProduced).toEqual(['first@example.com', 'third@example.com'])
        }
    )

    it("writes another project's refused send while two projects hold their share of the refused sends in flight, until projects fill the cap, and writes a refusal the log listed before the cap even then", async () => {
        const recipientsProduced: string[] = []
        const produce = (_output: string, message: { value: Buffer }): Promise<void> => {
            recipientsProduced.push(parseJSON(message.value.toString().split('\n')[0]).recipient)
            return new Promise<void>(() => {})
        }
        const service = new EmailStatusService(
            { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
            { EMAIL_STATUS_ENABLED: true },
            0,
            20
        )
        const refuse = (teamId: number, n: number, reason: RefusedSendReason, capped: boolean): void => {
            service.queueRefusedSend({
                teamId,
                messageId: new UUIDT().toString(),
                recipient: `t${teamId}-${n}@example.com`,
                functionId: 'flow-1',
                reason,
                messageCreatedAt: undefined,
                capped,
            })
        }
        const fill = (teamId: number, count: number): void => {
            for (let n = 1; n <= count; n++) {
                refuse(teamId, n, 'transactional_email_paused', true)
            }
        }

        fill(2, 3)
        fill(3, 3)
        for (let teamId = 4; teamId <= 11; teamId++) {
            fill(teamId, 2)
        }
        fill(12, 1)
        refuse(12, 2, 'recipient_suppressed', false)
        await service.flush()

        expect(recipientsProduced).toEqual([
            ...[2, 3, 4, 5, 6, 7, 8, 9, 10, 11].flatMap((teamId) => [
                `t${teamId}-1@example.com`,
                `t${teamId}-2@example.com`,
            ]),
            't12-2@example.com',
        ])
    })

    it('writes a row of a keyed message whose carried time is inside the window with that exact created_at', async () => {
        const kafka = createRecordingIngestionOutputs([EMAIL_STATUS_OUTPUT])
        const service = new EmailStatusService(kafka.outputs, { EMAIL_STATUS_ENABLED: true })

        service.queue({ teamId: 2, messageId: keyedMessageId, status: 'delivered', messageCreatedAt: triggerTime })
        await service.flush()

        expect(kafka.produced(EMAIL_STATUS_OUTPUT)).toEqual([
            expect.objectContaining({ message_id: keyedMessageId, created_at: '2026-01-02 03:09:00.250000' }),
        ])
    })

    it.each([
        ['a transactional email', TRANSACTIONAL_EMAIL_EVENT, messageId, '2026-01-02 03:04:05.678000'],
        ['a keyed transactional email', TRANSACTIONAL_EMAIL_EVENT, keyedMessageId, '2026-01-02 03:09:00.250000'],
        ['a workflow run', '$pageview', messageId, null],
    ])('records %s whose workflow is gone at dequeue as failed', async (_desc, triggerEvent, id, expectedCreatedAt) => {
        const produce = jest.fn().mockResolvedValue(undefined)
        const service = new EmailStatusService({ produce } as unknown as IngestionOutputs<EmailStatusOutput>, {
            EMAIL_STATUS_ENABLED: true,
        })

        service.queueUnavailableRun({
            id,
            teamId: 2,
            state: { event: { event: triggerEvent, timestamp: triggerTime.toISOString() } },
        } as unknown as CyclotronJobInvocation)
        await service.flush()

        expect(produce.mock.calls.map(([, message]) => parseJSON(message.value.toString()))).toEqual(
            expectedCreatedAt
                ? [
                      expect.objectContaining({
                          status: 'failed',
                          reason: 'workflow_unavailable',
                          created_at: expectedCreatedAt,
                      }),
                  ]
                : []
        )
    })

    it('returns from a flush whose produce stalls once the wait runs out', async () => {
        const produce = jest.fn(() => new Promise<void>(() => {}))
        const service = new EmailStatusService(
            { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
            { EMAIL_STATUS_ENABLED: true },
            10
        )

        service.queue({ teamId: 2, messageId, status: 'sent' })

        await expect(service.flush()).resolves.toBeUndefined()
        expect(produce).toHaveBeenCalledTimes(1)
    })

    it('drains in-flight timed-out produces and remaining queued rows in stop()', async () => {
        jest.useFakeTimers()
        try {
            const firstProduce = Promise.withResolvers<void>()
            const secondProduce = Promise.withResolvers<void>()
            const ackedRows: EmailStatusRow[] = []
            let calls = 0
            const produce = jest.fn(async (_output, message: { value: Buffer }) => {
                const call = ++calls
                const rows = message.value
                    .toString()
                    .split('\n')
                    .map((line) => parseJSON(line) as EmailStatusRow)
                await (call === 1 ? firstProduce.promise : secondProduce.promise)
                ackedRows.push(...rows)
            })
            const service = new EmailStatusService(
                { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
                { EMAIL_STATUS_ENABLED: true },
                1_000,
                5_000,
                10_000
            )
            const secondMessageId = new UUIDT().toString()

            service.queue({ teamId: 2, messageId, status: 'sent' })
            const flushPromise = service.flush()
            await jest.advanceTimersByTimeAsync(1_000)
            await flushPromise

            service.queue({ teamId: 2, messageId: secondMessageId, status: 'queued' })

            let stopped = false
            const stopPromise = service.stop().then(() => {
                stopped = true
            })

            await jest.advanceTimersByTimeAsync(0)
            expect(stopped).toBe(false)

            secondProduce.resolve()
            await jest.advanceTimersByTimeAsync(0)
            expect(stopped).toBe(false)
            expect(ackedRows).toEqual([expect.objectContaining({ message_id: secondMessageId, status: 'queued' })])

            firstProduce.resolve()
            await stopPromise
            expect(stopped).toBe(true)
            expect(ackedRows).toEqual([
                expect.objectContaining({ message_id: secondMessageId, status: 'queued' }),
                expect.objectContaining({ message_id: messageId, status: 'sent' }),
            ])
        } finally {
            jest.useRealTimers()
        }
    })

    it('bounds stop() when an in-flight produce never acknowledges', async () => {
        jest.useFakeTimers()
        try {
            const stalledProduce = Promise.withResolvers<void>()
            const produce = jest.fn(() => stalledProduce.promise)
            const service = new EmailStatusService(
                { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
                { EMAIL_STATUS_ENABLED: true },
                1_000,
                5_000,
                3_000
            )

            service.queue({ teamId: 2, messageId, status: 'sent' })
            const flushPromise = service.flush()
            await jest.advanceTimersByTimeAsync(1_000)
            await flushPromise

            let stopped = false
            const stopPromise = service.stop().then(() => {
                stopped = true
            })

            await jest.advanceTimersByTimeAsync(2_999)
            expect(stopped).toBe(false)

            await jest.advanceTimersByTimeAsync(1)
            expect(stopped).toBe(true)
            await stopPromise
            stalledProduce.resolve()
        } finally {
            jest.useRealTimers()
        }
    })

    it.each([
        ['the produce fails', messageId, () => Promise.reject(new Error('broker down'))],
        ['the message id is not a UUID', 'not-a-uuid', () => Promise.resolve()],
    ])('drops and counts a row when %s, and still writes the others', async (_desc, badMessageId, produceBad) => {
        const otherMessageId = new UUIDT().toString()
        const produce = jest.fn((_output, message: { key: Buffer }) =>
            message.key.toString() === badMessageId ? produceBad() : Promise.resolve()
        )
        const service = new EmailStatusService({ produce } as unknown as IngestionOutputs<EmailStatusOutput>, {
            EMAIL_STATUS_ENABLED: true,
        })
        const failedBefore = await failedWrites('delivered')

        service.queue({ teamId: 2, messageId: badMessageId, status: 'delivered' })
        service.queue({ teamId: 2, messageId: otherMessageId, status: 'delivered' })
        await expect(service.flush()).resolves.toBeUndefined()

        expect(await failedWrites('delivered')).toEqual(failedBefore + 1)
        expect(produce.mock.calls.map(([, message]) => message.key.toString())).toContain(otherMessageId)
    })
})
