import { DateTime } from 'luxon'

import { IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { PersonhogUnprocessablePersonError } from '~/common/personhog/persons'
import { PersonPropertiesSizeViolationError } from '~/common/persons/repositories/person-repository'
import { logger } from '~/common/utils/logger'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'
import { opsAfterMerge, personIntent } from '~/ingestion/common/persons/person-intent'
import type { MergeFoldDecision } from '~/ingestion/common/persons/person-merge-fold'
import { PersonMergeService, mergeMoveLimitDroppedCounter } from '~/ingestion/common/persons/person-merge-service'
import { PersonBatch, PersonCreation } from '~/ingestion/common/persons/person-session'
import { uuidFromDistinctId } from '~/ingestion/common/persons/person-uuid'
import { PipelineResult, dlq, drop, ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson, Person, Team } from '~/types'

import { EventPipelineRunnerOptions } from './event-pipeline-options'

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
    personsStoreForBatch: PersonBatch
    /** The merge-fold planning decision for this event; `immediate` everywhere except planned $identify runs in the grouped analytics lane. */
    mergeFold: MergeFoldDecision
}

export type ProcessPersonsOutput = {
    person: Person
}

function personCreation(event: PluginEvent, timestamp: DateTime, isIdentified: boolean): PersonCreation {
    return {
        properties: {
            ...event.properties?.['$set_once'],
            ...event.properties?.['$set'],
            $creator_event_uuid: event.uuid,
        },
        createdAtMs: timestamp.toMillis(),
        isIdentified,
    }
}

export function createProcessPersonsStep<TInput extends ProcessPersonsInput>(
    options: EventPipelineRunnerOptions,
    outputs: IngestionOutputs<IngestionWarningsOutput>
): ProcessingStep<TInput, TInput & ProcessPersonsOutput> {
    return async function processPersonsStep(input: TInput): Promise<PipelineResult<TInput & ProcessPersonsOutput>> {
        const { normalizedEvent: event, team, timestamp, personlessPerson, personsStoreForBatch: batch } = input

        if (personlessPerson && !personlessPerson.force_upgrade) {
            return ok({ ...input, person: personlessPerson })
        }

        const distinctId = String(event.distinct_id)
        const intent = personIntent(event, timestamp, {
            updateAllProperties: options.PERSON_PROPERTIES_UPDATE_ALL,
            lastSeenEnabled: team.extra_settings?.person_last_seen_at_enabled === true,
        })
        const sideEffects: Promise<unknown>[] = []
        let ops = intent.ops

        if (intent.kind === 'apply' && intent.illegalMerge) {
            sideEffects.push(
                emitIngestionWarning(outputs, team.id, {
                    type: 'cannot_merge_with_illegal_distinct_id',
                    details: { ...intent.illegalMerge, distinctId, eventUuid: event.uuid },
                    pipelineStep: 'person-merge',
                    alwaysSend: true,
                })
            )
        }

        if (intent.kind === 'merge') {
            const merge = await new PersonMergeService({
                event,
                team,
                distinctId,
                timestamp,
                outputs,
                batch,
                ops: intent.ops,
                mergeFoldPlan: input.mergeFold.type === 'planned' ? input.mergeFold.plan : undefined,
                identityEmitsMergeWarnings: options.PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS,
                mergeResendWaitMs: options.PERSON_MERGE_RESEND_WAIT_MS,
            }).merge(intent.sourceDistinctId)
            if (!merge.success) {
                // Redelivery would meet the same limit, so the event keeps its payload on the dead-letter queue for a replay.
                logger.warn('🤔', 'merge exceeds the move limit; the event goes to the dead-letter queue', {
                    team_id: team.id,
                    distinct_id: distinctId,
                    event_uuid: event.uuid,
                })
                mergeMoveLimitDroppedCounter.inc()
                return dlq(
                    'Merge limit exceeded',
                    merge.error,
                    [],
                    [
                        {
                            type: 'merge_move_limit_exceeded',
                            details: {
                                distinctId,
                                eventUuid: event.uuid,
                                sourcePersonDistinctId: merge.error.sourceDistinctId,
                                targetPersonDistinctId: distinctId,
                                eventDropped: false,
                            },
                            pipelineStep: 'person-merge',
                        },
                    ]
                )
            }
            sideEffects.push(merge.warningAck)
            if (merge.eventOpsDelivered) {
                ops = opsAfterMerge(ops)
            }
        }

        let person: InternalPerson
        try {
            person = await batch.apply(
                team.id,
                distinctId,
                ops,
                personCreation(event, timestamp, intent.ops.isIdentified === true)
            )
        } catch (error) {
            if (error instanceof PersonPropertiesSizeViolationError) {
                await emitIngestionWarning(outputs, team.id, {
                    type: 'person_properties_size_violation',
                    details: {
                        personId: uuidFromDistinctId(team.id, distinctId),
                        distinctId,
                        teamId: team.id,
                        eventUuid: event.uuid,
                        message: 'Person properties exceeds size limit and was rejected',
                    },
                    pipelineStep: 'person-store',
                })
                throw error
            }
            if (!(error instanceof PersonhogUnprocessablePersonError)) {
                throw error
            }
            logger.warn('🤔', 'stored person properties cannot be parsed; the event is dropped', {
                team_id: error.teamId,
                person_id: error.personId,
                distinct_id: event.distinct_id,
                event_uuid: event.uuid,
            })
            return drop(
                'unprocessable_person',
                [],
                [
                    {
                        type: 'person_properties_depth_violation',
                        details: {
                            distinctId: event.distinct_id,
                            eventUuid: event.uuid,
                            message: UNPROCESSABLE_PERSON_MESSAGE,
                        },
                        pipelineStep: 'person-store',
                        key: String(event.distinct_id),
                    },
                ]
            )
        }

        const result: Person = person
        if (personlessPerson?.force_upgrade) {
            result.force_upgrade = true
        }
        return ok({ ...input, person: result }, sideEffects)
    }
}
