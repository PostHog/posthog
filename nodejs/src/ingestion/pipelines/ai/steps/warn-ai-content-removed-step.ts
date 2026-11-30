import {
    AI_CONTENT_REMOVAL_REASON_PROPERTY,
    AI_EVENT_BYTES_BEFORE_REMOVAL_PROPERTY,
    isAiEventName,
} from '~/ingestion/common/ai-event-types'
import { ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { PipelineEvent } from '~/types'

const MAX_REASON_LENGTH = 64

export function createWarnAiContentRemovedStep<T extends { event: PipelineEvent }>(): ProcessingStep<T, T> {
    return function warnAiContentRemovedStep(input) {
        const { event } = input
        const reason = event.properties?.[AI_CONTENT_REMOVAL_REASON_PROPERTY]

        if (!isAiEventName(event.event) || !reason) {
            return Promise.resolve(ok(input))
        }

        const bytes = event.properties?.[AI_EVENT_BYTES_BEFORE_REMOVAL_PROPERTY]
        const details: Record<string, unknown> = {
            eventUuid: event.uuid,
            event: event.event,
            distinctId: event.distinct_id,
        }
        if (typeof reason === 'string' && reason.length <= MAX_REASON_LENGTH) {
            details.reason = reason
        }
        if (typeof bytes === 'number' && Number.isInteger(bytes) && bytes >= 0) {
            details.bytesBeforeRemoval = bytes
        }

        return Promise.resolve(ok(input, [], [{ type: 'ai_content_removed', details }]))
    }
}
