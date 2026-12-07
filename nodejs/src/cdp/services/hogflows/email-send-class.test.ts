import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'

import {
    LEGACY_TRANSACTIONAL_EMAIL_CUTOFF,
    TRANSACTIONAL_EMAIL_ACTION_ID,
    withServerEmailSendClass,
} from './email-send-class'

const DAY_MS = 24 * 60 * 60 * 1000
const BEFORE_CUTOFF = new Date(LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() - DAY_MS).toISOString()
const AFTER_CUTOFF = new Date(LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() + DAY_MS).toISOString()

const eventsFilter = (...ids: string[]) => ids.map((id) => ({ id, type: 'events' }))
const triggers = {
    event: { type: 'event', filters: { events: eventsFilter('$pageview') } },
    supportEvent: { type: 'event', filters: { events: eventsFilter('$conversation_message_sent') } },
    supportInternalEvent: {
        type: 'internal-event',
        filters: { source: 'internal-events', events: eventsFilter('$conversation_message_sent') },
    },
    mixedInternalEvent: {
        type: 'internal-event',
        filters: {
            source: 'internal-events',
            events: eventsFilter('$conversation_message_sent', '$slack_message_received'),
        },
    },
    batch: { type: 'batch', filters: { properties: [] } },
    schedule: { type: 'schedule' },
    api: { type: 'api' },
} satisfies Record<string, HogFlow['trigger']>

type FlowShape = {
    trigger: keyof typeof triggers
    createdAt?: string
    originProduct?: string
    stepId?: string
    stepType?: 'function_email' | 'function' | 'email_sandbox'
}

const flowClaimingTransactional = ({
    trigger,
    createdAt,
    originProduct,
    stepId = 'email',
    stepType = 'function_email',
}: FlowShape): HogFlow => {
    const builder = new FixtureHogFlowBuilder().withOriginProduct(originProduct ?? null).withWorkflow({
        actions: {
            trigger: { type: 'trigger', config: triggers[trigger] },
            [stepId]:
                stepType !== 'email_sandbox'
                    ? {
                          type: stepType,
                          config: { template_id: 'template-email', inputs: {}, message_category_type: 'transactional' },
                      }
                    : {
                          type: 'email_sandbox',
                          config: {
                              message_category_type: 'transactional',
                              inputs: { email: { value: { to: { email: 'a@example.com' }, subject: 'Hi' } } },
                          },
                      },
        },
        edges: [{ from: 'trigger', to: stepId, type: 'continue' }],
    })
    return createdAt ? builder.withCreatedAt(createdAt).build() : builder.build()
}

const categoryOfStep = (flow: HogFlow, stepId: string): unknown => {
    const step = flow.actions.find((action) => action.id === stepId)
    return step && 'config' in step ? (step.config as { message_category_type?: string }).message_category_type : null
}

describe('withServerEmailSendClass', () => {
    it.each<[string, 'transactional' | 'marketing', FlowShape]>([
        [
            'an event-triggered flow created after the cutoff',
            'marketing',
            { trigger: 'event', createdAt: AFTER_CUTOFF },
        ],
        [
            'an event-triggered flow created before the cutoff',
            'transactional',
            { trigger: 'event', createdAt: BEFORE_CUTOFF },
        ],
        ['a flow with no creation time, like an unsaved test run', 'marketing', { trigger: 'event' }],
        [
            'a broadcast created before the cutoff',
            'marketing',
            { trigger: 'event', createdAt: BEFORE_CUTOFF, originProduct: 'broadcasts' },
        ],
        ['a batch flow created before the cutoff', 'marketing', { trigger: 'batch', createdAt: BEFORE_CUTOFF }],
        ['a scheduled flow created before the cutoff', 'marketing', { trigger: 'schedule', createdAt: BEFORE_CUTOFF }],
        [
            'a flow triggered by internal support events only',
            'transactional',
            { trigger: 'supportInternalEvent', createdAt: AFTER_CUTOFF },
        ],
        [
            'a flow triggered by a support and a non-support internal event',
            'marketing',
            { trigger: 'mixedInternalEvent', createdAt: AFTER_CUTOFF },
        ],
        [
            'a flow triggered by a support event name on the public analytics stream',
            'marketing',
            { trigger: 'supportEvent', createdAt: AFTER_CUTOFF },
        ],
        [
            'a sandbox email step created after the cutoff',
            'marketing',
            { trigger: 'event', createdAt: AFTER_CUTOFF, stepType: 'email_sandbox' },
        ],
        [
            'a generic function step that runs the email template',
            'marketing',
            { trigger: 'event', createdAt: AFTER_CUTOFF, stepType: 'function' },
        ],
        [
            'the transactional API step',
            'transactional',
            {
                trigger: 'api',
                createdAt: AFTER_CUTOFF,
                originProduct: 'transactional_emails',
                stepId: TRANSACTIONAL_EMAIL_ACTION_ID,
            },
        ],
        [
            'the transactional API step of a template key',
            'transactional',
            {
                trigger: 'api',
                createdAt: AFTER_CUTOFF,
                originProduct: 'transactional_email_keys',
                stepId: TRANSACTIONAL_EMAIL_ACTION_ID,
            },
        ],
        [
            'a transactional API origin on an event trigger',
            'marketing',
            { trigger: 'event', createdAt: AFTER_CUTOFF, originProduct: 'transactional_emails' },
        ],
        [
            'an API trigger and the reserved step id without the transactional API origin',
            'marketing',
            { trigger: 'api', createdAt: AFTER_CUTOFF, stepId: TRANSACTIONAL_EMAIL_ACTION_ID },
        ],
        [
            'a transactional API origin and API trigger on another step id',
            'marketing',
            { trigger: 'api', createdAt: AFTER_CUTOFF, originProduct: 'transactional_emails' },
        ],
    ])('sends a transactional claim in %s as %s', (_name, expected, shape) => {
        const flow = flowClaimingTransactional(shape)

        expect(categoryOfStep(withServerEmailSendClass(flow), shape.stepId ?? 'email')).toBe(expected)
    })

    it('classifies each step of a mixed support flow on its own', () => {
        const flow = new FixtureHogFlowBuilder()
            .withCreatedAt(AFTER_CUTOFF)
            .withWorkflow({
                actions: {
                    trigger: { type: 'trigger', config: triggers.supportInternalEvent },
                    reply: {
                        type: 'function_email',
                        config: { template_id: 'template-email', inputs: {}, message_category_type: 'transactional' },
                    },
                    newsletter: {
                        type: 'function_email',
                        config: { template_id: 'template-email', inputs: {}, message_category_type: 'marketing' },
                    },
                    upsell: { type: 'function_email', config: { template_id: 'template-email', inputs: {} } },
                },
                edges: [],
            })
            .build()

        const classified = withServerEmailSendClass(flow)

        expect(['reply', 'newsletter', 'upsell'].map((id) => categoryOfStep(classified, id))).toEqual([
            'transactional',
            'marketing',
            undefined,
        ])
    })

    it('classifies a test run by the stored trigger, not the submitted one', () => {
        const stored = flowClaimingTransactional({ trigger: 'event', createdAt: AFTER_CUTOFF })
        const submitted = flowClaimingTransactional({ trigger: 'supportInternalEvent', createdAt: AFTER_CUTOFF })

        expect(categoryOfStep(withServerEmailSendClass(submitted, stored), 'email')).toBe('marketing')
    })

    it('keeps the claim of the step whose category Django verified against a saved template', () => {
        const unsaved = flowClaimingTransactional({ trigger: 'event', stepType: 'email_sandbox' })

        expect(categoryOfStep(withServerEmailSendClass(unsaved, {}, 'email'), 'email')).toBe('transactional')
    })

    it('sends the claim of a stored step with no id as marketing when no step was verified', () => {
        const flow = flowClaimingTransactional({ trigger: 'event', createdAt: AFTER_CUTOFF })
        const email = {
            ...flow.actions.find((action) => action.id === 'email'),
            id: undefined,
        } as unknown as HogFlowAction

        const [classified] = withServerEmailSendClass({ ...flow, actions: [email] }).actions

        expect((classified.config as { message_category_type?: string }).message_category_type).toBe('marketing')
    })

    it('leaves the flow it is given unchanged, because callers pass the cached flow', () => {
        const flow = flowClaimingTransactional({ trigger: 'event', createdAt: AFTER_CUTOFF })

        withServerEmailSendClass(flow)

        expect(categoryOfStep(flow, 'email')).toBe('transactional')
    })
})
