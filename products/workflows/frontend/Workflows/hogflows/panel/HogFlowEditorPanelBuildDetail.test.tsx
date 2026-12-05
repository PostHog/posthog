import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic, Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { resourceEditedLogic } from 'products/notifications/frontend/resourceEditedLogic'

import { optOutCategoriesLogic } from '../../../OptOuts/optOutCategoriesLogic'
import { workflowLogic } from '../../workflowLogic'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlow } from '../types'
import { HogFlowEditorPanelBuildDetail } from './HogFlowEditorPanelBuildDetail'

const WORKFLOW_ID = 'wf-transactional-category'
const EMAIL_NODE_ID = 'transactional_email'
const MARKETING_EMAIL_NODE_ID = 'email_1'
const PAGEVIEW_TRIGGER = { type: 'event', filters: { source: 'events', events: [{ id: '$pageview', type: 'events' }] } }

const transactionalEmailWorkflow = (
    messageCategoryId: string | null,
    messageCategoryType: 'marketing' | 'transactional' = 'transactional',
    stepConfig: Record<string, boolean> = {}
): HogFlow => {
    // A transactional send workflow, or an ordinary event workflow with a marketing email.
    const emailNodeId = messageCategoryType === 'transactional' ? EMAIL_NODE_ID : MARKETING_EMAIL_NODE_ID
    const trigger = messageCategoryType === 'transactional' ? { type: 'api' } : PAGEVIEW_TRIGGER
    return {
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
                config: trigger,
            } as HogFlow['actions'][number],
            {
                id: emailNodeId,
                type: 'function_email',
                name: 'Usage spike detected',
                description: '',
                created_at: 0,
                updated_at: 0,
                config: {
                    template_id: 'template-email',
                    message_category_id: messageCategoryId,
                    message_category_type: messageCategoryType,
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
            { from: 'trigger_node', to: emailNodeId, type: 'continue' },
            { from: emailNodeId, to: 'exit_node', type: 'continue' },
        ],
        conversion: { filters: [] },
        exit_condition: 'exit_only_at_end',
        version: 1,
        status: 'active',
        team_id: 1,
        trigger: trigger as HogFlow['trigger'],
        created_at: '2026-11-01T00:00:00.000Z',
        updated_at: '2026-11-01T00:00:00.000Z',
    }
}

const categories = [
    { id: 'cat-newsletter', key: 'newsletter', name: 'Newsletter', category_type: 'marketing' },
    { id: 'cat-billing', key: 'billing', name: 'Billing', category_type: 'transactional' },
]

const emailStepMocks = (
    messageCategoryId: string | null,
    messageCategoryType: 'marketing' | 'transactional' = 'transactional',
    stepConfig: Record<string, boolean> = {}
): Parameters<typeof useMocks>[0] => ({
    get: {
        '/api/environments/:team_id/hog_flows/:id/': transactionalEmailWorkflow(
            messageCategoryId,
            messageCategoryType,
            stepConfig
        ),
        '/api/projects/:team_id/hog_function_templates/': () => new Promise(() => {}),
        '/api/environments/:team_id/messaging_categories/': { results: categories, count: 2, next: null },
    },
})

async function renderEmailStep(emailNodeId: string = EMAIL_NODE_ID): Promise<ReturnType<typeof render>> {
    initKeaTests()
    const props = { id: WORKFLOW_ID }
    logic = workflowLogic(props)
    logic.mount()
    await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
    const editorLogic = hogFlowEditorLogic(props)
    editorLogic.mount()
    await expectLogic(optOutCategoriesLogic()).toDispatchActions(['loadCategoriesSuccess'])
    editorLogic.actions.setSelectedNodeId(emailNodeId)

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
const EDITED_ELSEWHERE_AT = '2026-12-02T00:00:00.000Z'
const SLACK_NODE_ID = 'slack_step'
const OUTPUT_REFUSAL = 'This step saves its result to a variable. Remove it under Output variables before you switch.'
const TEAM_MEMBER_UNAVAILABLE =
    "Team member messages aren't available right now. Close and reopen this step to try again."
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

const DEFAULT_SLACK_TEXT = "*{person.name}* triggered event: '{event.event}'"

const DEFAULT_SLACK_BLOCKS = [
    { text: { text: DEFAULT_SLACK_TEXT, type: 'mrkdwn' }, type: 'section' },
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

const savedTeamMemberStep = (id: string, text = 'Ticket needs you'): HogFlow['actions'][number] =>
    slackStep(id, 'template-posthog-slack-dm-team-member', {
        slack_workspace: { value: 7 },
        recipient: { value: 'ada@example.com' },
        text: { value: text },
    })

const slackStepWorkflow = (slackSteps: HogFlow['actions']): HogFlow => {
    const [trigger, , exit] = transactionalEmailWorkflow(null).actions
    const actions = [trigger, ...slackSteps, exit]
    const edges = actions.slice(1).map((action, index) => ({
        from: actions[index].id,
        to: action.id,
        type: 'continue' as const,
    }))
    return { ...transactionalEmailWorkflow(null), id: SLACK_WORKFLOW_ID, actions, edges }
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
            default: DEFAULT_SLACK_TEXT,
            secret: false,
            required: false,
            hidden: false,
        },
    ],
}

let savedWorkflows: Record<string, unknown>[] = []

const gate = (): { answered: Promise<number>; answer: (status: number) => void } => {
    let answer: (status: number) => void = () => {}
    const answered = new Promise<number>((resolve) => (answer = resolve))
    return { answered, answer }
}

const slackStepMocks = ({
    slackSteps = [channelStep()],
    teamMemberTemplateStatus = 200,
}: {
    slackSteps?: HogFlow['actions']
    teamMemberTemplateStatus?: number | Promise<number> | (() => number)
} = {}): Parameters<typeof useMocks>[0] => {
    const servedWorkflow = slackStepWorkflow(slackSteps)
    const saves: Record<string, unknown>[] = []
    savedWorkflows = saves
    return {
        get: {
            '/api/environments/:team_id/hog_flows/:id/': servedWorkflow,
            '/api/projects/:team_id/hog_function_templates/': { results: [channelTemplate], count: 2 },
            '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': async () => {
                const status =
                    typeof teamMemberTemplateStatus === 'function'
                        ? teamMemberTemplateStatus()
                        : await teamMemberTemplateStatus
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
                    : [status, { detail: 'Unavailable' }]
            },
            '/api/environments/:team_id/messaging_categories/': { results: [], count: 0, next: null },
        },
        patch: {
            '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                const body = (await request.json()) as Record<string, unknown>
                saves.push(body)
                return [200, { ...servedWorkflow, ...body }]
            },
        },
    }
}

function renderSlackStep(flagEnabled = true): ReturnType<typeof render> {
    const { ToastContainer } = jest.requireActual('react-toastify')
    initKeaTests()
    featureFlagLogic.mount()
    featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION], {
        [FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION]: flagEnabled,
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
                    <HogFlowEditorPanelBuildDetail />
                </BindLogic>
            </BindLogic>
            <ToastContainer />
        </Provider>
    )
}

let logic: ReturnType<typeof workflowLogic.build>
let editorLogic: ReturnType<typeof hogFlowEditorLogic.build>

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

    it('offers a marketing email step no transactional category', async () => {
        useMocks(emailStepMocks('cat-newsletter', 'marketing'))
        await renderEmailStep(MARKETING_EMAIL_NODE_ID)

        fireEvent.click(screen.getByText('Newsletter'))
        const menu = within(document.querySelector('.Popover') as HTMLElement)

        expect(menu.getByText('Newsletter')).toBeInTheDocument()
        expect(menu.queryByText('Billing')).not.toBeInTheDocument()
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
        useMocks(emailStepMocks('cat-billing', 'transactional', stepConfig))
        const { container } = await renderEmailStep()

        if (turnTrackingOff) {
            fireEvent.click(container.querySelector('[data-attr="workflow-email-tracking-toggle"]') as HTMLElement)
        }

        expect(container.querySelector('[data-attr="workflow-email-tracking-toggle"]')).toBeInTheDocument()
        expect(container.querySelector('[data-attr="workflow-email-run-link-tag-toggle"]')).not.toBeInTheDocument()
    })

    const sendToOption = (label: string): HTMLElement =>
        within(
            Array.from(document.querySelectorAll<HTMLElement>('.LemonSegmentedButton')).find((element) =>
                element.textContent?.includes('Team member')
            )!
        )
            .getByText(label)
            .closest('button') as HTMLElement

    const savedSlackSteps = (): Record<string, unknown>[] =>
        savedWorkflows.flatMap((saved) =>
            ((saved.actions as Record<string, unknown>[] | undefined) ?? []).filter(
                (action) => action.id === SLACK_NODE_ID
            )
        )

    async function expectSwitchDisabledWith(reason: string): Promise<void> {
        expect(sendToOption('Channel')).toHaveAttribute('aria-disabled', 'true')
        expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true')
        expect(sendToOption('Team member')).not.toHaveAttribute('data-attr')
        await userEvent.hover(sendToOption('Team member'))
        await waitFor(() => expect(document.body).toHaveTextContent(reason), { timeout: 3000 })
    }

    async function waitForSwitchEnabled(
        trackingAttribute: string | null = 'workflow-slack-recipient-mode-team-member'
    ): Promise<void> {
        await waitFor(() => expect(sendToOption('Team member')).not.toHaveAttribute('aria-disabled', 'true'), {
            timeout: 5000,
        })
        expect(sendToOption('Channel')).not.toHaveAttribute('aria-disabled', 'true')
        expect(sendToOption('Team member').getAttribute('data-attr')).toBe(trackingAttribute)
    }

    async function renderChannelStep(): Promise<void> {
        renderSlackStep()
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
    }

    async function confirmSwitch(dropped: string): Promise<void> {
        expect(
            await screen.findByText(
                `Switching removes ${dropped} from this step. The workspace and plain text message stay.`
            )
        ).toBeInTheDocument()
        fireEvent.click(screen.getByText('Switch'))
    }

    it('asks before a switch drops the channel, saves nothing until confirmed, then switches and saves the message', async () => {
        useMocks(slackStepMocks())
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        await confirmSwitch('Channel to post to, Blocks')

        expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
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

    it('keeps the channel and saves nothing when the switch is cancelled', async () => {
        useMocks(slackStepMocks())
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        fireEvent.click(await screen.findByText('Cancel'))
        await jest.advanceTimersByTimeAsync(3500)

        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(screen.queryByText(/Switching removes/)).not.toBeInTheDocument()
    }, 20000)

    it('asks again when another editor changes the step while the switch waits for an answer, and keeps the change', async () => {
        let served = slackStepWorkflow([channelStep()])
        useMocks(
            reloadingMocks(
                () => served,
                () => Promise.resolve()
            )
        )
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        expect(await screen.findByText(/Switching removes Channel to post to/)).toBeInTheDocument()
        served = {
            ...slackStepWorkflow([channelStep(undefined, 'C123', 'Edited while asking')]),
            updated_at: EDITED_ELSEWHERE_AT,
        }
        saveElsewhere()
        await act(async () => {
            await jest.advanceTimersByTimeAsync(100)
        })
        fireEvent.click(screen.getByText('Switch'))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        await confirmSwitch('Channel to post to, Blocks')
        await jest.advanceTimersByTimeAsync(3500)

        await waitFor(() =>
            expect(savedSlackSteps().at(-1)).toMatchObject({
                config: {
                    template_id: 'template-posthog-slack-dm-team-member',
                    inputs: { text: { value: 'Edited while asking' } },
                },
            })
        )
    }, 20000)

    it('does nothing more when another editor already switched the step while the switch waited for an answer', async () => {
        let served = slackStepWorkflow([channelStep()])
        useMocks(
            reloadingMocks(
                () => served,
                () => Promise.resolve()
            )
        )
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        expect(await screen.findByText(/Switching removes Channel to post to/)).toBeInTheDocument()
        served = {
            ...slackStepWorkflow([savedTeamMemberStep(SLACK_NODE_ID, 'Switched elsewhere')]),
            updated_at: EDITED_ELSEWHERE_AT,
        }
        saveElsewhere()
        expect(await screen.findByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
        fireEvent.click(screen.getByText('Switch'))
        await jest.advanceTimersByTimeAsync(3500)

        expect(screen.queryByText(/Switching removes/)).not.toBeInTheDocument()
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
    }, 20000)

    function reloadingMocks(served: () => HogFlow, reloadGate: () => Promise<void>): Parameters<typeof useMocks>[0] {
        const mocks = slackStepMocks()
        const webhookTemplate = slackTemplate('template-webhook', 'Webhook', 'Webhook URL', 'url', 'Where to send', {
            label: 'Body',
        })
        return {
            ...mocks,
            get: {
                ...mocks.get,
                '/api/environments/:team_id/hog_flows/:id/': async () => {
                    await reloadGate()
                    return [200, served()]
                },
                '/api/projects/:team_id/hog_function_templates/': {
                    results: [channelTemplate, webhookTemplate],
                    count: 3,
                },
            },
        }
    }

    function saveElsewhere(): void {
        featureFlagLogic.actions.setFeatureFlags(
            [FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION, FEATURE_FLAGS.WORKFLOWS_KEEP_LOCAL_EDITS],
            {
                [FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION]: true,
                [FEATURE_FLAGS.WORKFLOWS_KEEP_LOCAL_EDITS]: true,
            }
        )
        act(() =>
            resourceEditedLogic.actions.resourceEdited({
                notification_type: 'resource_edited',
                team_id: 1,
                resource_type: 'HogFlow',
                resource_id: SLACK_WORKFLOW_ID,
                updated_at: EDITED_ELSEWHERE_AT,
                actor_user_id: 99,
            })
        )
    }

    it('asks again from the reloaded step when Switch is clicked while a save from another editor reloads, and keeps that save', async () => {
        let served = slackStepWorkflow([channelStep()])
        let releaseReload: () => void = () => {}
        let reloadGate = Promise.resolve()
        useMocks(
            reloadingMocks(
                () => served,
                () => reloadGate
            )
        )
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        expect(await screen.findByText(/Switching removes Channel to post to/)).toBeInTheDocument()
        served = {
            ...slackStepWorkflow([channelStep(undefined, 'C123', 'Saved by another editor')]),
            updated_at: EDITED_ELSEWHERE_AT,
        }
        reloadGate = new Promise((resolve) => {
            releaseReload = resolve
        })
        saveElsewhere()
        fireEvent.click(screen.getByText('Switch'))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])

        await act(async () => {
            releaseReload()
            await jest.advanceTimersByTimeAsync(100)
        })
        await confirmSwitch('Channel to post to, Blocks')
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        await confirmSwitch('Channel to post to, Blocks')
        await jest.advanceTimersByTimeAsync(3500)

        await waitFor(() =>
            expect(savedSlackSteps().at(-1)).toMatchObject({
                config: {
                    template_id: 'template-posthog-slack-dm-team-member',
                    inputs: { text: { value: 'Saved by another editor' } },
                },
            })
        )
    }, 20000)

    it('does not switch a step that another editor replaced with a non-Slack step while the switch waited, and saves nothing', async () => {
        let served = slackStepWorkflow([channelStep()])
        useMocks(
            reloadingMocks(
                () => served,
                () => Promise.resolve()
            )
        )
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        expect(await screen.findByText(/Switching removes Channel to post to/)).toBeInTheDocument()
        served = {
            ...slackStepWorkflow([slackStep(SLACK_NODE_ID, 'template-webhook', { url: { value: '' } })]),
            updated_at: EDITED_ELSEWHERE_AT,
        }
        saveElsewhere()
        expect(await screen.findByText(/Webhook URL/)).toBeInTheDocument()
        fireEvent.click(screen.getByText('Switch'))
        await jest.advanceTimersByTimeAsync(3500)

        expect(screen.queryByText(/Switching removes/)).not.toBeInTheDocument()
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Webhook URL/)).toBeInTheDocument()
    }, 20000)

    it.each([
        ['an untouched channel step switches on one click', '', null],
        ['a channel step asks for its channel only', 'C123', 'Channel to post to'],
    ])(
        'sends the default block message again after a switch to a team member and back: %s',
        async (_, channel, dropped) => {
            useMocks(slackStepMocks({ slackSteps: [channelStep(undefined, channel, DEFAULT_SLACK_TEXT)] }))
            await renderChannelStep()
            await waitForSwitchEnabled()
            jest.useFakeTimers()

            fireEvent.click(sendToOption('Team member'))
            if (dropped) {
                await confirmSwitch(dropped)
            }
            expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
            await jest.advanceTimersByTimeAsync(3500)
            await waitFor(() => expect(savedWorkflows).toHaveLength(1))

            fireEvent.click(sendToOption('Channel'))
            expect(screen.queryByText(/Switching removes/)).not.toBeInTheDocument()
            expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
            await jest.advanceTimersByTimeAsync(3500)
            await waitFor(() => expect(savedWorkflows).toHaveLength(2))
            expect(savedSlackSteps()[1]).toMatchObject({
                config: {
                    template_id: 'template-slack',
                    inputs: {
                        slack_workspace: { value: 7 },
                        blocks: { value: DEFAULT_SLACK_BLOCKS },
                        text: { value: DEFAULT_SLACK_TEXT },
                    },
                },
            })
        },
        20000
    )

    it('asks before a switch drops the default blocks of a step with its own message, and saves nothing until confirmed', async () => {
        useMocks(slackStepMocks({ slackSteps: [channelStep(undefined, '')] }))
        await renderChannelStep()
        await waitForSwitchEnabled()
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        await confirmSwitch('Blocks')

        expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([
            {
                config: {
                    template_id: 'template-posthog-slack-dm-team-member',
                    inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
                },
            },
        ])
    }, 20000)

    it('keeps the Send to switch disabled while a team member step loads its own template', async () => {
        const teamMemberTemplate = gate()
        useMocks(
            slackStepMocks({
                slackSteps: [savedTeamMemberStep(SLACK_NODE_ID)],
                teamMemberTemplateStatus: teamMemberTemplate.answered,
            })
        )
        renderSlackStep()
        await waitFor(() => expect(sendToOption('Channel')).toHaveAttribute('aria-disabled', 'true'), {
            timeout: 5000,
        })
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Channel'))
        await jest.advanceTimersByTimeAsync(3500)

        expect(savedWorkflows).toEqual([])
        expect(screen.queryByText(/Channel to post to/)).not.toBeInTheDocument()
    }, 20000)

    it('switches a team member step to a channel and saves its workspace and message without the default blocks', async () => {
        useMocks(slackStepMocks({ slackSteps: [savedTeamMemberStep(SLACK_NODE_ID)] }))
        renderSlackStep()
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        await waitForSwitchEnabled(null)
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Channel'))
        await confirmSwitch('Team member')

        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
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

    it('lets a team member step switch back to a channel with the flag off', async () => {
        useMocks(slackStepMocks({ slackSteps: [savedTeamMemberStep(SLACK_NODE_ID)] }))
        renderSlackStep(false)
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        await waitForSwitchEnabled(null)
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Channel'))
        await confirmSwitch('Team member')

        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        expect(screen.queryByText('Send to')).not.toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([
            { config: { template_id: 'template-slack', inputs: { slack_workspace: { value: 7 } } } },
        ])
    }, 20000)

    it('switches a team member step with no message to a channel that sends the default message', async () => {
        useMocks(slackStepMocks({ slackSteps: [savedTeamMemberStep(SLACK_NODE_ID, '')] }))
        renderSlackStep()
        await screen.findByText(/Email address or PostHog user ID of the person to message/, {}, { timeout: 5000 })
        await waitForSwitchEnabled(null)
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Channel'))
        await confirmSwitch('Team member')

        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([
            {
                config: {
                    template_id: 'template-slack',
                    inputs: {
                        slack_workspace: { value: 7 },
                        blocks: { value: DEFAULT_SLACK_BLOCKS },
                        text: { value: DEFAULT_SLACK_TEXT },
                    },
                },
            },
        ])
    }, 20000)

    it('keeps the Send to switch disabled while the team member template loads, then switches on one click and saves once', async () => {
        const teamMemberTemplate = gate()
        useMocks(slackStepMocks({ teamMemberTemplateStatus: teamMemberTemplate.answered }))
        await renderChannelStep()

        await expectSwitchDisabledWith('Loading…')
        fireEvent.click(sendToOption('Team member'))
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()

        teamMemberTemplate.answer(200)
        await waitForSwitchEnabled()
        jest.useFakeTimers()
        fireEvent.click(sendToOption('Team member'))
        await confirmSwitch('Channel to post to, Blocks')

        expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toHaveLength(1)
        expect(savedSlackSteps()).toMatchObject([{ config: { template_id: 'template-posthog-slack-dm-team-member' } }])
    }, 20000)

    it.each([
        ['fails', 503],
        ['does not exist', 404],
    ])(
        'keeps a Slack step on its channel and the switch disabled when the team member template %s',
        async (_, status) => {
            useMocks(slackStepMocks({ teamMemberTemplateStatus: status }))
            await renderChannelStep()

            await waitFor(() => expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true'))
            await expectSwitchDisabledWith(TEAM_MEMBER_UNAVAILABLE)
            jest.useFakeTimers()
            fireEvent.click(sendToOption('Team member'))
            await jest.advanceTimersByTimeAsync(3500)

            expect(savedWorkflows).toEqual([])
            expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
            expect(
                screen.queryByText(/Email address or PostHog user ID of the person to message/)
            ).not.toBeInTheDocument()
        },
        20000
    )

    it('retries a failed team member template lookup when the step is opened again, then switches', async () => {
        let status = 503
        useMocks(slackStepMocks({ teamMemberTemplateStatus: () => status }))
        await renderChannelStep()
        await waitFor(() => expect(sendToOption('Team member')).toHaveAttribute('aria-disabled', 'true'))
        await expectSwitchDisabledWith(TEAM_MEMBER_UNAVAILABLE)

        status = 200
        act(() => editorLogic.actions.setSelectedNodeId(null))
        act(() => editorLogic.actions.setSelectedNodeId(SLACK_NODE_ID))
        await screen.findByText(/Channel to post to/, {}, { timeout: 5000 })
        await waitForSwitchEnabled()
        jest.useFakeTimers()
        fireEvent.click(sendToOption('Team member'))
        await confirmSwitch('Channel to post to, Blocks')

        expect(screen.getByText(/Email address or PostHog user ID of the person to message/)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        await waitFor(() => expect(savedWorkflows).toHaveLength(1))
        expect(savedSlackSteps()).toMatchObject([{ config: { template_id: 'template-posthog-slack-dm-team-member' } }])
    }, 20000)

    it('refuses at once to switch a Slack step that saves its result to a variable, and saves nothing', async () => {
        useMocks(slackStepMocks({ slackSteps: [channelStep({ key: 'slack_ts', result_path: 'ts' })] }))
        await renderChannelStep()
        await waitForSwitchEnabled(null)
        jest.useFakeTimers()

        fireEvent.click(sendToOption('Team member'))

        expect(await screen.findByText(OUTPUT_REFUSAL)).toBeInTheDocument()
        await jest.advanceTimersByTimeAsync(3500)
        expect(savedWorkflows).toEqual([])
        expect(screen.getByText(/Channel to post to/)).toBeInTheDocument()
        fireEvent.click(screen.getByText('Output variables'))
        expect(screen.getByText('slack_ts')).toBeInTheDocument()
        expect(screen.getByDisplayValue('ts')).toBeInTheDocument()
    }, 20000)
})
