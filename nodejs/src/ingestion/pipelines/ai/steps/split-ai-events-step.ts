import { AI_EVENTS_OUTPUT, AiEventOutput, EventOutput } from '~/common/outputs'
import { AI_HEAVY_PROPERTIES } from '~/ingestion/common/ai-event-limits'
import { isAiEventName } from '~/ingestion/common/ai-event-types'
import { EventToEmit } from '~/ingestion/common/steps/event-processing/emit-event-step'
import { ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { ProcessedEvent } from '~/types'

export interface SplitAiEventsStepInput {
    eventsToEmit: EventToEmit<EventOutput>[]
    teamId: number
}

export type SplitAiEventsStepOutput = Omit<SplitAiEventsStepInput, 'eventsToEmit'> & {
    eventsToEmit: EventToEmit<EventOutput | AiEventOutput>[]
}

function hasLargeAiProperties(properties: Record<string, unknown>): boolean {
    for (const key of AI_HEAVY_PROPERTIES) {
        if (key in properties) {
            return true
        }
    }
    return false
}

export interface SplitAiEventsStepConfig {
    retentionDaysByTeam: ReadonlyMap<number, number>
}

function splitAiEvent(
    entry: EventToEmit<EventOutput>,
    aiHeaders: Record<string, string> | undefined
): EventToEmit<EventOutput | AiEventOutput>[] {
    const properties = entry.event.properties ?? {}

    if (!isAiEventName(entry.event.event)) {
        return [entry]
    }

    if (!hasLargeAiProperties(properties)) {
        // Nothing heavy to strip — duplicate unchanged to both outputs.
        return [entry, { event: entry.event, output: AI_EVENTS_OUTPUT, headers: aiHeaders }]
    }

    // The heavy AI properties live only on the dedicated ai_events table, so strip them
    // from the events copy and send the full event to AI_EVENTS_OUTPUT.
    const stripped: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(properties)) {
        if (!AI_HEAVY_PROPERTIES.has(key)) {
            stripped[key] = value
        }
    }

    const strippedEvent: ProcessedEvent = { ...entry.event, properties: stripped }

    return [
        { event: strippedEvent, output: entry.output, copyId: entry.copyId },
        { event: entry.event, output: AI_EVENTS_OUTPUT, headers: aiHeaders },
    ]
}

export function createSplitAiEventsStep<T extends SplitAiEventsStepInput>(
    config: SplitAiEventsStepConfig
): ProcessingStep<T, T & SplitAiEventsStepOutput> {
    return function splitAiEventsStep(input) {
        const retentionDays = config.retentionDaysByTeam.get(input.teamId)
        // The ai_events materialized view reads this header into the row's retention_days.
        const aiHeaders = retentionDays === undefined ? undefined : { 'retention-days': String(retentionDays) }
        return Promise.resolve(
            ok({
                ...input,
                eventsToEmit: input.eventsToEmit.flatMap((entry) => splitAiEvent(entry, aiHeaders)),
            })
        )
    }
}
