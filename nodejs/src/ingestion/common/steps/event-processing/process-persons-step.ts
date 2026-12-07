import { DateTime } from 'luxon'

import { IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { PersonhogUnprocessablePersonError } from '~/common/personhog/persons'
import { logger } from '~/common/utils/logger'
import { PersonContext } from '~/ingestion/common/persons/person-context'
import { PersonEventProcessor } from '~/ingestion/common/persons/person-event-processor'
import type { MergeFoldDecision } from '~/ingestion/common/persons/person-merge-fold'
import { PersonMergeService } from '~/ingestion/common/persons/person-merge-service'
import { PersonPropertyService } from '~/ingestion/common/persons/person-property-service'
import { PERSON_PROPERTY_MAX_NESTING, dropOverNestedPersonProperties } from '~/ingestion/common/persons/person-update'
import { PersonsStoreForBatch } from '~/ingestion/common/persons/persons-store-for-batch'
import { PipelineWarning } from '~/ingestion/framework/pipeline.interface'
import { PipelineResult, drop, isOkResult, ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { PluginEvent } from '~/plugin-scaffold'
import { Person, Team } from '~/types'

import { EventPipelineRunnerOptions } from './event-pipeline-options'

const MAX_REPORTED_KEYS = 10
const MAX_REPORTED_KEY_LENGTH = 200

const UNPROCESSABLE_PERSON_MESSAGE =
    "This person's stored properties cannot be read, so events for this person are dropped. " +
    'This usually means the properties are nested more than 128 levels deep, because an object such as ' +
    'a DOM element or an SDK instance was set as a person property. Delete this person to resume ' +
    'processing their events, and pass a plain value where the property is set.'

export type ProcessPersonsInput = {
    normalizedEvent: PluginEvent
    team: Team
    timestamp: DateTime
    personlessPerson?: Person
    personsStoreForBatch: PersonsStoreForBatch
    /** The merge-fold planning decision for this event; `immediate` everywhere except planned $identify runs in the grouped analytics lane. */
    mergeFold: MergeFoldDecision
}

export type ProcessPersonsOutput = {
    person: Person
}

export function createProcessPersonsStep<TInput extends ProcessPersonsInput>(
    options: EventPipelineRunnerOptions,
    outputs: IngestionOutputs<IngestionWarningsOutput>
): ProcessingStep<TInput, TInput & ProcessPersonsOutput> {
    return async function processPersonsStep(input: TInput): Promise<PipelineResult<TInput & ProcessPersonsOutput>> {
        const { normalizedEvent, team, timestamp, personlessPerson, personsStoreForBatch } = input

        if (personlessPerson && !personlessPerson.force_upgrade) {
            return ok({ ...input, person: personlessPerson })
        }

        const shouldUpdateLastSeenAt = team.extra_settings?.person_last_seen_at_enabled === true

        const { event: personEvent, droppedKeys } = dropOverNestedPersonProperties(normalizedEvent)
        const nestingWarnings: PipelineWarning[] =
            droppedKeys.length === 0
                ? []
                : [
                      {
                          type: 'person_properties_depth_violation',
                          details: {
                              distinctId: normalizedEvent.distinct_id,
                              eventUuid: normalizedEvent.uuid,
                              propertyKeys: droppedKeys
                                  .slice(0, MAX_REPORTED_KEYS)
                                  .map((key) => key.slice(0, MAX_REPORTED_KEY_LENGTH)),
                              droppedKeyCount: droppedKeys.length,
                              message: overNestedMessage(droppedKeys.length),
                          },
                          pipelineStep: 'person-store',
                          key: String(normalizedEvent.distinct_id),
                      },
                  ]

        const context = new PersonContext(
            personEvent,
            team,
            String(normalizedEvent.distinct_id),
            timestamp,
            outputs,
            personsStoreForBatch,
            options.PERSON_PROPERTIES_UPDATE_ALL,
            shouldUpdateLastSeenAt,
            input.mergeFold.type === 'planned' ? input.mergeFold.plan : undefined,
            options.PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS,
            options.PERSON_MERGE_RESEND_WAIT_MS
        )

        const processor = new PersonEventProcessor(
            context,
            new PersonPropertyService(context),
            new PersonMergeService(context)
        )
        let result: PipelineResult<Person>
        try {
            result = await processor.processEvent()
        } catch (error) {
            if (!(error instanceof PersonhogUnprocessablePersonError)) {
                throw error
            }
            logger.warn('🤔', 'stored person properties cannot be parsed; the event is dropped', {
                team_id: error.teamId,
                person_id: error.personId,
                distinct_id: normalizedEvent.distinct_id,
                event_uuid: normalizedEvent.uuid,
            })
            return drop(
                'unprocessable_person',
                [],
                [
                    {
                        type: 'person_properties_depth_violation',
                        details: {
                            distinctId: normalizedEvent.distinct_id,
                            eventUuid: normalizedEvent.uuid,
                            message: UNPROCESSABLE_PERSON_MESSAGE,
                        },
                        pipelineStep: 'person-store',
                        key: String(normalizedEvent.distinct_id),
                    },
                ]
            )
        }

        if (!isOkResult(result)) {
            return result
        }

        const person = result.value
        if (personlessPerson?.force_upgrade) {
            person.force_upgrade = true
        }

        return ok({ ...input, person }, result.sideEffects, nestingWarnings)
    }
}

function overNestedMessage(count: number): string {
    const subject =
        count === 1
            ? '1 person property was not saved because it is'
            : `${count} person properties were not saved because they are`
    return (
        `${subject} nested more than ${PERSON_PROPERTY_MAX_NESTING} levels deep. ` +
        "The event's other properties were processed. Pass a plain value where the property is set."
    )
}
