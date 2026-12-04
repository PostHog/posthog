import { IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { PersonSession } from '~/ingestion/common/persons/person-session'
import { EventPipelineRunnerOptions } from '~/ingestion/common/steps/event-processing/event-pipeline-options'
import { createProcessPersonlessStep } from '~/ingestion/common/steps/event-processing/process-personless-step'
import { createProcessPersonsStep } from '~/ingestion/common/steps/event-processing/process-persons-step'
import { isOkResult } from '~/ingestion/framework/results'

import type { BenchTarget } from './persons-bench'

const OPTIONS: EventPipelineRunnerOptions = {
    SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP: false,
    PERSON_MERGE_FOLD_ENABLED: false,
    PERSON_MERGE_FOLD_TEAM_ALLOWLIST: '',
    PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS: true,
    PERSON_MERGE_RESEND_WAIT_MS: 0,
    PERSON_PROPERTIES_UPDATE_ALL: false,
    FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS: '',
    FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS: '',
    EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS: '',
}

export function createBenchTarget(repository: PersonHogPersonWriteRepository): BenchTarget {
    const store = new PersonSession(repository, {
        elideUnchangedProperties: process.env.BENCH_ELIDE_UNCHANGED_PROPERTIES === 'true',
    })
    const outputs = {
        produce: () => Promise.resolve(),
        queueMessages: () => Promise.resolve(),
    } as unknown as IngestionOutputs<IngestionWarningsOutput>
    const personlessStep = createProcessPersonlessStep('', '')
    const personsStep = createProcessPersonsStep(OPTIONS, outputs)
    return {
        beginBatch(batchId) {
            const personsStoreForBatch = store.forBatch(batchId)
            return {
                prefetch(events) {
                    personsStoreForBatch.prefetch(
                        events.map((event) => ({
                            teamId: event.team.id,
                            distinctId: event.event.distinct_id,
                            needsDocument: event.processPerson,
                        }))
                    )
                },
                async process(event) {
                    const personless = await personlessStep({
                        normalizedEvent: event.event,
                        team: event.team,
                        timestamp: event.timestamp,
                        processPerson: event.processPerson,
                        processPersonExplicitlyTrue: false,
                        forceDisablePersonProcessing: false,
                        personsStoreForBatch,
                    })
                    if (!isOkResult(personless)) {
                        return undefined
                    }
                    const persons = await personsStep({ ...personless.value, mergeFold: { type: 'immediate' } })
                    return isOkResult(persons) ? persons.value.person.uuid : undefined
                },
            }
        },
        flush: () => store.flush(),
        releaseBatch: (batchId) => store.releaseBatch(batchId),
    }
}
