import { HogFlowActionSchema } from './types'

describe('HogFlowActionSchema', () => {
    it.each([
        [
            'trigger',
            {
                id: 'trigger_node',
                name: 'Trigger',
                type: 'trigger',
                description: '',
                config: {
                    type: 'event',
                    filters: {
                        events: [{ id: '$pageview', name: '$pageview', type: 'events' }],
                    },
                },
            },
        ],
        [
            'exit',
            {
                id: 'exit_node',
                name: 'Exit',
                type: 'exit',
                description: '',
                config: { reason: 'Default exit' },
            },
        ],
        [
            'function',
            {
                id: 'action_function_abc123',
                name: 'Send webhook',
                type: 'function',
                description: '',
                config: { template_id: 'template-webhook', inputs: {} },
            },
        ],
        [
            'function_push with a UUIDT message category',
            {
                id: 'action_function_push_abc123',
                name: 'Send push',
                type: 'function_push',
                description: '',
                config: {
                    template_id: 'template-native-push',
                    message_category_id: '0192a1b2-c3d4-0000-8e5f-0a1b2c3d4e5f',
                    template_uuid: '0192a1b2-c3d4-0000-8e5f-0a1b2c3d4e60',
                    inputs: {},
                },
            },
        ],
        [
            'email_sandbox saved through the API with null message categories',
            {
                id: 'action_email_sandbox_abc123',
                name: 'Email',
                type: 'email_sandbox',
                description: '',
                config: {
                    message_category_id: null,
                    message_category_type: null,
                    inputs: {
                        email: {
                            templating: 'liquid',
                            value: { to: { email: '{{ person.properties.email }}' }, subject: 'Hello', text: 'Hi' },
                        },
                    },
                },
            },
        ],
        [
            'conditional_branch with filter groups',
            {
                id: 'action_conditional_branch_abc123',
                name: 'Branch',
                type: 'conditional_branch',
                description: '',
                config: {
                    conditions: [
                        {
                            filters: {
                                properties: {
                                    type: 'OR',
                                    values: [
                                        { type: 'AND', values: [{ key: 'plan', value: 'pro', type: 'person' }] },
                                        { type: 'AND', values: [{ key: 'id', value: 42, type: 'cohort' }] },
                                    ],
                                },
                            },
                        },
                    ],
                },
            },
        ],
    ])('validates %s action without created_at/updated_at', (_label, action) => {
        const result = HogFlowActionSchema.safeParse(action)
        expect(result.success).toBe(true)
    })

    it('preserves account assignment status in batch trigger filters', () => {
        const action = {
            id: 'trigger_node',
            name: 'Trigger',
            type: 'trigger',
            description: '',
            config: {
                type: 'batch',
                filters: {
                    audience_type: 'accounts',
                    properties: [],
                    assignment_status: 'assigned',
                },
            },
        }

        const result = HogFlowActionSchema.parse(action)

        expect(result).toMatchObject(action)
    })

    // A cleared HogFlowDuration input emits just the unit (e.g. "d") and clobbering that with a
    // permissive schema lets users activate a wait step with no real timeout, so the workflow could
    // wait indefinitely. These cases lock in that only real durations pass.
    const delayAction = (delay_duration: string): Record<string, unknown> => ({
        id: 'delay_node',
        name: 'Delay',
        type: 'delay',
        description: '',
        config: { delay_duration },
    })

    const waitAction = (max_wait_duration: string): Record<string, unknown> => ({
        id: 'wait_node',
        name: 'Wait',
        type: 'wait_until_condition',
        description: '',
        config: { condition: { filters: {} }, max_wait_duration },
    })

    it.each([
        ['3d', true],
        ['10m', true],
        ['1m', true],
        ['1h', true],
        ['30s', true],
        ['1.5h', true],
        ['0.5h', true],
        ['.5d', true],
        ['0.1m', true],
        ['d', false],
        ['h', false],
        ['m', false],
        ['s', false],
        ['', false],
        ['NaNd', false],
        ['3', false],
        ['3w', false],
        ['0m', false],
        ['0d', false],
        ['0.0h', false],
    ])('delay_duration %p → valid=%p', (duration, valid) => {
        expect(HogFlowActionSchema.safeParse(delayAction(duration)).success).toBe(valid)
    })

    // The API takes exactly one of the two delay modes. A config the editor calls valid but the API
    // rejects saves as a draft and then fails to activate, pointing at nothing visible on screen.
    const delayConfigAction = (config: Record<string, unknown>): Record<string, unknown> => ({
        id: 'delay_node',
        name: 'Delay',
        type: 'delay',
        description: '',
        config,
    })

    it.each([
        ['a duration alone', { delay_duration: '1d' }, true],
        ['a date alone', { delay_until: { expression: 'person.properties.expires_at' } }, true],
        ['a date with an offset', { delay_until: { expression: 'person.properties.x', offset: '-1d' } }, true],
        ['a date with a cap', { delay_until: { expression: 'person.properties.x' }, max_delay_duration: '7d' }, true],
        ['both modes', { delay_duration: '1d', delay_until: { expression: 'person.properties.x' } }, false],
        ['neither mode', {}, false],
        ['a date with no expression', { delay_until: { expression: '' } }, false],
        ['an offset in an unsupported unit', { delay_until: { expression: 'x', offset: '1w' } }, false],
        ['a cap that is not a duration', { delay_until: { expression: 'x' }, max_delay_duration: '7' }, false],
    ])('delay config with %s → valid=%p', (_label, config, valid) => {
        expect(HogFlowActionSchema.safeParse(delayConfigAction(config)).success).toBe(valid)
    })

    it.each([
        ['5m', true],
        ['2h', true],
        ['1d', true],
        ['30s', true],
        ['1.5h', true],
        ['d', false],
        ['h', false],
        ['m', false],
        ['', false],
        ['NaNd', false],
        ['0m', false],
        ['0d', false],
    ])('max_wait_duration %p → valid=%p', (duration, valid) => {
        expect(HogFlowActionSchema.safeParse(waitAction(duration)).success).toBe(valid)
    })

    // The message the user sees depends on which rule failed, and the order matters: an empty field must
    // read "Please enter a duration", not the technical format/min messages. delay_duration and
    // max_wait_duration share DURATION_STRING, so testing one covers both.
    it.each([
        ['', 'Please enter a duration'],
        ['m', 'Please enter a duration'],
        ['3', 'Duration must be a number followed by s, m, h, or d'],
        ['3w', 'Duration must be a number followed by s, m, h, or d'],
        ['0m', 'Duration must be greater than 0'],
    ])('delay_duration %p → message %p', (duration, message) => {
        const result = HogFlowActionSchema.safeParse(delayAction(duration))
        expect(result.success).toBe(false)
        if (!result.success) {
            const issue = result.error.issues.find((i) => i.path.at(-1) === 'delay_duration')
            expect(issue?.message).toBe(message)
        }
    })

    it('asks for at least one day when a time window has none', () => {
        const result = HogFlowActionSchema.safeParse({
            id: 'window_node',
            name: 'Time window',
            type: 'wait_until_time_window',
            description: '',
            config: { timezone: 'UTC', day: [], time: 'any' },
        })
        expect(result.error?.issues.map((issue) => issue.message)).toEqual(['Choose at least one day'])
    })

    it.each([
        [
            'a weight error on the arm that causes it',
            [100, 0],
            'clicks',
            [
                ['config.arms.0.weight', 'Each arm needs at least 1%'],
                ['config.arms.1.weight', 'Each arm needs at least 1%'],
            ],
        ],
        [
            'a missing goal under the goal',
            [50, 50],
            'conversion',
            [['config.goal', 'Add an event or a property to the goal']],
        ],
    ])('places %s', (_name, [control, challenger], metric, expected) => {
        const result = HogFlowActionSchema.safeParse({
            id: 'ab_node',
            name: 'A/B test',
            type: 'ab_test',
            description: '',
            config: {
                arms: [
                    { key: 'control', weight: control },
                    { key: 'challenger', weight: challenger },
                ],
                metric,
            },
        })
        expect(result.error?.issues.map(({ path, message }) => [path.join('.'), message])).toEqual(
            expect.arrayContaining(expected)
        )
    })

    it('accepts a published a/b test, which keeps only its experiment id', () => {
        const result = HogFlowActionSchema.safeParse({
            id: 'ab_node',
            name: 'A/B test',
            type: 'ab_test',
            description: '',
            config: { experiment_id: 7 },
        })
        expect(result.success).toBe(true)
    })
})
