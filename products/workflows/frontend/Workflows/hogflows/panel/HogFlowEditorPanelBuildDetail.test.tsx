import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { BindLogic, Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { lemonToast } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { optOutCategoriesLogic } from '../../../OptOuts/optOutCategoriesLogic'
import { workflowLogic } from '../../workflowLogic'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlow } from '../types'
import { HogFlowEditorPanelBuildDetail } from './HogFlowEditorPanelBuildDetail'

const WORKFLOW_ID = 'wf-transactional-category'
const EMAIL_NODE_ID = 'transactional_email'

const transactionalEmailWorkflow = (
    messageCategoryId: string | null,
    stepConfig: Record<string, boolean> = {}
): HogFlow => ({
    id: WORKFLOW_ID,
    name: 'Usage spike detected',
    actions: [
        {
            id: 'trigger_node',
            type: 'trigger',
            name: 'Trigger',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: { type: 'api' },
        } as HogFlow['actions'][number],
        {
            id: EMAIL_NODE_ID,
            type: 'function_email',
            name: 'Usage spike detected',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: {
                template_id: 'template-email',
                message_category_id: messageCategoryId,
                message_category_type: 'transactional',
                ...stepConfig,
                inputs: {
                    email: {
                        templating: 'liquid',
                        value: {
                            to: { email: '{{ event.properties.to | raw }}' },
                            from: { integrationId: 42 },
                            subject: 'Your usage spiked',
                            text: 'Usage spiked',
                        },
                    },
                },
            },
        },
        {
            id: 'exit_node',
            type: 'exit',
            name: 'Exit',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: { reason: 'Default exit' },
        },
    ],
    edges: [
        { from: 'trigger_node', to: EMAIL_NODE_ID, type: 'continue' },
        { from: EMAIL_NODE_ID, to: 'exit_node', type: 'continue' },
    ],
    conversion: { filters: [] },
    exit_condition: 'exit_only_at_end',
    version: 1,
    status: 'active',
    team_id: 1,
    trigger: { type: 'api' } as HogFlow['trigger'],
    created_at: '2026-11-01T00:00:00.000Z',
    updated_at: '2026-11-01T00:00:00.000Z',
})

const categories = [
    { id: 'cat-newsletter', key: 'newsletter', name: 'Newsletter', category_type: 'marketing' },
    { id: 'cat-billing', key: 'billing', name: 'Billing', category_type: 'transactional' },
]

const emailStepMocks = (
    messageCategoryId: string | null,
    stepConfig: Record<string, boolean> = {}
): Parameters<typeof useMocks>[0] => ({
    get: {
        '/api/environments/:team_id/hog_flows/:id/': transactionalEmailWorkflow(messageCategoryId, stepConfig),
        '/api/projects/:team_id/hog_function_templates/': () => new Promise(() => {}),
        '/api/environments/:team_id/messaging_categories/': { results: categories, count: 2, next: null },
    },
})

async function renderEmailStep(): Promise<ReturnType<typeof render>> {
    initKeaTests()
    const props = { id: WORKFLOW_ID }
    logic = workflowLogic(props)
    logic.mount()
    await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
    const editorLogic = hogFlowEditorLogic(props)
    editorLogic.mount()
    await expectLogic(optOutCategoriesLogic()).toDispatchActions(['loadCategoriesSuccess'])
    editorLogic.actions.setSelectedNodeId(EMAIL_NODE_ID)

    return render(
        <Provider>
            <BindLogic logic={workflowLogic} props={props}>
                <BindLogic logic={hogFlowEditorLogic} props={props}>
                    <HogFlowEditorPanelBuildDetail />
                </BindLogic>
            </BindLogic>
        </Provider>
    )
}

const SLACK_WORKFLOW_ID = 'wf-slack-step'
const SLACK_NODE_ID = 'slack_step'

const REPLY_NODE_ID = 'slack_reply'

const slackReplyStep = (): HogFlow['actions'][number] =>
    ({
        id: REPLY_NODE_ID,
        type: 'function',
        name: 'Reply in thread',
        description: '',
        created_at: 0,
        updated_at: 0,
        config: {
            template_id: 'template-slack',
            inputs: {
                channel: { value: 'C123' },
                thread_ts: { value: '{variables.slack_ts}' },
                text: { value: 'Following up' },
            },
        },
    }) as HogFlow['actions'][number]

const slackStepWorkflow = (withReply = false): HogFlow => ({
    ...transactionalEmailWorkflow(null),
    id: SLACK_WORKFLOW_ID,
    actions: [
        transactionalEmailWorkflow(null).actions[0],
        {
            id: SLACK_NODE_ID,
            type: 'function',
            name: 'Post to Slack',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: {
                template_id: 'template-slack',
                inputs: { channel: { value: 'C123' }, text: { value: 'Ticket needs you' } },
            },
            output_variable: { key: 'slack_ts', result_path: 'ts' },
        } as HogFlow['actions'][number],
        ...(withReply ? [slackReplyStep()] : []),
        transactionalEmailWorkflow(null).actions[2],
    ],
    edges: withReply
        ? [
              { from: 'trigger_node', to: SLACK_NODE_ID, type: 'continue' },
              { from: SLACK_NODE_ID, to: REPLY_NODE_ID, type: 'continue' },
              { from: REPLY_NODE_ID, to: 'exit_node', type: 'continue' },
          ]
        : [
              { from: 'trigger_node', to: SLACK_NODE_ID, type: 'continue' },
              { from: SLACK_NODE_ID, to: 'exit_node', type: 'continue' },
          ],
})

const slackTemplate = (
    id: string,
    name: string,
    inputLabel: string,
    inputKey: string,
    description: string | undefined,
    message: Record<string, unknown>
): Record<string, unknown> => ({
    id,
    name,
    type: 'destination',
    inputs_schema: [
        { key: inputKey, type: 'string', label: inputLabel, required: true, description },
        { key: 'text', type: 'string', secret: false, hidden: false, ...message },
    ],
})

const TEAM_MEMBER_DESCRIPTION =
    'Email address or PostHog user ID of the person to message. They must be a member of this project. You can use variables, for example {variables.ticket_assignee.user.email} after a Get ticket step. If the value is empty, the step finishes without sending.'

let savedWorkflows: Record<string, unknown>[] = []

const slackStepMocks = ({
    withReply = false,
    teamMemberTemplateStatus = 200,
}: { withReply?: boolean; teamMemberTemplateStatus?: number } = {}): Parameters<typeof useMocks>[0] => ({
    get: {
        '/api/environments/:team_id/hog_flows/:id/': slackStepWorkflow(withReply),
        '/api/projects/:team_id/hog_function_templates/': {
            results: [
                slackTemplate('template-slack', 'Slack', 'Channel to post to', 'channel', undefined, {
                    label: 'Plain text message',
                    required: false,
                }),
            ],
            count: 2,
        },
        '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': () =>
            teamMemberTemplateStatus === 200
                ? [
                      200,
                      slackTemplate(
                          'template-posthog-slack-dm-team-member',
                          'Message team member on Slack',
                          'Team member',
                          'recipient',
                          TEAM_MEMBER_DESCRIPTION,
                          { label: 'Message', required: true }
                      ),
                  ]
                : [teamMemberTemplateStatus, { detail: 'Service unavailable' }],
        '/api/environments/:team_id/messaging_categories/': { results: [], count: 0, next: null },
    },
    patch: {
        '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
            const body = (await request.json()) as Record<string, unknown>
            savedWorkflows.push(body)
            return [200, { ...slackStepWorkflow(withReply), ...body }]
        },
    },
})

function renderSlackStep(): ReturnType<typeof render> {
    initKeaTests()
    featureFlagLogic.mount()
    featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION], {
        [FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION]: true,
    })
    const props = { id: SLACK_WORKFLOW_ID }
    logic = workflowLogic(props)
    logic.mount()
    const editorLogic = hogFlowEditorLogic(props)
    editorLogic.mount()
    editorLogic.actions.setSelectedNodeId(SLACK_NODE_ID)

    return render(
        <Provider>
            <BindLogic logic={workflowLogic} props={props}>
                <BindLogic logic={hogFlowEditorLogic} props={props}>
                    <HogFlowEditorPanelBuildDetail />
                </BindLogic>
            </BindLogic>
        </Provider>
    )
}

let logic: ReturnType<typeof workflowLogic.build>

describe('HogFlowEditorPanelBuildDetail', () => {
    beforeEach(() => {
        savedWorkflows = []
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        jest.useRealTimers()
        jest.restoreAllMocks()
    })

    it.each([
        ['names the type of a transactional step saved without a category', null, 'Transactional, no category'],
        ['shows the chosen category of a transactional step', 'cat-billing', 'Billing'],
    ])('message category: %s', async (_, messageCategoryId, shown) => {
        useMocks(emailStepMocks(messageCategoryId))
        await renderEmailStep()

        expect(screen.getByText('Message category')).toBeInTheDocument()
        expect(screen.getByText(shown)).toBeInTheDocument()
        expect(screen.queryByText('Select message type')).not.toBeInTheDocument()
    })

    it('turns off connecting clicks to sessions for this email', async () => {
        useMocks(emailStepMocks('cat-billing'))
        const { container } = await renderEmailStep()

        fireEvent.click(container.querySelector('[data-attr="workflow-email-run-link-tag-toggle"]') as HTMLElement)

        const emailStep = logic.values.workflow.actions.find((action) => action.id === EMAIL_NODE_ID)
        expect(emailStep?.config).toMatchObject({ run_link_tag_enabled: false })
    })

    it.each([
        ['while tracking is off', {}, true],
        ['on a step saved as sensitive', { sensitive: true }, false],
        ['on a step with link click tracking off', { click_tracking_enabled: false }, false],
    ])('hides the connect clicks to sessions switch %s', async (_, stepConfig, turnTrackingOff) => {
        useMocks(emailStepMocks('cat-billing', stepConfig))
        const { container } = await renderEmailStep()

        if (turnTrackingOff) {
            fireEvent.click(container.querySelector('[data-attr="workflow-email-tracking-toggle"]') as HTMLElement)
        }

        expect(container.querySelector('[data-attr="workflow-email-tracking-toggle"]')).toBeInTheDocument()
        expect(container.querySelector('[data-attr="workflow-email-run-link-tag-toggle"]')).not.toBeInTheDocument()
    })

    it('switching a Slack step to a team member shows the recipient field and drops the channel step output rows', async () => {
        useMocks(slackStepMocks())
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        fireEvent.click(screen.getByText('Output variables'))
        expect(screen.getByText('slack_ts')).toBeInTheDocument()
        expect(screen.getByDisplayValue('ts')).toBeInTheDocument()

        fireEvent.click(screen.getByText('Team member'))

        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        expect(screen.queryByText('Template not found!')).not.toBeInTheDocument()
        fireEvent.click(screen.getByText('Add mapping'))
        expect(screen.queryByText('slack_ts')).not.toBeInTheDocument()
        expect(screen.queryByDisplayValue('ts')).not.toBeInTheDocument()
        expect(screen.getAllByText('Variable')).toHaveLength(1)
    }, 20000)

    const slackStepSaved = (): Record<string, unknown> | undefined =>
        (savedWorkflows[0]?.actions as Record<string, unknown>[] | undefined)?.find(
            (action) => action.id === SLACK_NODE_ID
        )

    it('saves a Slack step switched to a team member as a team member step that keeps its message', async () => {
        useMocks(slackStepMocks())
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        jest.useFakeTimers()

        fireEvent.click(screen.getByText('Team member'))
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        await jest.advanceTimersByTimeAsync(3500)

        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedWorkflows[0]).toMatchObject({ stage_draft: true })
        expect(slackStepSaved()).toMatchObject({
            config: {
                template_id: 'template-posthog-slack-dm-team-member',
                inputs: { text: { value: 'Ticket needs you' } },
            },
            output_variable: null,
        })
    }, 20000)

    it('leaves a Slack step and its draft untouched when the team member template fails to load', async () => {
        const toastError = jest.spyOn(lemonToast, 'error')
        useMocks(slackStepMocks({ teamMemberTemplateStatus: 503 }))
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        jest.useFakeTimers()

        fireEvent.click(screen.getByText('Team member'))
        await waitFor(() =>
            expect(toastError).toHaveBeenCalledWith(
                expect.stringContaining("Couldn't switch this step to a team member")
            )
        )
        await jest.advanceTimersByTimeAsync(3500)

        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(logic.values.workflow.actions.find((action) => action.id === SLACK_NODE_ID)).toMatchObject({
            config: { template_id: 'template-slack', inputs: { channel: { value: 'C123' } } },
            output_variable: { key: 'slack_ts', result_path: 'ts' },
        })
    }, 20000)

    it('keeps a Slack step on its channel while a later step replies in the thread it starts', async () => {
        const toastError = jest.spyOn(lemonToast, 'error')
        useMocks(slackStepMocks({ withReply: true }))
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        jest.useFakeTimers()

        fireEvent.click(screen.getByText('Team member'))
        await jest.advanceTimersByTimeAsync(3500)

        expect(toastError).toHaveBeenCalledWith(expect.stringContaining('"Reply in thread" uses {variables.slack_ts}'))
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(logic.values.workflow.actions.find((action) => action.id === SLACK_NODE_ID)).toMatchObject({
            config: { template_id: 'template-slack' },
            output_variable: { key: 'slack_ts', result_path: 'ts' },
        })
    }, 20000)
})
