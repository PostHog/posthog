import { decideProcessPerson } from '~/common/persons/person-utils'
import { PersonBatch } from '~/ingestion/common/persons/person-session'
import { PipelineResult, ok } from '~/ingestion/framework/results'
import { EventHeaders, PipelineEvent, Team } from '~/types'

type PrefetchPersonsStepInput = {
    event: PipelineEvent
    team: Team
    headers: EventHeaders
    personsStoreForBatch: PersonBatch
}

export function prefetchPersonsStep<T extends PrefetchPersonsStepInput>(enabled: boolean) {
    return function prefetchPersonsStep(events: T[]): Promise<PipelineResult<T>[]> {
        if (enabled && events.length > 0) {
            // Events in a chunk may come from different Kafka batches (due to the feed primitive), so each
            // batch's view gets only its own events. Fired without awaiting: reads of a covered distinct id
            // wait for it.
            const keysByBatch = new Map<PersonBatch, { teamId: number; distinctId: string; needsDocument: boolean }[]>()
            for (const event of events) {
                // A restricted event gets a placeholder person and never reads one.
                if (event.headers.force_disable_person_processing) {
                    continue
                }
                let keys = keysByBatch.get(event.personsStoreForBatch)
                if (!keys) {
                    keys = []
                    keysByBatch.set(event.personsStoreForBatch, keys)
                }
                keys.push({
                    teamId: event.team.id,
                    distinctId: event.event.distinct_id,
                    // A personless event only needs to know whether a person exists, which identity answers.
                    needsDocument: decideProcessPerson(event.event, event.headers).processPerson,
                })
            }
            for (const [batch, keys] of keysByBatch) {
                batch.prefetch(keys)
            }
        }
        return Promise.resolve(events.map((event) => ok(event)))
    }
}
