import {
    AI_CONTENT_REMOVAL_REASON_PROPERTY,
    AI_EVENT_BYTES_BEFORE_REMOVAL_PROPERTY,
    isAiEventName,
} from '~/ingestion/common/ai-event-types'
import { ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { PipelineEvent } from '~/types'

// Any sender with the public project token can set this property, so only a reason PostHog defines raises the warning.
const KNOWN_REMOVAL_REASONS: ReadonlySet<unknown> = new Set(['event_too_large'])

export function createWarnAiContentRemovedStep<T extends { event: PipelineEvent }>(): ProcessingStep<T, T> {
    return function warnAiContentRemovedStep(input) {
        const { event } = input
        const reason = event.properties?.[AI_CONTENT_REMOVAL_REASON_PROPERTY]

        if (!isAiEventName(event.event) || !KNOWN_REMOVAL_REASONS.has(reason)) {
            return Promise.resolve(ok(input))
        }

        const bytes = event.properties?.[AI_EVENT_BYTES_BEFORE_REMOVAL_PROPERTY]
        const details: Record<string, unknown> = {
            eventUuid: event.uuid,
            event: event.event,
            distinctId: event.distinct_id,
            reason,
        }
        if (typeof bytes === 'number' && Number.isInteger(bytes) && bytes >= 0) {
            details.bytesBeforeRemoval = bytes
        }

        return Promise.resolve(ok(input, [], [{ type: 'ai_content_removed', details }]))
    }
}
