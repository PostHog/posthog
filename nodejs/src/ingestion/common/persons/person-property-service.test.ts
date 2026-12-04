import { DateTime } from 'luxon'

import { PersonPropertiesSizeViolationError } from '~/common/persons/repositories/person-repository'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson, Team } from '~/types'

import { PersonContext } from './person-context'
import { createDefaultSyncMergeMode } from './person-merge-types'
import { PersonPropertyService } from './person-property-service'

jest.mock('~/ingestion/common/ingestion-warnings', () => ({
    emitIngestionWarning: jest.fn().mockResolvedValue(undefined),
}))

describe('PersonPropertyService', () => {
    const timestamp = DateTime.fromMillis(3_600_000, { zone: 'utc' })
    const person = { id: '7', team_id: 123, properties: {} } as InternalPerson
    const updated = { ...person, properties: { updated: true } }
    const outputs = {} as never

    let store: { fetchForUpdate: jest.Mock; createPerson: jest.Mock; applyEventOps: jest.Mock }
    let service: PersonPropertyService

    beforeEach(() => {
        jest.clearAllMocks()
        store = {
            fetchForUpdate: jest.fn().mockResolvedValue(null),
            createPerson: jest.fn().mockResolvedValue({ person, created: true }),
            applyEventOps: jest.fn().mockResolvedValue(updated),
        }
        const event = {
            event: 'pageview',
            uuid: 'event-uuid',
            properties: { $set: { plan: 'set' }, $set_once: { plan: 'once', first: 'x' } },
        } as unknown as PluginEvent
        service = new PersonPropertyService(
            new PersonContext(
                event,
                { id: 123 } as Team,
                'test-distinct-id',
                timestamp,
                outputs,
                store as never,
                createDefaultSyncMergeMode()
            )
        )
    })

    it('creates the person with the event properties, $set winning over $set_once, and writes nothing more', async () => {
        expect(await service.updateProperties()).toBe(person)

        expect(store.createPerson).toHaveBeenCalledWith({
            teamId: 123,
            distinctId: 'test-distinct-id',
            properties: { plan: 'set', first: 'x', $creator_event_uuid: 'event-uuid' },
            createdAt: timestamp,
            isIdentified: false,
        })
        expect(store.applyEventOps).not.toHaveBeenCalled()
    })

    it('applies the event properties when the create finds the person already there', async () => {
        store.createPerson.mockResolvedValue({ person, created: false })

        expect(await service.updateProperties()).toBe(updated)

        expect(store.applyEventOps).toHaveBeenCalledWith(
            person,
            expect.objectContaining({ set: { plan: 'set' }, setOnce: { first: 'x' } }),
            'test-distinct-id'
        )
    })

    it('warns about a person too large to create and does not retry it', async () => {
        store.createPerson.mockRejectedValue(new PersonPropertiesSizeViolationError('too large', 123))

        await expect(service.handleUpdate()).rejects.toThrow(PersonPropertiesSizeViolationError)

        expect(store.createPerson).toHaveBeenCalledTimes(1)
        expect(emitIngestionWarning).toHaveBeenCalledWith(outputs, 123, {
            type: 'person_properties_size_violation',
            details: {
                // uuidFromDistinctId(123, 'test-distinct-id')
                personId: 'f75d0be1-213b-5c13-8aec-acd632d76425',
                distinctId: 'test-distinct-id',
                teamId: 123,
                eventUuid: 'event-uuid',
                message: 'Person properties exceeds size limit and was rejected',
            },
            pipelineStep: 'person-store',
        })
    })
})
