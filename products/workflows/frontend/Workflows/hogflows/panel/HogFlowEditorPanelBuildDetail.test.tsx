import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic, Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { optOutCategoriesLogic } from '../../../OptOuts/optOutCategoriesLogic'
import { WorkflowActions } from '../../WorkflowActions'
import { workflowLogic } from '../../workflowLogic'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlow } from '../types'
import { HogFlowEditorPanelBuildDetail } from './HogFlowEditorPanelBuildDetail'
import { HogFlowEditorPanelSelectedStep } from './HogFlowEditorPanelSelectedStep'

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
const SAVED_TEAM_MEMBER_NODE_ID = 'saved_team_member_step'
const OUTPUT_REFUSAL = 'This step saves its result to a variable. Remove it under Output variables before you switch.'
const TEAM_MEMBER_DESCRIPTION =
    'Email address or PostHog user ID of the person to message. They must be a member of this project. You can use variables, for example {variables.ticket_assignee.user.email} after a Get ticket step. If the value is empty, the step finishes without sending.'

const slackStep = (
    id: string,
    templateId: string,
    inputs: Record<string, { value: unknown }>,
    outputVariable?: unknown
): HogFlow['actions'][number] =>
    ({
        id,
        type: 'function',
        name: id,
        description: '',
        created_at: 0,
        updated_at: 0,
        config: { template_id: templateId, inputs },
        ...(outputVariable === undefined ? {} : { output_variable: outputVariable }),
    }) as HogFlow['actions'][number]

const DEFAULT_SLACK_BLOCKS = [
    { text: { text: "*{person.name}* triggered event: '{event.event}'", type: 'mrkdwn' }, type: 'section' },
    {
        type: 'actions',
        elements: [
            { url: '{person.url}', text: { text: 'View Person in PostHog', type: 'plain_text' }, type: 'button' },
            { url: '{source.url}', text: { text: 'Message source', type: 'plain_text' }, type: 'button' },
        ],
    },
]

const channelStep = (
    outputVariable?: unknown,
    channel = 'C123',
    text = 'Ticket needs you'
): HogFlow['actions'][number] =>
    slackStep(
        SLACK_NODE_ID,
        'template-slack',
        {
            slack_workspace: { value: 7 },
            channel: { value: channel },
            icon_emoji: { value: ':hedgehog:' },
            username: { value: 'PostHog' },
            blocks: { value: DEFAULT_SLACK_BLOCKS },
            text: { value: text },
        },
        outputVariable
    )

const savedTeamMemberStep = (id: string): HogFlow['actions'][number] =>
    slackStep(id, 'template-posthog-slack-dm-team-member', {
        slack_workspace: { value: 7 },
        recipient: { value: 'ada@example.com' },
        text: { value: 'Ticket needs you' },
    })

const slackStepWorkflow = (slackSteps: HogFlow['actions'], draftSlackSteps?: HogFlow['actions']): HogFlow => {
    const [trigger, , exit] = transactionalEmailWorkflow(null).actions
    const actions = [trigger, ...slackSteps, exit]
    const edges = actions.slice(1).map((action, index) => ({
        from: actions[index].id,
        to: action.id,
        type: 'continue' as const,
    }))
    const workflow = { ...transactionalEmailWorkflow(null), id: SLACK_WORKFLOW_ID, actions, edges }
    if (!draftSlackSteps) {
        return workflow
    }
    const { actions: draftActions, edges: draftEdges } = slackStepWorkflow(draftSlackSteps)
    return {
        ...workflow,
        draft: { actions: draftActions, edges: draftEdges },
        draft_updated_at: '2026-11-02T00:00:00.000Z',
    } as HogFlow
}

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
        {
            key: 'slack_workspace',
            type: 'integration',
            integration: 'slack',
            label: 'Slack workspace',
            requiredScopes: 'chat:write',
            secret: false,
            hidden: false,
            required: true,
        },
        { key: inputKey, type: 'string', label: inputLabel, required: true, description },
        { key: 'text', type: 'string', secret: false, hidden: false, ...message },
    ],
})

const channelTemplate = {
    id: 'template-slack',
    name: 'Slack',
    type: 'destination',
    inputs_schema: [
        {
            key: 'slack_workspace',
            type: 'integration',
            integration: 'slack',
            label: 'Slack workspace',
            requiredScopes: 'chat:write',
            secret: false,
            hidden: false,
            required: true,
        },
        { key: 'channel', type: 'string', label: 'Channel to post to', secret: false, hidden: false, required: true },
        {
            key: 'icon_emoji',
            type: 'string',
            label: 'Emoji icon',
            default: ':hedgehog:',
            required: false,
            secret: false,
            hidden: false,
        },
        {
            key: 'username',
            type: 'string',
            label: 'Bot name',
            default: 'PostHog',
            required: false,
            secret: false,
            hidden: false,
        },
        {
            key: 'blocks',
            type: 'json',
            label: 'Blocks',
            default: DEFAULT_SLACK_BLOCKS,
            secret: false,
            required: false,
            hidden: false,
        },
        {
            key: 'text',
            type: 'string',
            label: 'Plain text message',
            default: "*{person.name}* triggered event: '{event.event}'",
            secret: false,
            required: false,
            hidden: false,
        },
    ],
}

let savedWorkflows: Record<string, unknown>[] = []
let publishRequests: Record<string, unknown>[] = []
let servedWorkflow: HogFlow

const gate = (): { answered: Promise<number>; answer: (status: number) => void } => {
    let answer: (status: number) => void = () => {}
    const answered = new Promise<number>((resolve) => (answer = resolve))
    return { answered, answer }
}

const slackStepMocks = ({
    slackSteps = [channelStep()],
    draftSlackSteps,
    teamMemberTemplateStatuses = [],
    discardAnswered,
    reloadAnswered,
    slackWorkspaceConnected = false,
}: {
    slackSteps?: HogFlow['actions']
    draftSlackSteps?: HogFlow['actions']
    teamMemberTemplateStatuses?: (number | Promise<number>)[]
    discardAnswered?: Promise<number>
    reloadAnswered?: Promise<number>
    slackWorkspaceConnected?: boolean
} = {}): Parameters<typeof useMocks>[0] => {
    servedWorkflow = slackStepWorkflow(slackSteps, draftSlackSteps)
    const saves: Record<string, unknown>[] = []
    savedWorkflows = saves
    const publishes: Record<string, unknown>[] = []
    publishRequests = publishes
    let teamMemberTemplateRequests = 0
    let workflowRequests = 0
    return {
        get: {
            '/api/environments/:team_id/hog_flows/:id/': async () => {
                if (workflowRequests++ > 0) {
                    await reloadAnswered
                }
                return [200, servedWorkflow]
            },
            '/api/projects/:team_id/hog_function_templates/': { results: [channelTemplate], count: 2 },
            '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': async () => {
                const status = await (teamMemberTemplateStatuses[teamMemberTemplateRequests++] ?? 200)
                return status === 200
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
                    : [status, { detail: 'Service unavailable' }]
            },
            '/api/environments/:team_id/messaging_categories/': { results: [], count: 0, next: null },
            ...(slackWorkspaceConnected
                ? {
                      '/api/environments/:team_id/integrations/': {
                          results: [{ id: 7, kind: 'slack', display_name: 'Acme', config: {}, errors: '' }],
                      },
                      '/api/projects/:team_id/integrations/': {
                          results: [{ id: 7, kind: 'slack', display_name: 'Acme', config: {}, errors: '' }],
                      },
                  }
                : {}),
        },
        patch: {
            '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                const body = (await request.json()) as Record<string, unknown>
                saves.push(body)
                return [200, { ...servedWorkflow, ...body }]
            },
        },
        post: {
            '/api/environments/:team_id/hog_flows/:id/publish/': async ({ request }) => {
                const body = (await request.json()) as Record<string, unknown>
                publishes.push(body)
                return [
                    200,
                    {
                        confirm_token: 'publish-token',
                        draft_updated_at: servedWorkflow.draft_updated_at,
                        impact: null,
                        in_flight_runs: null,
                    },
                ]
            },
            '/api/environments/:team_id/hog_flows/:id/discard_draft/': async () => {
                await discardAnswered
                servedWorkflow = { ...servedWorkflow, draft: null, draft_updated_at: null } as HogFlow
                return [200, servedWorkflow]
            },
        },
    }
}

let editorLogic: ReturnType<typeof hogFlowEditorLogic.build>

function renderSlackStep(): ReturnType<typeof render> {
    const { ToastContainer } = jest.requireActual('react-toastify')
    initKeaTests()
    featureFlagLogic.mount()
    featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION], {
        [FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION]: true,
    })
    const props = { id: SLACK_WORKFLOW_ID }
    logic = workflowLogic(props)
    logic.mount()
    editorLogic = hogFlowEditorLogic(props)
    editorLogic.mount()
    editorLogic.actions.setSelectedNodeId(SLACK_NODE_ID)

    return render(
        <Provider>
            <BindLogic logic={workflowLogic} props={props}>
                <BindLogic logic={hogFlowEditorLogic} props={props}>
                    <WorkflowActions {...props} />
                    <HogFlowEditorPanelSelectedStep />
                    <HogFlowEditorPanelBuildDetail />
                </BindLogic>
            </BindLogic>
            <ToastContainer />
        </Provider>
    )
}

let logic: ReturnType<typeof workflowLogic.build>

describe('HogFlowEditorPanelBuildDetail', () => {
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

    const sendToOption = (label: string): HTMLElement => screen.getByText(label).closest('button') as HTMLElement

    const savedSlackSteps = (): Record<string, unknown>[] =>
        savedWorkflows.flatMap((saved) =>
            ((saved.actions as Record<string, unknown>[] | undefined) ?? []).filter(
                (action) => action.id === SLACK_NODE_ID
            )
        )

    async function renderChannelStep(): Promise<void> {
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        jest.useFakeTimers()
    }

    it('switches a Slack step without an output to a team member and saves it with its message', async () => {
        useMocks(slackStepMocks())
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))

        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        expect(screen.queryByText(/Template not found/)).not.toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedWorkflows[0]).toMatchObject({ stage_draft: true })
        expect(savedSlackSteps()).toMatchObject([
            {
                config: {
                    template_id: 'template-posthog-slack-dm-team-member',
                    inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
                },
            },
        ])
    }, 20000)

    it('refuses to publish while a Slack step is switching', async () => {
        const switchTemplate = gate()
        useMocks(
            slackStepMocks({
                draftSlackSteps: [channelStep()],
                teamMemberTemplateStatuses: [switchTemplate.answered],
            })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))
        act(() => logic.actions.publishDraft())
        await jest.advanceTimersByTimeAsync(100)

        expect(await screen.findByText('Wait for the Slack step to finish switching')).toBeInTheDocument()
        expect(publishRequests).toEqual([])
        switchTemplate.answer(200)
    }, 20000)

    it('refuses to confirm a publish when a Slack step switched while the dialog was open', async () => {
        const switchTemplate = gate()
        useMocks(
            slackStepMocks({
                draftSlackSteps: [channelStep()],
                teamMemberTemplateStatuses: [switchTemplate.answered],
                slackWorkspaceConnected: true,
            })
        )
        await renderChannelStep()

        act(() => logic.actions.publishDraft())
        await jest.advanceTimersByTimeAsync(100)
        const dialog = await screen.findByRole('dialog')
        expect(within(dialog).getByText('Publish staged changes?')).toBeInTheDocument()
        fireEvent.click(screen.getByText('Team member'))
        switchTemplate.answer(200)
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        fireEvent.click(within(dialog).getByText('Publish'))
        await jest.advanceTimersByTimeAsync(100)

        expect(await screen.findByText('Save your changes first, then publish again.')).toBeInTheDocument()
        expect(publishRequests).toEqual([{ confirm: false }])
        await jest.advanceTimersByTimeAsync(1000)
        await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    }, 20000)

    it('refuses at once to switch a Slack step that saves its result to a variable, and saves nothing', async () => {
        useMocks(
            slackStepMocks({
                slackSteps: [channelStep({ key: 'slack_ts', result_path: 'ts' })],
                teamMemberTemplateStatuses: [gate().answered],
            })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))

        expect(await screen.findByText(OUTPUT_REFUSAL)).toBeInTheDocument()
        expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true')
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        fireEvent.click(screen.getByText('Output variables'))
        expect(screen.getByText('slack_ts')).toBeInTheDocument()
        expect(screen.getByDisplayValue('ts')).toBeInTheDocument()
    }, 20000)

    it('disables the Send to switch while the template loads, and ignores a click on Channel meanwhile', async () => {
        const teamMemberTemplate = gate()
        useMocks(slackStepMocks({ teamMemberTemplateStatuses: [teamMemberTemplate.answered] }))
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))

        await waitFor(() => expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true'))
        expect(sendToOption('Channel')).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByText('Channel'))
        teamMemberTemplate.answer(200)
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        expect(sendToOption('Channel')).not.toHaveAttribute('aria-disabled', 'true')
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([{ config: { template_id: 'template-posthog-slack-dm-team-member' } }])
    }, 20000)

    it('refuses the switch when an output variable is added while the template loads', async () => {
        const teamMemberTemplate = gate()
        useMocks(slackStepMocks({ teamMemberTemplateStatuses: [teamMemberTemplate.answered] }))
        await renderChannelStep()
        const user = userEvent.setup({ advanceTimers: jest.advanceTimersByTime })

        await user.click(screen.getByText('Team member'))
        await user.click(screen.getByText('Output variables'))
        await user.click(screen.getByText('Add mapping'))
        await user.type(screen.getByPlaceholderText('Select or type a new name'), 'slack_ts')
        await user.click(await screen.findByText('Create variable "slack_ts"'))
        teamMemberTemplate.answer(200)

        expect(await screen.findByText(OUTPUT_REFUSAL)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedSlackSteps().length).toBeGreaterThan(0))
        expect(savedSlackSteps()).not.toContainEqual(
            expect.objectContaining({
                config: expect.objectContaining({ template_id: 'template-posthog-slack-dm-team-member' }),
            })
        )
        expect(savedSlackSteps().at(-1)).toMatchObject({
            config: { template_id: 'template-slack' },
            output_variable: { key: 'slack_ts' },
        })
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(screen.getAllByText('slack_ts').length).toBeGreaterThan(0)
    }, 20000)

    it('keeps a saved team member step loading while a switch to the same template fails', async () => {
        const savedStepTemplate = gate()
        useMocks(
            slackStepMocks({
                slackSteps: [channelStep(), savedTeamMemberStep(SAVED_TEAM_MEMBER_NODE_ID)],
                teamMemberTemplateStatuses: [savedStepTemplate.answered, 503],
            })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))
        expect(await screen.findByText("Couldn't switch this step to a team member. Try again.")).toBeInTheDocument()
        act(() => editorLogic.actions.setSelectedNodeId(SAVED_TEAM_MEMBER_NODE_ID))

        expect(screen.queryByText(/Template not found/)).not.toBeInTheDocument()
        savedStepTemplate.answer(200)
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        expect(screen.queryByText(/Template not found/)).not.toBeInTheDocument()
    }, 20000)

    it('leaves a Slack step on its channel and saves nothing when the team member template fails to load', async () => {
        useMocks(slackStepMocks({ teamMemberTemplateStatuses: [503] }))
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))

        expect(await screen.findByText("Couldn't switch this step to a team member. Try again.")).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(screen.queryByText(/Email address or PostHog user ID of the person to message/)).not.toBeInTheDocument()
        expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByText('Output variables'))
        expect(screen.queryByText('Variable')).not.toBeInTheDocument()
    }, 20000)

    it('switches a team member step to a channel and saves its workspace and message without the default blocks', async () => {
        useMocks(slackStepMocks({ slackSteps: [savedTeamMemberStep(SLACK_NODE_ID)] }))
        renderSlackStep()
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        jest.useFakeTimers()

        fireEvent.click(screen.getByText('Channel'))

        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        const [saved] = savedSlackSteps() as { config: { inputs: Record<string, unknown> } }[]
        expect(saved).toMatchObject({
            config: {
                template_id: 'template-slack',
                inputs: {
                    slack_workspace: { value: 7 },
                    text: { value: 'Ticket needs you' },
                    blocks: { value: [] },
                },
            },
        })
        expect(saved.config.inputs).not.toHaveProperty('recipient')
    }, 20000)

    it('drops a pending switch when the staged draft is discarded, and keeps the next switch pending', async () => {
        const discardedSwitchTemplate = gate()
        const nextSwitchTemplate = gate()
        useMocks(
            slackStepMocks({
                slackSteps: [channelStep()],
                draftSlackSteps: [channelStep(undefined, 'C999', 'Draft message')],
                teamMemberTemplateStatuses: [discardedSwitchTemplate.answered, nextSwitchTemplate.answered],
            })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))
        expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByLabelText('More draft actions'))
        fireEvent.click(await waitFor(() => document.querySelector('[data-attr="workflow-discard-draft"]')!))
        fireEvent.click(within(await screen.findByRole('dialog')).getByText('Discard'))
        await screen.findByText('Staged changes discarded')
        await jest.advanceTimersByTimeAsync(100)
        expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true')

        fireEvent.click(screen.getByText('Team member'))
        discardedSwitchTemplate.answer(200)
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true')

        nextSwitchTemplate.answer(200)
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([
            {
                config: {
                    template_id: 'template-posthog-slack-dm-team-member',
                    inputs: { text: { value: 'Ticket needs you' } },
                },
            },
        ])
    }, 20000)

    it('drops a pending switch as soon as a discard starts, before the discard request answers', async () => {
        const switchTemplate = gate()
        const discard = gate()
        useMocks(
            slackStepMocks({
                slackSteps: [channelStep()],
                draftSlackSteps: [channelStep(undefined, 'C999', 'Draft message')],
                teamMemberTemplateStatuses: [switchTemplate.answered],
                discardAnswered: discard.answered,
            })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))
        fireEvent.click(screen.getByLabelText('More draft actions'))
        fireEvent.click(await waitFor(() => document.querySelector('[data-attr="workflow-discard-draft"]')!))
        fireEvent.click(within(await screen.findByRole('dialog')).getByText('Discard'))
        switchTemplate.answer(200)
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()

        discard.answer(200)
        await waitFor(() => expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true'))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
    }, 20000)

    it('drops a pending switch as soon as another editor triggers a reload', async () => {
        const switchTemplate = gate()
        const reload = gate()
        useMocks(
            slackStepMocks({ teamMemberTemplateStatuses: [switchTemplate.answered], reloadAnswered: reload.answered })
        )
        await renderChannelStep()

        fireEvent.click(screen.getByText('Team member'))
        act(() => workflowLogic({ id: SLACK_WORKFLOW_ID }).actions.loadWorkflow())
        switchTemplate.answer(200)
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])

        reload.answer(200)
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true')
    }, 20000)

    it('saves the workflow without the step when the step is deleted while its switch loads', async () => {
        const teamMemberTemplate = gate()
        useMocks(slackStepMocks({ teamMemberTemplateStatuses: [teamMemberTemplate.answered] }))
        const { container } = renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        jest.useFakeTimers()

        fireEvent.click(screen.getByText('Team member'))
        fireEvent.click(container.querySelector('.LemonButton--status-danger') as HTMLElement)
        teamMemberTemplate.answer(200)
        await jest.advanceTimersByTimeAsync(3500)

        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toEqual([])
    }, 20000)

    it('drops a pending switch when unsaved changes are cleared, and saves nothing', async () => {
        const teamMemberTemplate = gate()
        useMocks(slackStepMocks({ teamMemberTemplateStatuses: [teamMemberTemplate.answered] }))
        await renderChannelStep()

        fireEvent.click(screen.getByText('Error handling'))
        fireEvent.click(screen.getByText('Continue to next step'))
        fireEvent.click(await screen.findByText('Exit the workflow'))
        fireEvent.click(screen.getByText('Team member'))
        expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByText('Clear changes'))
        fireEvent.click(within(await screen.findByRole('dialog')).getByText('Discard'))
        expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true')

        teamMemberTemplate.answer(200)
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(screen.getByText('Continue on error')).toBeInTheDocument()
    }, 20000)
})
