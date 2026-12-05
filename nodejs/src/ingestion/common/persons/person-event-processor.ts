import { logger } from '~/common/utils/logger'
import { PipelineResult, dlq, ok } from '~/ingestion/framework/results'
import { Person } from '~/types'

import { PersonContext } from './person-context'
import { PersonMergeService, mergeMoveLimitDroppedCounter } from './person-merge-service'
import { PersonMergeLimitExceededError } from './person-merge-types'
import { PersonPropertyService } from './person-property-service'

/**
 * Main orchestrator for person processing operations.
 * This class coordinates between PersonPropertyService and PersonMergeService
 * to handle the different person processing flows
 */
export class PersonEventProcessor {
    constructor(
        private context: PersonContext,
        private propertyService: PersonPropertyService,
        private mergeService: PersonMergeService
    ) {}

    async processEvent(): Promise<PipelineResult<Person>> {
        // First, handle any identify/alias/merge operations
        const mergeResult = await this.mergeService.handleIdentifyOrAlias()
        if (!mergeResult.success) {
            return this.deadLetterOverLimitMerge(mergeResult.error)
        }
        const { person: personFromMerge, warningAck } = mergeResult

        if (personFromMerge) {
            // Try to shortcut if we have the person from identify or alias
            try {
                const updatedPerson = await this.propertyService.updatePersonProperties(personFromMerge)
                return ok(updatedPerson, [warningAck])
            } catch (error) {
                // Shortcut didn't work, swallow the error and try normal retry loop below
                logger.debug('🔁', `failed update after adding distinct IDs, retrying`, { error })
            }
        }

        // Handle regular property updates
        const updatedPerson = await this.propertyService.handleUpdate()
        return ok(updatedPerson, [warningAck])
    }

    getContext(): PersonContext {
        return this.context
    }

    /** Redelivery would meet the same limit, so the event keeps its payload on the dead-letter queue for a replay. */
    private deadLetterOverLimitMerge(error: PersonMergeLimitExceededError): PipelineResult<Person> {
        const { event, team, distinctId } = this.context
        logger.warn('🤔', 'merge exceeds the move limit; the event goes to the dead-letter queue', {
            team_id: team.id,
            distinct_id: distinctId,
            event_uuid: event.uuid,
        })
        mergeMoveLimitDroppedCounter.inc()
        return dlq(
            'Merge limit exceeded',
            error,
            [],
            [
                {
                    type: 'merge_move_limit_exceeded',
                    details: {
                        distinctId,
                        eventUuid: event.uuid,
                        sourcePersonDistinctId: error.sourceDistinctId,
                        targetPersonDistinctId: distinctId,
                        eventDropped: false,
                    },
                    pipelineStep: 'person-merge',
                },
            ]
        )
    }
}
