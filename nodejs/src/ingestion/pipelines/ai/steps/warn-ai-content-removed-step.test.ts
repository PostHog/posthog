import { ok } from '~/ingestion/framework/results'
import { createTestPipelineEvent } from '~/tests/helpers/pipeline-event'

import { createWarnAiContentRemovedStep } from './warn-ai-content-removed-step'

describe('createWarnAiContentRemovedStep', () => {
    const step = createWarnAiContentRemovedStep()

    const createEvent = (properties?: Record<string, unknown>) => ({
        event: createTestPipelineEvent({
            event: '$ai_generation',
            uuid: 'u1',
            distinct_id: 'user123',
            team_id: 1,
            properties,
        }),
    })

    it('warns once when an AI event carries the removal reason', async () => {
        const input = createEvent({
            $ai_content_removal_reason: 'event_too_large',
            $ai_event_bytes_before_removal: 31000000,
        })

        expect(await step(input)).toEqual(
            ok(
                input,
                [],
                [
                    {
                        type: 'ai_content_removed',
                        details: {
                            eventUuid: 'u1',
                            event: '$ai_generation',
                            distinctId: 'user123',
                            reason: 'event_too_large',
                            bytesBeforeRemoval: 31000000,
                        },
                    },
                ]
            )
        )
    })

    it('passes events without the reason through with no warning', async () => {
        const input = createEvent({ $ai_input: 'hello' })

        expect(await step(input)).toEqual(ok(input))
    })

    it('passes the event through unchanged', async () => {
        const input = createEvent({
            $ai_content_removal_reason: 'event_too_large',
            $ai_event_bytes_before_removal: 31000000,
            $ai_model: 'test-model',
        })
        const snapshot = structuredClone(input)

        const result = await step(input)

        expect(result).toMatchObject({ value: snapshot })
        expect(input).toEqual(snapshot)
    })

    it('does not warn for a non-AI event carrying the reason', async () => {
        const input = {
            event: createTestPipelineEvent({
                event: '$pageview',
                properties: { $ai_content_removal_reason: 'event_too_large' },
            }),
        }

        expect(await step(input)).toEqual(ok(input))
    })

    it('does not warn when properties are undefined', async () => {
        const input = createEvent(undefined)

        expect(await step(input)).toEqual(ok(input))
    })

    it.each([
        ['an oversized string', 'x'.repeat(65)],
        ['an object', { content: 'secret' }],
        ['an array', ['a']],
    ])('omits the reason detail when it is %s', async (_name, reason) => {
        const input = createEvent({ $ai_content_removal_reason: reason, $ai_event_bytes_before_removal: 5 })

        expect(await step(input)).toEqual(
            ok(input, [], [{ type: 'ai_content_removed', details: expect.not.objectContaining({ reason }) }])
        )
    })

    it.each([
        ['a string', '31000000'],
        ['a negative number', -1],
        ['a fraction', 1.5],
        ['NaN', NaN],
        ['an object', {}],
    ])('omits bytesBeforeRemoval when it is %s', async (_name, bytes) => {
        const input = createEvent({
            $ai_content_removal_reason: 'event_too_large',
            $ai_event_bytes_before_removal: bytes,
        })

        expect(await step(input)).toEqual(
            ok(
                input,
                [],
                [
                    {
                        type: 'ai_content_removed',
                        details: {
                            eventUuid: 'u1',
                            event: '$ai_generation',
                            distinctId: 'user123',
                            reason: 'event_too_large',
                        },
                    },
                ]
            )
        )
    })
})
