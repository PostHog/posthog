import { Message } from 'node-rdkafka'

import { parseJSON } from '~/common/utils/json-parse'
import { RecordingIngestionOutputs, createRecordingIngestionOutputs } from '~/tests/helpers/recording-ingestion-outputs'

import { CdpOutputs } from '../../cdp-services'
import { CDP_EVENTS_DLQ_OUTPUT, CDP_INTAKE_DLQ_OUTPUT } from '../../outputs/outputs'
import { DeadLetterStep, HogFunctionInvocationGlobals, InvocationBuildFailure } from '../../types'
import { CdpDeadLetterService, CdpDeadLetterServiceOptions } from './cdp-dead-letter.service'

describe('CdpDeadLetterService', () => {
    let produce: jest.Mock
    let outputs: CdpOutputs
    let messagesByGlobals: Map<HogFunctionInvocationGlobals, Message>
    let recording: RecordingIngestionOutputs<typeof CDP_EVENTS_DLQ_OUTPUT | typeof CDP_INTAKE_DLQ_OUTPUT>

    const message = (uuid: string, offset = 10): Message =>
        ({
            value: Buffer.from(JSON.stringify({ uuid })),
            key: Buffer.from(uuid),
            topic: 'clickhouse_events_json',
            partition: 3,
            offset,
            size: 0,
            headers: [{ token: Buffer.from('phc_abc') }],
        }) as unknown as Message

    const globalsFor = (teamId: number, uuid: string): HogFunctionInvocationGlobals =>
        ({ project: { id: teamId }, event: { uuid } }) as HogFunctionInvocationGlobals

    const defaultGlobals = globalsFor(2, 'event-1')

    const failure = (overrides: Partial<InvocationBuildFailure> = {}): InvocationBuildFailure => ({
        sourceId: 'fn-1',
        sourceKind: 'hog_function',
        step: 'inputs',
        error: 'Invalid arguments',
        ...overrides,
    })

    const batchOf = (size: number): Message[] =>
        Array.from({ length: size }, (_, offset) => message(`event-${offset}`, offset))

    const recordFailure = (service: CdpDeadLetterService, step: DeadLetterStep, source: Message): void => {
        if (step === 'parse' || step === 'lookup') {
            service.recordMessageFailure(source, { step, error: 'boom' })
            return
        }
        const globals = globalsFor(2, `event-${source.offset}`)
        messagesByGlobals.set(globals, source)
        if (step === 'process') {
            service.recordProcessFailure(globals, new Error('boom'), 'hog_function')
        } else {
            service.recordBuildFailures(globals, [failure({ step })])
        }
    }

    const createService = (enabled = true): CdpDeadLetterService =>
        new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: enabled, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            {
                outputs,
                output: CDP_EVENTS_DLQ_OUTPUT,
                consumerGroup: 'cdp-processed-events-consumer',
                resolveMessage: (globals) => messagesByGlobals.get(globals),
            }
        )

    const intakeOptions = (): CdpDeadLetterServiceOptions => ({
        outputs,
        output: CDP_INTAKE_DLQ_OUTPUT,
        consumerGroup: 'cdp-intake-transactional-email-consumer',
        parseFailuresStallBatch: true,
    })

    beforeEach(() => {
        recording = createRecordingIngestionOutputs([CDP_EVENTS_DLQ_OUTPUT, CDP_INTAKE_DLQ_OUTPUT])
        produce = jest.spyOn(recording.outputs, 'produce') as unknown as jest.Mock
        outputs = recording.outputs as unknown as CdpOutputs
        messagesByGlobals = new Map()
        messagesByGlobals.set(defaultGlobals, message('event-1'))
    })

    it('parks the original bytes with the source position and the failed function', async () => {
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [failure()])

        await service.produceForBatch([message('event-1')])

        expect(produce).toHaveBeenCalledTimes(1)
        expect(produce).toHaveBeenCalledWith(CDP_EVENTS_DLQ_OUTPUT, {
            value: Buffer.from(JSON.stringify({ uuid: 'event-1' })),
            key: Buffer.from('event-1'),
            headers: {
                token: 'phc_abc',
                dlq_step: 'inputs',
                dlq_reason: 'Invalid arguments',
                dlq_class: '',
                dlq_timestamp: expect.any(String),
                dlq_topic: 'clickhouse_events_json',
                dlq_partition: '3',
                dlq_offset: '10',
                dlq_consumer_group: 'cdp-processed-events-consumer',
                dlq_team_id: '2',
                dlq_hog_function_ids: 'fn-1',
                dlq_hog_flow_ids: '',
                dlq_kinds: 'hog_function',
            },
        })
    })

    it('parks only the failures we can fix, and says which class parked them', async () => {
        // The owner's classes would fill the queue with events no rebuild can change.
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [
            failure({ sourceId: 'ours', errorClass: 'drift' }),
            failure({ sourceId: 'theirs', errorClass: 'data' }),
            failure({ sourceId: 'timed-out', errorClass: 'limit' }),
            failure({ sourceId: 'unstamped', errorClass: 'legacy' }),
        ])

        await service.produceForBatch([message('event-1')])

        expect(produce).toHaveBeenCalledTimes(1)
        expect(produce).toHaveBeenCalledWith(
            CDP_EVENTS_DLQ_OUTPUT,
            expect.objectContaining({
                headers: expect.objectContaining({ dlq_hog_function_ids: 'ours', dlq_class: 'drift' }),
            })
        )
    })

    it('parks nothing when every failure belongs to the owner', async () => {
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [failure({ errorClass: 'data' }), failure({ errorClass: 'limit' })])

        await service.produceForBatch([message('event-1')])

        expect(produce).not.toHaveBeenCalled()
    })

    it('writes one record per event and step, naming every source that failed at that step', async () => {
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [
            failure({ sourceId: 'fn-1' }),
            failure({ sourceId: 'fn-2' }),
            failure({ sourceId: 'flow-1', sourceKind: 'hog_flow' }),
            failure({ sourceId: 'fn-3', step: 'filter' }),
        ])

        await service.produceForBatch([message('event-1')])

        expect(produce).toHaveBeenCalledTimes(2)
        const byStep = Object.fromEntries(produce.mock.calls.map(([, m]) => [m.headers.dlq_step, m.headers]))
        expect(byStep.inputs).toMatchObject({ dlq_hog_function_ids: 'fn-1,fn-2', dlq_hog_flow_ids: 'flow-1' })
        expect(byStep.filter).toMatchObject({ dlq_hog_function_ids: 'fn-3', dlq_hog_flow_ids: '' })
    })

    it('parks a message that could not be parsed, naming no function', async () => {
        const service = createService()
        service.recordMessageFailure(message('event-1'), {
            step: 'parse',
            error: 'Unexpected end of JSON input',
        })

        await service.produceForBatch([])

        expect(produce).toHaveBeenCalledTimes(1)
        expect(produce.mock.calls[0][1].headers).toMatchObject({
            dlq_step: 'parse',
            dlq_reason: 'Unexpected end of JSON input',
            // No team and no functions: a replay rebuilds everything the team has, because nothing
            // was built the first time.
            dlq_team_id: '',
            dlq_hog_function_ids: '',
            dlq_hog_flow_ids: '',
        })
    })

    it('parks an intake message on its own topic with a fixed reason code, without an event lookup', async () => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            intakeOptions()
        )
        service.recordMessageFailure(message('run-1'), { step: 'parse', error: 'schema_invalid' })

        await service.produceForBatch(batchOf(40))

        expect(produce).toHaveBeenCalledWith(CDP_INTAKE_DLQ_OUTPUT, {
            value: Buffer.from(JSON.stringify({ uuid: 'run-1' })),
            key: Buffer.from('run-1'),
            headers: expect.objectContaining({
                token: 'phc_abc',
                dlq_step: 'parse',
                dlq_reason: 'schema_invalid',
                dlq_topic: 'clickhouse_events_json',
                dlq_partition: '3',
                dlq_offset: '10',
                dlq_consumer_group: 'cdp-intake-transactional-email-consumer',
            }),
        })
    })

    it('fails the batch instead of parking it when most of an intake batch cannot parse', async () => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            intakeOptions()
        )
        const messages = batchOf(4)
        messages.slice(0, 3).forEach((source) => recordFailure(service, 'parse', source))

        await expect(service.produceForBatch(messages)).rejects.toThrow(
            'Refusing to dead-letter 3 of 4 messages (0 process, 0 lookup, 3 parse)'
        )
        expect(produce).not.toHaveBeenCalled()
    })

    type IntakeBatch = { size: number; unparseable: number; at?: 'start' | 'end'; topic?: string }

    const repeat = (times: number, batch: IntakeBatch): IntakeBatch[] => Array.from({ length: times }, () => batch)

    const unparseableRuns = (batches: IntakeBatch[]): { messages: Message[]; failing: Message[] }[] => {
        let offset = 0
        return batches.map(({ size, unparseable, at = 'start', topic = 'cdp_intake_transactional_email' }) => {
            const messages = Array.from({ length: size }, () => {
                offset += 1
                return { ...message(`run-${offset}`, offset), topic }
            })
            return {
                messages,
                failing: at === 'start' ? messages.slice(0, unparseable) : messages.slice(size - unparseable),
            }
        })
    }

    const produceIntakeBatch = (
        service: CdpDeadLetterService,
        { messages, failing }: { messages: Message[]; failing: Message[] }
    ) => {
        failing.forEach((source) => recordFailure(service, 'parse', source))
        return service.produceForBatch(messages)
    }

    const on = (topic: string, from: number, size: number): Message[] =>
        Array.from({ length: size }, (_, index) => ({ ...message(`${topic}-${from + index}`, from + index), topic }))

    const parkedRuns = (output: typeof CDP_EVENTS_DLQ_OUTPUT | typeof CDP_INTAKE_DLQ_OUTPUT): string[] =>
        recording.produced(output).map((record) => record.uuid)

    const runIds = (messages: Message[]): string[] => messages.map((source) => parseJSON(source.value!.toString()).uuid)

    it.each<{ name: string; batches: IntakeBatch[]; error: string; ratio?: number }>([
        {
            name: 'three batches of one in a row',
            batches: repeat(3, { size: 1, unparseable: 1 }),
            error: 'Refusing to dead-letter 1 of 1 messages and 3 of the last 3 (0 process, 0 lookup, 1 parse)',
        },
        {
            name: 'three batches of one after a full window of healthy messages',
            batches: [{ size: 30, unparseable: 0 }, ...repeat(3, { size: 1, unparseable: 1 })],
            error: 'Refusing to dead-letter 1 of 1 messages and 3 of the last 30 (0 process, 0 lookup, 1 parse)',
        },
        {
            name: 'small batches that each stay under the floor',
            batches: [
                { size: 10, unparseable: 1 },
                { size: 10, unparseable: 1 },
                { size: 5, unparseable: 2 },
            ],
            error: 'Refusing to dead-letter 2 of 5 messages and 4 of the last 25 (0 process, 0 lookup, 2 parse)',
        },
        {
            name: 'a long batch that ends in them and the batch of one after it',
            batches: [
                { size: 40, unparseable: 4, at: 'end' },
                { size: 1, unparseable: 1 },
            ],
            error: 'Refusing to dead-letter 1 of 1 messages and 5 of the last 30 (0 process, 0 lookup, 1 parse)',
        },
        {
            name: 'batches of one with healthy dead-letter replays between them',
            batches: [
                { size: 1, unparseable: 1 },
                { size: 30, unparseable: 0, topic: 'cdp_intake_dlq' },
                ...repeat(2, { size: 1, unparseable: 1 }),
            ],
            error: 'Refusing to dead-letter 1 of 1 messages and 3 of the last 3 (0 process, 0 lookup, 1 parse)',
        },
        {
            name: 'batches of one that reach a ratio a float product would overshoot',
            batches: [{ size: 18, unparseable: 0 }, ...repeat(7, { size: 1, unparseable: 1 })],
            error: 'Refusing to dead-letter 1 of 1 messages and 7 of the last 25 (0 process, 0 lookup, 1 parse)',
            ratio: 0.28,
        },
    ])('fails the batch when intake messages cannot parse across $name', async ({ batches, error, ratio = 0.1 }) => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: ratio },
            intakeOptions()
        )
        const runs = unparseableRuns(batches)
        const last = runs.pop()!
        for (const run of runs) {
            await produceIntakeBatch(service, run)
        }

        await expect(produceIntakeBatch(service, last)).rejects.toThrow(error)
        const parked = runIds(runs.flatMap(({ failing }) => failing))
        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual(parked)
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual([])
    })

    it.each<{ name: string; batches: IntakeBatch[]; ratio?: number }>([
        {
            name: 'once the earlier failures age out behind healthy batches of one',
            batches: [
                ...repeat(2, { size: 1, unparseable: 1 }),
                ...repeat(28, { size: 1, unparseable: 0 }),
                { size: 1, unparseable: 1 },
            ],
        },
        {
            name: 'in a batch of thirty, which the window leaves to the batch check',
            batches: [{ size: 30, unparseable: 3, at: 'end' }],
        },
        {
            name: 'after a long batch whose failures are older than the last thirty messages',
            batches: [
                { size: 40, unparseable: 4 },
                { size: 1, unparseable: 1 },
            ],
        },
        {
            name: 'in batches of one when the ratio lets every message fail',
            batches: repeat(4, { size: 1, unparseable: 1 }),
            ratio: 1,
        },
    ])('parks unparseable intake messages $name', async ({ batches, ratio = 0.1 }) => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: ratio },
            intakeOptions()
        )
        const runs = unparseableRuns(batches)

        for (const run of runs) {
            await produceIntakeBatch(service, run)
        }

        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual(runIds(runs.flatMap(({ failing }) => failing)))
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual([])
    })

    it('parks an event that threw outside the handled failures', async () => {
        const service = createService()
        service.recordProcessFailure(defaultGlobals, new Error('Cannot read properties of undefined'), 'hog_function')

        await service.produceForBatch([message('event-1')])

        expect(produce.mock.calls[0][1].headers).toMatchObject({
            dlq_step: 'process',
            dlq_team_id: '2',
            dlq_hog_function_ids: '',
        })
    })

    it.each<{ name: string; steps: DeadLetterStep[]; counts: string }>([
        { name: 'throws unexpectedly', steps: ['process', 'process', 'process'], counts: '3 process, 0 lookup' },
        { name: 'fails its lookups', steps: ['lookup', 'lookup', 'lookup'], counts: '0 process, 3 lookup' },
        { name: 'throws or fails its lookups', steps: ['process', 'lookup', 'lookup'], counts: '1 process, 2 lookup' },
    ])('fails the batch instead of parking it when most of it $name', async ({ steps, counts }) => {
        const service = createService()
        const messages = batchOf(4)
        steps.forEach((step, index) => recordFailure(service, step, messages[index]))

        await expect(service.produceForBatch(messages)).rejects.toThrow(
            `Refusing to dead-letter 3 of 4 messages (${counts})`
        )
        expect(produce).not.toHaveBeenCalled()
    })

    it.each<{ name: string; step: DeadLetterStep; failing: number; batchSize: number }>([
        // A ratio says nothing about one message. Breaking here would stall the partition on the
        // very event this path exists to park.
        { name: 'a lone unexpected failure in a batch of one', step: 'process', failing: 1, batchSize: 1 },
        // Three meets the floor, but three of forty is under the ratio.
        { name: 'three lookup failures in a batch of forty', step: 'lookup', failing: 3, batchSize: 40 },
    ])('parks $name rather than breaking', async ({ step, failing, batchSize }) => {
        const service = createService()
        const messages = batchOf(batchSize)
        messages.slice(0, failing).forEach((source) => recordFailure(service, step, source))

        await service.produceForBatch(messages)

        expect(produce).toHaveBeenCalledTimes(failing)
    })

    it("ages out a topic's failures behind a batch that also carries another topic", async () => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            intakeOptions()
        )
        const [first, second, healthy, third] = [
            on('a', 0, 1),
            on('a', 1, 1),
            [...on('a', 2, 30), ...on('b', 0, 30)],
            on('a', 32, 1),
        ]

        for (const [messages, failing] of [
            [first, first],
            [second, second],
            [healthy, []],
            [third, third],
        ]) {
            await produceIntakeBatch(service, { messages, failing })
        }

        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual(['a-0', 'a-1', 'a-32'])
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual([])
    })

    it('fails a fetch whose failing topic comes after a healthy one', async () => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            intakeOptions()
        )
        const [first, second, mixed] = [on('b', 0, 1), on('b', 1, 1), [...on('a', 0, 1), ...on('b', 2, 1)]]
        await produceIntakeBatch(service, { messages: first, failing: first })
        await produceIntakeBatch(service, { messages: second, failing: second })

        await expect(produceIntakeBatch(service, { messages: mixed, failing: mixed.slice(-1) })).rejects.toThrow(
            'Refusing to dead-letter 1 of 2 messages and 3 of the last 3 (0 process, 0 lookup, 1 parse)'
        )
        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual(['b-0', 'b-1'])
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual([])
    })

    it('parks a failure on one topic after a long batch that ended in failures on another', async () => {
        const service = new CdpDeadLetterService(
            { CDP_DLQ_ENABLED: true, CDP_DLQ_BATCH_FAIL_RATIO: 0.1 },
            intakeOptions()
        )
        const [long, mixed] = [on('a', 0, 40), [...on('a', 40, 1), ...on('b', 0, 1)]]

        await produceIntakeBatch(service, { messages: long, failing: long.slice(-3) })
        await produceIntakeBatch(service, { messages: mixed, failing: mixed.slice(-1) })

        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual(['a-37', 'a-38', 'a-39', 'b-0'])
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual([])
    })

    it('parks a failure the owner caused after a long batch that ended in unexpected ones', async () => {
        const service = createService()
        const [long, single] = [batchOf(40), [message('event-40', 40)]]
        long.slice(-3).forEach((source) => recordFailure(service, 'process', source))
        await service.produceForBatch(long)

        recordFailure(service, 'inputs', single[0])
        await service.produceForBatch(single)

        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual(['event-37', 'event-38', 'event-39', 'event-40'])
        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual([])
    })

    it('fails a small batch when the events that threw at the end of the batch before count toward the ratio', async () => {
        const service = createService()
        const [long, single] = [batchOf(40), [message('event-40', 40)]]
        long.slice(-2).forEach((source) => recordFailure(service, 'process', source))
        await service.produceForBatch(long)

        recordFailure(service, 'lookup', single[0])

        await expect(service.produceForBatch(single)).rejects.toThrow(
            'Refusing to dead-letter 1 of 1 messages and 3 of the last 30 (0 process, 1 lookup)'
        )
        expect(parkedRuns(CDP_EVENTS_DLQ_OUTPUT)).toEqual(['event-38', 'event-39'])
        expect(parkedRuns(CDP_INTAKE_DLQ_OUTPUT)).toEqual([])
    })

    it('counts events, not failures, when two pipelines both throw on the same event', async () => {
        // The function and flow pipelines each record against one event, so counting entries let
        // two bad events reach the floor of three and stall a partition early.
        const service = createService()
        const messages = [message('event-1', 10), message('event-2', 11)]
        const second = globalsFor(2, 'event-2')
        messagesByGlobals.set(second, messages[1])
        for (const globals of [defaultGlobals, second]) {
            service.recordProcessFailure(globals, new Error('from the function pipeline'), 'hog_function')
            service.recordProcessFailure(globals, new Error('from the flow pipeline'), 'hog_function')
        }

        await service.produceForBatch(messages)

        expect(produce).toHaveBeenCalledTimes(2)
    })

    it('fails the batch when most of it throws on messages that never became events', async () => {
        const service = createService()
        const messages = batchOf(4)
        messages
            .slice(0, 3)
            .forEach((source) => service.recordMessageFailure(source, { step: 'process', error: 'boom' }))

        await expect(service.produceForBatch(messages)).rejects.toThrow('Refusing to dead-letter 3 of 4 messages')
        expect(produce).not.toHaveBeenCalled()
    })

    it('reports that a disabled queue retained nothing, so a caller can let the error through', () => {
        const service = createService(false)

        expect(service.recordProcessFailure(defaultGlobals, new Error('boom'), 'hog_function')).toBe(false)
    })

    it.each<{ name: string; steps: DeadLetterStep[] }>([
        // One broken builtin legitimately breaks every function in a batch. Those records are
        // exactly what the replay needs, so the ratio must not apply to them.
        { name: 'filter and input failures', steps: ['filter', 'inputs', 'inputs'] },
        { name: 'parse failures', steps: ['parse', 'parse', 'parse'] },
    ])('still parks a whole batch of $name', async ({ steps }) => {
        // Sized to clear the breaker on every axis: three events is the floor, and three of four
        // messages is past the ratio. Counting these would fail the batch here.
        const service = createService()
        const messages = batchOf(4)
        steps.forEach((step, index) => recordFailure(service, step, messages[index]))

        await service.produceForBatch(messages)

        expect(produce).toHaveBeenCalledTimes(3)
    })

    it('gives each team its own record when two events collide on the same client-supplied ID', async () => {
        // Event IDs come from the client, so two teams can send the same one on a topic that
        // carries every team. Nothing here keys on the ID, so there is nothing to collide.
        const service = createService()
        const teamA = globalsFor(2, 'shared')
        const teamB = globalsFor(3, 'shared')
        const messageA = message('a', 10)
        const messageB = message('b', 11)
        messagesByGlobals.set(teamA, messageA)
        messagesByGlobals.set(teamB, messageB)

        service.recordBuildFailures(teamA, [failure({ sourceId: 'fn-a' })])
        service.recordBuildFailures(teamB, [failure({ sourceId: 'fn-b' })])
        await service.produceForBatch([messageA, messageB])

        expect(produce).toHaveBeenCalledTimes(2)
        const byTeam = Object.fromEntries(produce.mock.calls.map(([, m]) => [m.headers.dlq_team_id, m]))
        expect(byTeam['2'].value).toEqual(messageA.value)
        expect(byTeam['2'].headers.dlq_hog_function_ids).toBe('fn-a')
        expect(byTeam['3'].value).toEqual(messageB.value)
        expect(byTeam['3'].headers.dlq_hog_function_ids).toBe('fn-b')
    })

    it('produces nothing while the queue is disabled', async () => {
        const service = createService(false)
        service.recordBuildFailures(defaultGlobals, [failure()])

        await service.produceForBatch([message('event-1')])

        expect(produce).not.toHaveBeenCalled()
    })

    it('fails the batch when a record cannot be produced', async () => {
        produce.mockRejectedValue(new Error('broker unavailable'))
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [failure()])

        await expect(service.produceForBatch([message('event-1')])).rejects.toThrow('broker unavailable')
    })

    it('fails the batch when a failure has no source message left to park', async () => {
        // Nothing to write means nothing to replay, so advancing past the event loses it.
        const service = createService()
        const untracked = globalsFor(2, 'event-untracked')
        service.recordBuildFailures(untracked, [failure()])

        await expect(service.produceForBatch([message('event-untracked')])).rejects.toThrow('No source message')
        expect(produce).not.toHaveBeenCalled()
    })

    it('parks every failure it accepted, across steps, events and sources', async () => {
        // The one invariant that matters: nothing recorded may quietly fail to reach the topic.
        // Counts the records rather than inspecting them, so a new step cannot slip through.
        const service = createService()
        const second = globalsFor(7, 'event-2')
        const messages = [message('event-1', 10), message('event-2', 11), message('event-3', 12)]
        messagesByGlobals.set(second, messages[1])

        service.recordBuildFailures(defaultGlobals, [failure({ sourceId: 'fn-1' }), failure({ sourceId: 'fn-2' })])
        service.recordBuildFailures(defaultGlobals, [failure({ sourceId: 'flow-1', sourceKind: 'hog_flow' })])
        service.recordBuildFailures(second, [failure({ step: 'filter', sourceId: 'fn-3' })])
        service.recordProcessFailure(second, new Error('boom'), 'hog_function')
        service.recordMessageFailure(messages[2], { step: 'parse', error: 'not json' })

        await service.produceForBatch(messages)

        // event-1 inputs, event-2 filter, event-2 process, event-3 parse.
        expect(produce).toHaveBeenCalledTimes(4)
        const steps = produce.mock.calls.map((call) => call[1].headers.dlq_step).sort()
        expect(steps).toEqual(['filter', 'inputs', 'parse', 'process'])
        const named = produce.mock.calls
            .flatMap((call) => [call[1].headers.dlq_hog_function_ids, call[1].headers.dlq_hog_flow_ids])
            .filter(Boolean)
            .flatMap((ids: string) => ids.split(','))
            .sort()
        expect(named).toEqual(['flow-1', 'fn-1', 'fn-2', 'fn-3'])
    })

    it('clears recorded failures so the next batch does not repark them', async () => {
        const service = createService()
        service.recordBuildFailures(defaultGlobals, [failure()])
        await service.produceForBatch([message('event-1')])

        await service.produceForBatch([message('event-1')])

        expect(produce).toHaveBeenCalledTimes(1)
    })
})
