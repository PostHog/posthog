import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import { useState } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { mockScoutConfigs } from '../../../__mocks__/scoutConfigs'
import { ScoutConfigForm } from './ScoutConfigControls'
import { ScoutSpendLimitSection } from './ScoutSpendLimitSection'
import { SCOUT_TOOL_CATALOGUE } from './scoutToolFixtures'

// The settings form a scout's gear opens. Use this to check that every row reads as the same kind of
// row, and that the mode, schedule, and network controls line up down the right edge.

function EditableConfigForm({ initialConfig }: { initialConfig: SignalScoutConfig }): JSX.Element {
    const [config, setConfig] = useState(initialConfig)

    return (
        <div className="w-[520px] p-2">
            <ScoutConfigForm
                config={config}
                onUpdate={(_, updates) => setConfig((current) => ({ ...current, ...updates }))}
            />
        </div>
    )
}

const meta: Meta<typeof ScoutConfigForm> = {
    title: 'Scenes-App/Inbox/ScoutConfigForm',
    component: ScoutConfigForm,
    parameters: {
        featureFlags: { [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true, [FEATURE_FLAGS.SCOUTS_MODEL_CONFIG]: true },
    },
}
export default meta

type Story = StoryObj<typeof ScoutConfigForm>

export const Live: Story = {
    render: () => <EditableConfigForm initialConfig={mockScoutConfigs[0]} />,
}

// Dry run: the scout still runs on its schedule, its findings just never reach the inbox.
export const DryRun: Story = {
    render: () => <EditableConfigForm initialConfig={{ ...mockScoutConfigs[0], emit: false }} />,
}

// A scout that may start report actions on report pull requests, as the person its runs act as.
export const WithReportActions: Story = {
    render: () => (
        <EditableConfigForm
            initialConfig={{
                ...mockScoutConfigs[0],
                report_actions: ['make_it_green', 'resolve_conflicts'],
                max_report_actions_per_day: 5,
            }}
        />
    ),
    parameters: { testOptions: { snapshotBrowsers: [] } },
}

// A scout that is switched off. Everything the next run would use stays editable; only the controls
// that would change that run's timing lock.
export const Disabled: Story = {
    render: () => <EditableConfigForm initialConfig={{ ...mockScoutConfigs[0], enabled: false }} />,
}

// A weekly schedule: the day picker and the time picker together write a `30 8 * * 4`-style cron.
export const WeeklySchedule: Story = {
    render: () => <EditableConfigForm initialConfig={{ ...mockScoutConfigs[0], run_cron_schedule: '30 8 * * 4' }} />,
}

// A schedule the presets cannot express. The expression is editable, and validated as it is typed.
export const CustomCronSchedule: Story = {
    render: () => <EditableConfigForm initialConfig={{ ...mockScoutConfigs[0], run_cron_schedule: '0 9 * * 1-5' }} />,
}

// A scout that posts into a Slack channel: the collapsed section names the channel, so where the
// output goes is readable without opening it. The workspace has to be mocked, or the header reports
// the saved channel as disconnected, which is what an unresolvable workspace means.
export const SlackChannelDestination: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/integrations/': () => [
                    200,
                    { results: [{ id: 1, kind: 'slack', display_name: 'PostHog', config: {}, errors: null }] },
                ],
            },
        }),
    ],
    render: () => (
        <EditableConfigForm
            initialConfig={{
                ...mockScoutConfigs[0],
                output_destinations: {
                    slack: { integration_id: 1, channel: 'C123|#scout-alerts', thread_reports: true },
                },
            }}
        />
    ),
}

// A scout that measures something on a schedule: the collapsed section names the fields of the
// record it writes, so what the scout produces is readable without opening it.
export const StructuredOutput: Story = {
    render: () => (
        <EditableConfigForm
            initialConfig={{
                ...mockScoutConfigs[0],
                structured_output_schema: {
                    type: 'object',
                    properties: {
                        verdict: { enum: ['good', 'bad', 'unsure'] },
                        reason: { type: 'string' },
                    },
                    required: ['verdict', 'reason'],
                },
            }}
        />
    ),
}

// A scout with a message route, opened. The header names the route count and the daily limit, and
// the open section shows the route's name, its condition, and who it messages.
export const MessageRoutes: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/integrations/': () => [
                    200,
                    { results: [{ id: 1, kind: 'slack', display_name: 'PostHog', config: {}, errors: null }] },
                ],
            },
        }),
    ],
    parameters: {
        featureFlags: { [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true, [FEATURE_FLAGS.SCOUT_SEND_MESSAGE]: true },
        testOptions: { snapshotBrowsers: [] },
    },
    render: () => (
        <EditableConfigForm
            initialConfig={{
                ...mockScoutConfigs[0],
                output_destinations: {
                    slack: { integration_id: 1 },
                    messages: [
                        {
                            key: 'outside-team-change',
                            when: 'A pull request from outside the team changes the billing code',
                            to: [{ type: 'slack_channel', channel: 'C123|#billing' }],
                        },
                    ],
                },
            }}
        />
    ),
    play: async ({ canvasElement }) => {
        const header = await within(canvasElement).findByText('Messages')
        await userEvent.click(header)
    },
}

const spendLimitScout = (skillName: string, overrides: Partial<SignalScoutConfig>): SignalScoutConfig => ({
    ...mockScoutConfigs[0],
    id: skillName,
    skill_name: skillName,
    ...overrides,
})

// The spend limit row in its four states, at phone width, where the amount and window wrap under the label.
export const SpendLimitStates: Story = {
    parameters: {
        featureFlags: { [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true, [FEATURE_FLAGS.SCOUTS_SPEND_LIMIT]: true },
        mockDate: '2026-12-03T10:00:00Z',
    },
    render: () => (
        <div className="flex w-[360px] flex-col gap-4 p-2">
            <ScoutSpendLimitSection config={spendLimitScout('signals-scout-no-limit', {})} onUpdate={() => {}} />
            <ScoutSpendLimitSection
                config={spendLimitScout('signals-scout-under-limit', {
                    spend_limit_usd: 5,
                    spend_limit_window: 'week',
                    spend_in_window_usd: 2.14,
                })}
                onUpdate={() => {}}
            />
            <ScoutSpendLimitSection
                config={spendLimitScout('signals-scout-at-limit', {
                    spend_limit_usd: 5,
                    spend_limit_window: 'week',
                    spend_in_window_usd: 5.37,
                    spend_limit_reached: true,
                    spend_limit_resumes_at: '2026-12-05T09:20:00Z',
                })}
                onUpdate={() => {}}
            />
            <ScoutSpendLimitSection config={spendLimitScout('signals-scout-invalid', {})} onUpdate={() => {}} />
        </div>
    ),
    play: async ({ canvasElement }) => {
        const input = await within(canvasElement).findByLabelText('Invalid spend limit amount')
        await userEvent.type(input, '0')
    },
}

// A scout with a chosen tool list, opened. The collapsed header counts the tools, and the open
// section shows the mode choice and the button that reopens the picker.
export const ToolList: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/scout/configs/tool_catalogue/': () => [200, SCOUT_TOOL_CATALOGUE],
            },
        }),
    ],
    parameters: {
        featureFlags: { [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true, [FEATURE_FLAGS.SCOUTS_TOOL_ACCESS]: true },
        testOptions: { snapshotBrowsers: [] },
    },
    render: () => (
        <EditableConfigForm
            initialConfig={{ ...mockScoutConfigs[0], allowed_mcp_tools: ['dashboard-get', 'insight-get'] }}
        />
    ),
    play: async ({ canvasElement }) => {
        const header = await within(canvasElement).findByText('Tools')
        await userEvent.click(header)
    },
}
