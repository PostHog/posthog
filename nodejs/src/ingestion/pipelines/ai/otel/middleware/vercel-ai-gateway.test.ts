import { convertOtelEvent } from '~/ingestion/pipelines/ai/otel/index'
import { createEvent } from '~/ingestion/pipelines/ai/otel/test-helpers'

const convert = (eventName: string, properties: Record<string, unknown>): Record<string, unknown> => {
    const event = createEvent(eventName, properties)
    convertOtelEvent(event)
    return event.properties!
}

const rootSpan = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
    'service.name': 'ai-gateway',
    'service.namespace': 'vercel',
    'gen_ai.provider.name': 'openai',
    'gen_ai.request.model': 'openai/gpt-example',
    'gen_ai.response.model': 'gpt-example',
    'gen_ai.request.stream': true,
    'gen_ai.response.time_to_first_chunk': 0.42,
    'gen_ai.usage.input_tokens': 120,
    'gen_ai.usage.output_tokens': 80,
    'gen_ai.usage.reasoning.output_tokens': 30,
    'vercel.ai_gateway.request.id': 'req_example',
    'vercel.ai_gateway.cost.total': '0.00123',
    'vercel.ai_gateway.cost.currency': 'USD',
    'vercel.ai_gateway.user.id': 'user_example',
    $otel_span_name: 'chat openai/gpt-example',
    ...overrides,
})

describe('vercel ai gateway middleware', () => {
    it('maps a root span to a generation with the charged cost', () => {
        const props = convert('$ai_generation', rootSpan())

        expect(props).toMatchObject({
            $ai_lib: 'opentelemetry/vercel-ai-gateway',
            $ai_model: 'gpt-example',
            $ai_provider: 'openai',
            $ai_input_tokens: 120,
            $ai_output_tokens: 80,
            $ai_reasoning_tokens: 30,
            $ai_stream: true,
            $ai_time_to_first_token: 0.42,
            $ai_total_cost_usd: 0.00123,
            $ai_cost_passthrough: true,
            'vercel.ai_gateway.request.id': 'req_example',
        })
        expect(props['gen_ai.usage.reasoning.output_tokens']).toBeUndefined()
        expect(props['vercel.ai_gateway.user.id']).toBeUndefined()
    })

    it.each([
        ['a request on the customer provider key', { 'vercel.ai_gateway.credential.type': 'byok' }],
        ['a cost in another currency', { 'vercel.ai_gateway.cost.currency': 'EUR' }],
        ['a cost that is not a number', { 'vercel.ai_gateway.cost.total': 'n/a' }],
        ['a blank cost', { 'vercel.ai_gateway.cost.total': ' ' }],
    ])('leaves the cost to the estimate for %s', (_label, overrides) => {
        const props = convert('$ai_generation', rootSpan(overrides))

        expect(props['$ai_total_cost_usd']).toBeUndefined()
        expect(props['$ai_cost_passthrough']).toBeUndefined()
    })

    it('does not put a cost on a provider attempt span', () => {
        const props = convert('$ai_span', {
            'gen_ai.provider.name': 'openai',
            'gen_ai.response.model': 'gpt-example',
            'vercel.ai_gateway.attempt.id': 'att_example',
            'vercel.ai_gateway.cost.total': '0.00123',
        })

        expect(props['$ai_lib']).toBe('opentelemetry/vercel-ai-gateway')
        expect(props['$ai_total_cost_usd']).toBeUndefined()
    })
})
