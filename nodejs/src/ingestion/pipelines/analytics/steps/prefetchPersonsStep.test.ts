import { PersonBatch } from '~/ingestion/common/persons/person-session'
import { PipelineResultType, isOkResult } from '~/ingestion/framework/results'
import { prefetchPersonsStep } from '~/ingestion/pipelines/analytics/steps/prefetchPersonsStep'
import { EventHeaders, PipelineEvent, Team } from '~/types'

type TestInput = {
    event: PipelineEvent
    team: Team
    headers: EventHeaders
    personsStoreForBatch: PersonBatch
}

function createStore(batchId: number): PersonBatch {
    return { batchId, prefetch: jest.fn() } as unknown as PersonBatch
}

function createInput(
    distinctId: string,
    teamId: number,
    personsStoreForBatch: PersonBatch,
    personProcessingDisabled = false,
    properties: Record<string, unknown> = {}
): TestInput {
    return {
        event: { distinct_id: distinctId, properties } as unknown as PipelineEvent,
        team: { id: teamId } as unknown as Team,
        headers: { force_disable_person_processing: personProcessingDisabled } as unknown as EventHeaders,
        personsStoreForBatch,
    }
}

describe('prefetchPersonsStep', () => {
    it('groups prefetch entries by batch, reading documents only for events that process persons', async () => {
        const storeA = createStore(1)
        const storeB = createStore(2)
        const step = prefetchPersonsStep<TestInput>(true)

        const results = await step([
            createInput('user-a', 3, storeA),
            createInput('user-b', 4, storeB),
            createInput('user-c', 5, storeA),
            createInput('user-d', 5, storeA, false, { $process_person_profile: false }),
        ])

        expect(results.map((result) => result.type)).toEqual([
            PipelineResultType.OK,
            PipelineResultType.OK,
            PipelineResultType.OK,
            PipelineResultType.OK,
        ])
        expect(results.filter(isOkResult).map((result) => result.value.event.distinct_id)).toEqual([
            'user-a',
            'user-b',
            'user-c',
            'user-d',
        ])
        expect(storeA.prefetch).toHaveBeenCalledWith([
            { teamId: 3, distinctId: 'user-a', needsDocument: true },
            { teamId: 5, distinctId: 'user-c', needsDocument: true },
            { teamId: 5, distinctId: 'user-d', needsDocument: false },
        ])
        expect(storeB.prefetch).toHaveBeenCalledWith([{ teamId: 4, distinctId: 'user-b', needsDocument: true }])
    })

    it('leaves out events restricted from person processing', async () => {
        const store = createStore(1)
        const step = prefetchPersonsStep<TestInput>(true)

        const results = await step([createInput('user-a', 3, store), createInput('user-b', 3, store, true)])

        expect(results.map((result) => result.type)).toEqual([PipelineResultType.OK, PipelineResultType.OK])
        expect(store.prefetch).toHaveBeenCalledWith([{ teamId: 3, distinctId: 'user-a', needsDocument: true }])
    })

    it('passes events through without prefetching when disabled', async () => {
        const store = createStore(1)
        const step = prefetchPersonsStep<TestInput>(false)

        const results = await step([createInput('user-a', 3, store), createInput('user-b', 4, store)])

        expect(results.map((result) => result.type)).toEqual([PipelineResultType.OK, PipelineResultType.OK])
        expect(store.prefetch).not.toHaveBeenCalled()
    })
})
