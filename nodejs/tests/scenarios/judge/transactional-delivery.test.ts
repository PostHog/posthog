import { EMAIL_ACTION } from '../generator/traffic'
import type { TruthRecord } from '../provider-edge'
import type { IntakeAnswer, JournalEntry } from './judge'
import { MeasureEvidence, measure } from './measurements'

const FROM = Date.parse('2026-01-05T10:00:00.000Z')

const send = (
    unitId: string,
    offeredAtMs: number,
    answer: IntakeAnswer = { accepted: true },
    traffic: string | null = 'transactional_email',
    kind: JournalEntry['kind'] = 'transactional'
): JournalEntry => ({
    unitId,
    kind,
    ...(traffic === null ? {} : { traffic }),
    teamId: 7,
    offeredAt: FROM + offeredAtMs,
    answer,
    expect: { deliveries: [EMAIL_ACTION] },
})

const sesAttempt = (seq: number, unitId: string, atMs: number, status = 200): TruthRecord => ({
    seq,
    at: new Date(FROM + atMs).toISOString(),
    kind: 'ses.send',
    unitId,
    actionId: EMAIL_ACTION,
    status,
    detail: {},
})

const evidence = (partial: Partial<MeasureEvidence> = {}): MeasureEvidence => ({
    journal: [],
    truth: [],
    truthFrom: 0,
    unobserved: [],
    fetchRetries: 3,
    samples: [],
    missed: [],
    host: [],
    writer: [],
    queue: [],
    sampledFrom: FROM,
    drive: { startedAt: FROM, endedAt: FROM + 60_000 },
    steps: [],
    timeline: [],
    ...partial,
})

const LATENCY = [{ name: 'transactional_delivery_latency_ms', params: {} }]
const OUTCOMES = [{ name: 'transactional_delivery_outcomes', params: {} }]

describe('transactional delivery measurements', () => {
    it('isolates plain transactional latency from attachment and event traffic and counts every outcome', () => {
        const plainLatencies = Array.from({ length: 20 }, (_, i) => (i + 1) * 50)
        const journal = [
            ...plainLatencies.map((_, i) =>
                send(
                    `run-a-plain-${i + 1}`,
                    0,
                    i === 0
                        ? { accepted: true, retries: 2, retryStatuses: [503, 503], attemptsMs: [10, 12, 8] }
                        : { accepted: true }
                )
            ),
            send('run-a-attach-1', 0, { accepted: true }, 'transactional_email_attachment'),
            send('run-a-event-1', 0, { accepted: true }, 'event_email', 'event'),
            send('run-a-refused', 0, { accepted: false, status: 503, retries: 1, retryStatuses: [503] }),
            send('run-a-legacy', 0, { accepted: true }, null),
        ]
        const truth = [
            ...plainLatencies.map((ms, i) => sesAttempt(i + 1, `run-a-plain-${i + 1}`, ms)),
            sesAttempt(21, 'run-a-plain-1', 2500),
            sesAttempt(22, 'run-a-attach-1', 9000),
            sesAttempt(23, 'run-a-event-1', 8000),
            sesAttempt(24, 'run-a-legacy', 100),
            sesAttempt(25, 'run-earlier-1', 10),
            sesAttempt(26, 'run-earlier-1', 20),
        ]

        expect(measure(LATENCY, evidence({ journal, truth }))).toEqual([
            { name: 'transactional_delivery_latency_ms', key: 'p50', value: 500, unit: 'ms' },
            { name: 'transactional_delivery_latency_ms', key: 'p95', value: 950, unit: 'ms' },
            { name: 'transactional_delivery_latency_ms', key: 'max', value: 1000, unit: 'ms' },
        ])
        expect(measure(OUTCOMES, evidence({ journal, truth }))).toEqual([
            { name: 'transactional_delivery_outcomes', key: 'offered', value: 22, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'accepted', value: 21, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'retried', value: 2, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'intake_503', value: 4, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'refused', value: 1, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'delivered', value: 21, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'duplicates', value: 1, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'unknown', value: 0, unit: 'sends' },
            { name: 'transactional_delivery_outcomes', key: 'undelivered', value: 0, unit: 'sends' },
        ])
    })

    it('surfaces unknown and undelivered attempts explicitly and flags latency incomplete when any send is unresolved', () => {
        const journal = [
            send('run-a-1', 0),
            send('run-a-2', 0),
            send('run-a-unknown', 0),
            send('run-a-never-sent', 0),
            send('run-a-rejected', 0),
        ]
        const truth = [
            sesAttempt(1, 'run-a-1', 120),
            sesAttempt(2, 'run-a-2', 240),
            sesAttempt(3, 'run-a-unknown', 300, 0),
            sesAttempt(4, 'run-a-rejected', 350, 400),
        ]

        expect(measure(LATENCY, evidence({ journal, truth }))).toEqual([
            { name: 'transactional_delivery_latency_ms', key: 'p50', value: 120, unit: 'ms', incomplete: true },
            { name: 'transactional_delivery_latency_ms', key: 'p95', value: 240, unit: 'ms', incomplete: true },
            { name: 'transactional_delivery_latency_ms', key: 'max', value: 240, unit: 'ms', incomplete: true },
        ])
        expect(
            Object.fromEntries(measure(OUTCOMES, evidence({ journal, truth })).map(({ key, value }) => [key, value]))
        ).toEqual({
            offered: 5,
            accepted: 5,
            retried: 0,
            intake_503: 0,
            refused: 0,
            delivered: 2,
            duplicates: 0,
            unknown: 1,
            undelivered: 2,
        })
    })

    it('censors latency when accepted plain transactional sends have zero SES accepts', () => {
        const journal = [send('run-a-unknown', 0)]
        const truth = [sesAttempt(1, 'run-a-unknown', 300, 0)]

        expect(measure(LATENCY, evidence({ journal, truth }))).toEqual([
            {
                name: 'transactional_delivery_latency_ms',
                key: 'p50',
                value: null,
                censored: true,
                incomplete: true,
                unmeasured: 'no accepted plain transactional send reached SES',
                unit: 'ms',
            },
            {
                name: 'transactional_delivery_latency_ms',
                key: 'p95',
                value: null,
                censored: true,
                incomplete: true,
                unmeasured: 'no accepted plain transactional send reached SES',
                unit: 'ms',
            },
            {
                name: 'transactional_delivery_latency_ms',
                key: 'max',
                value: null,
                censored: true,
                incomplete: true,
                unmeasured: 'no accepted plain transactional send reached SES',
                unit: 'ms',
            },
        ])
    })

    it.each<[string, Partial<MeasureEvidence>]>([
        ['did not converge', { converged: false }],
        ['had unsettled truth', { unsettled: 'late send landed' }],
        ['was interrupted', { interrupted: true }],
    ])('marks latency and outcome rows incomplete when the run %s', (_, partial) => {
        const journal = [send('run-a-1', 0)]
        const truth = [sesAttempt(1, 'run-a-1', 100)]

        expect(
            measure([...LATENCY, ...OUTCOMES], evidence({ journal, truth, ...partial })).every((row) => row.incomplete)
        ).toBe(true)
    })

    it('leaves both measurements unmeasured when the truth could not be read', () => {
        const journal = [send('run-a-1', 0)]

        expect(measure([...LATENCY, ...OUTCOMES], evidence({ journal, unread: 'edge timed out' }))).toEqual([
            {
                name: 'transactional_delivery_latency_ms',
                value: null,
                censored: true,
                unmeasured: 'the truth could not be read (edge timed out)',
                unit: 'ms',
            },
            {
                name: 'transactional_delivery_outcomes',
                value: null,
                censored: true,
                unmeasured: 'the truth could not be read (edge timed out)',
                unit: 'sends',
            },
        ])
    })

    it('counts SES accepts on refused sends without adding them to accepted latency', () => {
        const journal = [
            send('run-a-ok', 0),
            send('run-a-refused-once', 0, { accepted: false, status: 503 }),
            send('run-a-refused-dup', 0, { accepted: false, status: 503 }),
        ]
        const truth = [
            sesAttempt(1, 'run-a-ok', 150),
            sesAttempt(2, 'run-a-refused-once', 5000),
            sesAttempt(3, 'run-a-refused-dup', 6000),
            sesAttempt(4, 'run-a-refused-dup', 7000),
        ]

        expect(measure(LATENCY, evidence({ journal, truth }))).toEqual([
            { name: 'transactional_delivery_latency_ms', key: 'p50', value: 150, unit: 'ms' },
            { name: 'transactional_delivery_latency_ms', key: 'p95', value: 150, unit: 'ms' },
            { name: 'transactional_delivery_latency_ms', key: 'max', value: 150, unit: 'ms' },
        ])
        expect(
            Object.fromEntries(measure(OUTCOMES, evidence({ journal, truth })).map(({ key, value }) => [key, value]))
        ).toEqual({
            offered: 3,
            accepted: 1,
            retried: 0,
            intake_503: 2,
            refused: 2,
            delivered: 3,
            duplicates: 1,
            unknown: 0,
            undelivered: 0,
        })
    })

    it('censors latency when no plain transactional send was accepted and marks historical 503 counts incomplete without retryStatuses', () => {
        const journal = [send('run-a-legacy-retried', 0, { accepted: false, status: 500, retries: 2 }, null)]

        expect(measure(LATENCY, evidence({ journal, truth: [] }))).toEqual([
            {
                name: 'transactional_delivery_latency_ms',
                key: 'p50',
                value: null,
                censored: true,
                unmeasured: 'no accepted plain transactional sends',
                unit: 'ms',
            },
            {
                name: 'transactional_delivery_latency_ms',
                key: 'p95',
                value: null,
                censored: true,
                unmeasured: 'no accepted plain transactional sends',
                unit: 'ms',
            },
            {
                name: 'transactional_delivery_latency_ms',
                key: 'max',
                value: null,
                censored: true,
                unmeasured: 'no accepted plain transactional sends',
                unit: 'ms',
            },
        ])
        const outcomes = measure(OUTCOMES, evidence({ journal, truth: [] }))
        expect(outcomes.find((row) => row.key === 'intake_503')).toEqual({
            name: 'transactional_delivery_outcomes',
            key: 'intake_503',
            value: 0,
            unit: 'sends',
            incomplete: true,
        })
        expect(outcomes.find((row) => row.key === 'retried')).toEqual({
            name: 'transactional_delivery_outcomes',
            key: 'retried',
            value: 1,
            unit: 'sends',
        })
    })
})
