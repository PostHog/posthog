import { PersonhogUnprocessablePersonError } from '~/common/personhog/persons'
import { PersonPropertiesSizeViolationError } from '~/common/persons/repositories/person-repository'
import { defaultRetryConfig, promiseRetry } from '~/common/utils/retries'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'
import { InternalPerson } from '~/types'

import { PersonContext } from './person-context'
import { extractEventOps } from './person-update'
import { uuidFromDistinctId } from './person-uuid'
import { CreatePersonResult } from './persons-store'

/** Creates the event's person, or applies the event's properties to it. */
export class PersonPropertyService {
    constructor(private context: PersonContext) {}

    async handleUpdate(): Promise<InternalPerson> {
        // Each attempt resolves the person afresh, because a merge can have moved the distinct id since the last one.
        return await promiseRetry(
            () => this.updateProperties(),
            'update_person',
            defaultRetryConfig.MAX_RETRIES_DEFAULT,
            defaultRetryConfig.RETRY_INTERVAL_DEFAULT,
            undefined,
            [PersonPropertiesSizeViolationError, PersonhogUnprocessablePersonError]
        )
    }

    async updateProperties(): Promise<InternalPerson> {
        const existing = await this.context.personStore.fetchForUpdate(this.context.team.id, this.context.distinctId)
        if (existing) {
            return await this.updatePersonProperties(existing)
        }
        const { person, created } = await this.createPerson()
        // Creation writes the event's properties; a person found already there still needs them.
        return created ? person : await this.updatePersonProperties(person)
    }

    private async createPerson(): Promise<CreatePersonResult> {
        const { team, distinctId, event, eventProperties } = this.context
        try {
            return await this.context.personStore.createPerson({
                teamId: team.id,
                distinctId,
                properties: {
                    ...eventProperties['$set_once'],
                    ...eventProperties['$set'],
                    $creator_event_uuid: event.uuid,
                },
                createdAt: this.context.timestamp,
                isIdentified: this.context.updateIsIdentified,
            })
        } catch (error) {
            if (error instanceof PersonPropertiesSizeViolationError) {
                await emitIngestionWarning(this.context.outputs, team.id, {
                    type: 'person_properties_size_violation',
                    details: {
                        // uuid of the person we tried to create; error.personId is a DB row id
                        personId: uuidFromDistinctId(team.id, distinctId),
                        distinctId,
                        teamId: team.id,
                        eventUuid: event.uuid,
                        message: 'Person properties exceeds size limit and was rejected',
                    },
                    pipelineStep: 'person-store',
                })
            }
            throw error
        }
    }

    async updatePersonProperties(person: InternalPerson): Promise<InternalPerson> {
        // The service states the event's intent; what the intent means
        // given current state is the store's concern.
        const ops = extractEventOps(this.context.event, this.context.updateAllProperties)
        if (this.context.updateIsIdentified) {
            ops.isIdentified = true
        }
        if (
            this.context.shouldUpdateLastSeenAt &&
            this.context.eventProperties['$update_person_last_seen_at'] !== false
        ) {
            ops.lastSeenAtMs = this.context.timestamp.startOf('hour').toMillis()
        }
        return await this.context.personStore.applyEventOps(person, ops, this.context.distinctId)
    }

    getContext(): PersonContext {
        return this.context
    }
}
