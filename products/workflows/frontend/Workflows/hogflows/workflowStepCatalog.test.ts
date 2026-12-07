import { FEATURE_FLAGS } from 'lib/constants'

import type { HogFunctionTemplateType } from '~/types'

import type { HogFlowAction } from './types'
import {
    customStepName,
    destinationSteps,
    StepCatalogContext,
    stepKindName,
    workflowStepSections,
} from './workflowStepCatalog'

const mainEnvironment = { id: 1, project_id: 1 }

const listed = (context: Partial<StepCatalogContext>): Record<string, string[]> =>
    Object.fromEntries(
        workflowStepSections({
            featureFlags: {},
            currentTeam: mainEnvironment,
            isRowScopedTrigger: false,
            trigger: { type: 'event', filters: {} },
            ...context,
        }).map((section) => [section.title, section.steps.map((step) => step.name)])
    )

describe('workflowStepCatalog', () => {
    it('lists every step a workflow can always add, in the order the step picker shows them', () => {
        expect(listed({})).toEqual({
            Dispatch: ['Email', 'SMS', 'Slack', 'Webhook'],
            AI: ['Create AI task', 'Call MCP tool', 'Run scout', 'Replay Vision'],
            Delays: ['Delay', 'Time window', 'Wait until'],
            'Audience split': ['Conditional branch', 'Cohort branch'],
            'PostHog actions': [
                'Set variable',
                'Capture event',
                'Update person property',
                'Set group property',
                'Add to static cohort',
                'Opt out of messages',
            ],
            Support: ['Get ticket', 'Update ticket', 'Send message'],
        })
    })

    it.each([
        {
            name: 'adds the classify step behind its flag',
            context: { featureFlags: { [FEATURE_FLAGS.WORKFLOW_CLASSIFY_ACTION]: true } },
            ai: ['Create AI task', 'Call MCP tool', 'Run scout', 'Classify with AI', 'Replay Vision'],
        },
        {
            name: 'leaves the main-environment steps out of another environment',
            context: { currentTeam: { id: 2, project_id: 1 } },
            ai: ['Create AI task'],
        },
        {
            name: 'leaves the main-environment steps out while the team loads',
            context: { currentTeam: null },
            ai: ['Create AI task'],
        },
    ])('$name', ({ context, ai }) => {
        expect(listed(context).AI).toEqual(ai)
    })

    it.each([
        { trigger: { type: 'event', filters: {} }, abTest: true },
        { trigger: { type: 'batch', filters: { audience_type: 'persons' } }, abTest: true },
        { trigger: { type: 'batch', filters: { audience_type: 'accounts' } }, abTest: false },
        { trigger: { type: 'schedule' }, abTest: false },
    ] as { trigger: StepCatalogContext['trigger']; abTest: boolean }[])(
        'adds the A/B test step behind its flag only when every run has a person: %o',
        ({ trigger, abTest }) => {
            const featureFlags = { [FEATURE_FLAGS.WORKFLOWS_AB_TESTS]: true }

            expect(listed({ featureFlags, trigger })['Audience split'].includes('A/B test')).toBe(abTest)
        }
    )

    it('offers no step that needs a person to a workflow that runs on warehouse rows', () => {
        const sections = listed({ isRowScopedTrigger: true })

        expect([sections.Delays, sections['Audience split']]).toEqual([
            ['Delay', 'Time window'],
            ['Conditional branch'],
        ])
    })

    it('keeps destinations that are already a step of their own out of the destination list', () => {
        const template = (id: string, name: string): HogFunctionTemplateType =>
            ({ id, name, type: 'destination', status: 'stable', description: '' }) as HogFunctionTemplateType

        const steps = destinationSteps([template('template-slack', 'Slack'), template('template-hubspot', 'HubSpot')])

        expect(steps.map((step) => step.name)).toEqual(['HubSpot'])
    })

    it.each([
        ['a conditional branch', { type: 'conditional_branch', config: {} }, 'Conditional branch'],
        ['a wait for a condition', { type: 'wait_until_condition', config: {} }, 'Wait until'],
        ['a Slack step', { type: 'function', config: { template_id: 'template-slack' } }, 'Slack'],
        [
            'a Slack step that messages a team member',
            { type: 'function', config: { template_id: 'template-posthog-slack-dm-team-member' } },
            'Slack',
        ],
        [
            'a ticket reply',
            { type: 'function', config: { template_id: 'template-posthog-send-ticket-message' } },
            'Send message',
        ],
        [
            'a Replay Vision step',
            { type: 'function', config: { template_id: 'template-posthog-replay-vision' } },
            'Replay Vision',
        ],
        ['an email from the sandbox sender', { type: 'email_sandbox', config: { inputs: {} } }, 'Email'],
        [
            'a destination it does not list',
            { type: 'function', config: { template_id: 'template-hubspot' } },
            undefined,
        ],
    ])('names %s the way the step picker does', (_, action, name) => {
        expect(stepKindName(action as HogFlowAction)).toBe(name)
    })

    it.each([
        ['keeps a name someone gave the step', 'Nudge trial users', [], 'Nudge trial users'],
        ['skips the name the step picker gave it', 'Delay', [], undefined],
        ['skips the name of the destination it runs', 'HubSpot', ['HubSpot'], undefined],
        ['skips a name the caption already shows', 'Wait 1 day', ['Wait 1 day'], undefined],
        ['skips an empty name', '  ', [], undefined],
    ])('%s', (_, name, shownElsewhere, expected) => {
        const action = { type: 'delay', name, config: { delay_duration: '1h' } } as HogFlowAction

        expect(customStepName(action, shownElsewhere)).toBe(expected)
    })
})
