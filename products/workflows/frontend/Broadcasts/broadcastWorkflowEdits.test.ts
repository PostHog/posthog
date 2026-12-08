import { AccessControlLevel } from '~/types'

import type {
    HogFlowApi,
    HogFlowBatchJobApi,
    HogFlowScheduleApi,
} from 'products/workflows/frontend/generated/api.schemas'

import {
    StoppableBroadcast,
    canEditInWizard,
    canMoveToDraft,
    isSentBroadcast,
    opensInWizard,
    sendNowDisabledReason,
} from './broadcastsLogic'
import {
    BroadcastABTest,
    DEFAULT_BROADCAST_CONVERSION,
    DEFAULT_BROADCAST_EMAIL,
    buildBroadcastPayload,
    readABTest,
} from './broadcastWizardLogic'

const trigger = (filters: Record<string, any> = { properties: [] }): Record<string, any> => ({
    id: 'trigger_node',
    type: 'trigger',
    name: 'Audience',
    config: { type: 'batch', filters },
})
const email = (to = '{{ person.properties.email }}'): Record<string, any> => ({
    id: 'email_1',
    type: 'function_email',
    name: 'Email',
    on_error: 'continue',
    config: { template_id: 'template-email', inputs: { email: { value: { to: { email: to } } }, extra: { value: 1 } } },
})
const push = (): Record<string, any> => ({
    id: 'email_1',
    type: 'function_push',
    name: 'Send push',
    config: { template_id: 'template-native-push', inputs: { title: { value: 'Hi' } } },
})
const exit = { id: 'exit_node', type: 'exit', name: 'Exit', config: {} }
const stepCondition = { properties: [{ key: 'plan', value: ['pro'], operator: 'exact', type: 'person' }] }
const edges = [
    { from: 'trigger_node', to: 'email_1', type: 'continue' },
    { from: 'email_1', to: 'exit_node', type: 'continue' },
]

describe('broadcast edits to broadcast-shaped workflows', () => {
    it.each([
        ['a person audience sent to each person', [trigger(), email(), exit], edges, true],
        ['an account audience', [trigger({ audience_type: 'accounts', properties: [] }), email(), exit], edges, false],
        ['a custom recipient expression', [trigger(), email('{{ inputs.owner_email }}'), exit], edges, true],
        ['a fixed recipient address', [trigger(), email('team@example.com'), exit], edges, true],
        ['a push notification', [trigger(), push(), exit], edges, true],
        ['an email and a push together', [trigger(), email(), push(), exit], edges, false],
        [
            'a trigger that skips the email',
            [trigger(), email(), exit],
            [{ from: 'trigger_node', to: 'exit_node' }],
            false,
        ],
        ['a second, disconnected exit', [trigger(), email(), exit, { ...exit, id: 'exit_2' }], edges, false],
        [
            'an extra path around the email',
            [trigger(), email(), exit],
            [...edges, { from: 'trigger_node', to: 'exit_node', type: 'continue' }],
            false,
        ],
        [
            'an A/B test on branches 1 and 2, where variant A has no branch 0',
            [trigger(), { id: 'ab', type: 'ab_test', config: {} }, email(), { ...email(), id: 'email_2' }, exit],
            [
                { from: 'trigger_node', to: 'ab', type: 'continue' },
                { from: 'ab', to: 'email_1', type: 'branch', index: 1 },
                { from: 'ab', to: 'email_2', type: 'branch', index: 2 },
                { from: 'email_1', to: 'exit_node', type: 'continue' },
                { from: 'email_2', to: 'exit_node', type: 'continue' },
            ],
            false,
        ],
    ])('opens %s in the wizard: %s', (_, actions, flowEdges, expected) => {
        expect(canEditInWizard(actions, flowEdges)).toBe(expected)
    })

    it.each<[string, HogFlowApi['status'], AccessControlLevel, boolean]>([
        ['a draft for an editor', 'draft', AccessControlLevel.Editor, true],
        ['a draft for a viewer', 'draft', AccessControlLevel.Viewer, false],
        ['a sent broadcast for an editor', 'active', AccessControlLevel.Editor, false],
    ])('opens %s in the wizard', (_, status, userAccessLevel, expected) => {
        const broadcast = { status, user_access_level: userAccessLevel, actions: [trigger(), email(), exit], edges }
        expect(opensInWizard(broadcast as unknown as HogFlowApi)).toBe(expected)
    })

    it.each<
        [
            string,
            HogFlowApi['status'],
            HogFlowScheduleApi['status'][],
            HogFlowBatchJobApi['status'][] | null,
            boolean,
            boolean,
        ]
    >([
        ['a scheduled broadcast', 'active', ['active'], [], false, true],
        ['a recurring broadcast between runs', 'active', ['active'], ['completed'], false, true],
        ['a broadcast whose schedule was paused', 'active', ['paused'], [], false, true],
        ['a broadcast sent right away', 'active', [], ['completed'], false, false],
        ['a broadcast whose launch never finished', 'active', [], [], false, true],
        ['a one-time broadcast that already sent', 'active', ['completed'], ['completed'], false, false],
        ['a one-time schedule that never started a run', 'active', ['completed'], [], false, true],
        ['a workflow with a sent one-time schedule and another', 'active', ['completed', 'active'], [], false, false],
        ['a broadcast mid-send', 'active', ['active'], ['active'], false, false],
        ['a broadcast with an older run still queued', 'active', ['active'], ['completed', 'queued'], false, false],
        ['a broadcast whose runs have not loaded', 'active', ['active'], null, false, false],
        ['a draft', 'draft', ['active'], [], false, false],
        ['a workflow the wizard cannot edit', 'active', ['active'], [], true, false],
    ])('lets %s be stopped: %s', (_, status, scheduleStatuses, jobStatuses, extraStep, expected) => {
        const broadcast: StoppableBroadcast = {
            status,
            schedules: scheduleStatuses.map((scheduleStatus) => ({ status: scheduleStatus })),
            actions: extraStep ? [trigger(), email(), exit, { ...exit, id: 'exit_2' }] : [trigger(), email(), exit],
            edges,
        }
        const jobs = jobStatuses === null ? null : jobStatuses.map((jobStatus) => ({ status: jobStatus }))
        expect(canMoveToDraft(broadcast, jobs)).toBe(expected)
    })

    it.each<
        [string, string | null, HogFlowScheduleApi['status'][], HogFlowBatchJobApi['status'][] | null, boolean | null]
    >([
        ['a broadcast that never ran', 'broadcasts', [], [], false],
        ['a broadcast that sent once', 'broadcasts', [], ['completed'], true],
        ['a broadcast whose only run failed', 'broadcasts', [], ['failed'], true],
        ['a one-time broadcast whose schedule fired', 'broadcasts', ['completed'], ['completed'], true],
        ['a recurring broadcast between runs', 'broadcasts', ['active'], ['completed'], false],
        ['a recurring broadcast paused by an audience edit', 'broadcasts', ['paused'], ['completed'], false],
        ['a recurring broadcast mid-send', 'broadcasts', ['active'], ['completed', 'active'], true],
        ['a broadcast whose runs have not loaded', 'broadcasts', [], null, null],
        ['a workflow shaped like a broadcast that ran', null, [], ['completed'], false],
    ])('treats %s as sent: %s', (_, originProduct, scheduleStatuses, jobStatuses, expected) => {
        const broadcast = {
            origin_product: originProduct,
            schedules: scheduleStatuses.map((scheduleStatus) => ({ status: scheduleStatus })),
        }
        const jobs = jobStatuses === null ? null : jobStatuses.map((jobStatus) => ({ status: jobStatus }))
        expect(isSentBroadcast(broadcast, jobs)).toBe(expected)
    })

    it.each<[string, string | null, HogFlowBatchJobApi['status'][] | null, boolean]>([
        ['a broadcast that never ran', 'broadcasts', [], true],
        ['a broadcast whose runs have not loaded', 'broadcasts', null, false],
        ['a recurring broadcast stopped between runs', 'broadcasts', ['completed'], false],
        ['a workflow shaped like a broadcast that ran', null, ['completed'], true],
    ])('offers Send now on %s: %s', (_, originProduct, jobStatuses, expected) => {
        const jobs = jobStatuses === null ? null : jobStatuses.map((jobStatus) => ({ status: jobStatus }))
        expect(sendNowDisabledReason(originProduct, jobs) === undefined).toBe(expected)
    })

    it.each([
        ['a workflow shaped like a broadcast', null],
        ['a workflow moved to broadcasts', 'broadcasts'],
    ])('saves the audience and email of %s into the existing steps without replacing them', (_, originProduct) => {
        const condition = { properties: [{ key: 'email', operator: 'is_set', type: 'person' }] }
        const existing = {
            origin_product: originProduct,
            actions: [
                trigger({ properties: [], cohort_hint: 'kept', filter_test_accounts: true }),
                { ...email(), filters: condition },
                exit,
            ],
            edges,
        } as unknown as HogFlowApi

        const payload = buildBroadcastPayload({
            name: 'Renamed',
            audienceProperties: [{ key: 'plan', value: 'pro', operator: 'exact', type: 'person' }] as any,
            goalEnabled: false,
            conversion: DEFAULT_BROADCAST_CONVERSION,
            email: { ...DEFAULT_BROADCAST_EMAIL, subject: 'New subject' },
            emailRateLimit: null,
            broadcast: existing,
        })

        expect(payload).not.toHaveProperty('origin_product')
        expect(payload.edges).toEqual(edges)
        expect(payload.actions.map((action: any) => [action.id, action.name])).toEqual([
            ['trigger_node', 'Audience'],
            ['email_1', 'Email'],
            ['exit_node', 'Exit'],
        ])
        expect(payload.actions[0].config.filters).toEqual({
            properties: [{ key: 'plan', value: 'pro', operator: 'exact', type: 'person' }],
            cohort_hint: 'kept',
            filter_test_accounts: true,
        })
        expect(payload.actions[1].filters).toEqual(condition)
        expect(payload.actions[1].on_error).toBe('continue')
        expect(payload.actions[1].config.inputs.extra).toEqual({ value: 1 })
        expect(payload.actions[1].config.inputs.email.value.subject).toBe('New subject')
    })

    it.each([
        ['a new broadcast', null],
        ['a workflow shaped like a broadcast', { origin_product: null, actions: [trigger(), email(), exit], edges }],
    ])('saves the message category, tracking and UTM tags onto the email step of %s', (_, existing) => {
        const payload = buildBroadcastPayload({
            name: 'Newsletter',
            audienceProperties: [],
            goalEnabled: false,
            conversion: DEFAULT_BROADCAST_CONVERSION,
            email: DEFAULT_BROADCAST_EMAIL,
            emailRateLimit: null,
            emailSettings: {
                messageCategoryId: 'cat-1',
                messageCategoryType: 'marketing',
                trackingEnabled: false,
                runLinkTagEnabled: false,
                utmTagsEnabled: true,
                skipFrequencyCap: true,
                utmParams: { utm_campaign: '{{ person.properties.plan }}' },
            },
            broadcast: existing as unknown as HogFlowApi | null,
        })

        const emailStep = payload.actions.find((action: any) => action.type === 'function_email')
        expect(emailStep.config).toMatchObject({
            message_category_id: 'cat-1',
            message_category_type: 'marketing',
            tracking_enabled: false,
            run_link_tag_enabled: false,
            utm_tags_enabled: true,
            skip_frequency_cap: true,
            utm_params: { utm_campaign: '{{ person.properties.plan }}' },
        })
    })

    it.each([
        [
            'email to push',
            [trigger(), { ...email(), filters: stepCondition }, exit],
            'push',
            null,
            {
                type: 'function_push',
                config: {
                    inputs: {
                        channels: { value: [7] },
                        title: { value: 'Hello {{ person.properties.name }}', templating: 'liquid' },
                    },
                },
            },
        ],
        [
            'push to email',
            [trigger(), { ...push(), filters: stepCondition }, exit],
            'email',
            { count: 10, period: 'minute' },
            { type: 'function_email', config: { inputs: { email: { value: { subject: 'Hello' } } } } },
        ],
    ] as const)(
        'replaces the message step under the same id when switching %s',
        (_, actions, channel, rateLimit, messageStep) => {
            const payload = buildBroadcastPayload({
                name: 'Launch',
                audienceProperties: [],
                goalEnabled: false,
                conversion: DEFAULT_BROADCAST_CONVERSION,
                email: { ...DEFAULT_BROADCAST_EMAIL, subject: 'Hello' },
                emailRateLimit: { count: 10, period: 'minute' } as any,
                channel,
                push: { channels: [7], title: 'Hello {{ person.properties.name }}', body: '' },
                broadcast: { actions, edges } as unknown as HogFlowApi,
            })

            expect(payload.edges).toEqual(edges)
            expect(payload.actions.map((action: any) => action.id)).toEqual(['trigger_node', 'email_1', 'exit_node'])
            expect(payload.actions[1]).toMatchObject({ ...messageStep, filters: stepCondition })
            expect(payload.email_sending_rate_limit).toEqual(rateLimit)
        }
    )

    it('keeps the push inputs the wizard does not edit, such as a custom recipient or saved data keys', () => {
        const customized = {
            ...push(),
            config: {
                template_id: 'template-native-push',
                inputs: {
                    distinctId: { value: '{person.properties.device_owner}' },
                    title: { value: 'Old {person.properties.name}' },
                    data: {
                        value: { url: 'myapp://old', campaign: '{{ person.properties.plan }}' },
                        templating: 'liquid',
                    },
                    ios_sound: { value: 'chime' },
                },
            },
        }
        const payload = buildBroadcastPayload({
            name: 'Launch',
            audienceProperties: [],
            goalEnabled: false,
            conversion: DEFAULT_BROADCAST_CONVERSION,
            email: DEFAULT_BROADCAST_EMAIL,
            emailRateLimit: null,
            channel: 'push',
            push: { channels: [7], title: 'New', body: '' },
            broadcast: { actions: [trigger(), customized, exit], edges } as unknown as HogFlowApi,
        })

        expect(payload.actions[1].config.inputs).toEqual({
            distinctId: { value: '{person.properties.device_owner}' },
            channels: { value: [7] },
            title: { value: 'New', templating: 'hog' },
            body: { value: '', templating: 'liquid' },
            data: {
                value: { url: 'myapp://old', campaign: '{{ person.properties.plan }}' },
                templating: 'liquid',
            },
            ios_sound: { value: 'chime' },
        })
    })

    it('adds an A/B test the wizard can read back and edit, and removes it again', () => {
        const abTest: BroadcastABTest = {
            email: { ...DEFAULT_BROADCAST_EMAIL, subject: 'Variant B subject', html: '<p>B</p>' },
            metric: 'clicks',
            deadlineHours: 6,
            mode: 'pilot',
        }
        const save = (
            broadcast: Record<string, any>,
            test: BroadcastABTest | null,
            subject = 'Variant A subject'
        ): Record<string, any> =>
            buildBroadcastPayload({
                name: 'Launch',
                audienceProperties: [],
                goalEnabled: false,
                conversion: DEFAULT_BROADCAST_CONVERSION,
                email: { ...DEFAULT_BROADCAST_EMAIL, subject },
                emailRateLimit: null,
                broadcast: broadcast as unknown as HogFlowApi,
                abTest: test,
            })
        const sensitiveEmail = { ...email(), config: { ...email().config, sensitive: true } }

        const withTest = save({ actions: [trigger(), sensitiveEmail, exit], edges }, abTest)
        expect(canEditInWizard(withTest.actions, withTest.edges)).toBe(true)
        expect(readABTest(withTest as unknown as HogFlowApi)).toMatchObject({
            ...abTest,
            email: { subject: 'Variant B subject' },
        })
        expect(withTest.actions.filter((action: any) => action.config?.sensitive).length).toBe(2)

        // A second save keeps variant B's own email, and a goal saved on the test, while variant A changes.
        const goal = { events: [{ filters: { events: [{ id: 'purchase' }] } }] }
        withTest.actions[1].config = { ...withTest.actions[1].config, metric: 'conversion', goal }
        const resaved = save(withTest, { ...abTest, metric: 'conversion' }, 'New variant A subject')
        expect(readABTest(resaved as unknown as HogFlowApi)?.email.subject).toBe('Variant B subject')
        expect(resaved.actions[1].config.goal).toEqual(goal)

        const withoutTest = save(withTest, null)
        expect(withoutTest.actions.map((action: any) => action.id)).toEqual(['trigger_node', 'email_1', 'exit_node'])
        expect(withoutTest.edges).toEqual(edges)
    })
})
