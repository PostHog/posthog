import { MOCK_USER_UUID } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import { ScoutMcpServersPicker } from './ScoutMcpServersPicker'

/** Stories drive the picker like its call sites do: selection state lives outside. */
function ControlledPicker({ compact }: { compact?: boolean }): JSX.Element {
    // `retired-id` has no grant on the scout account, so it renders as a saved server without a team share.
    const [selectedServerIds, setSelectedServerIds] = useState<string[]>(['linear-id', 'retired-id'])
    return (
        <ScoutMcpServersPicker
            compact={compact}
            selectedServerIds={selectedServerIds}
            onChange={setSelectedServerIds}
        />
    )
}

const YOU = { id: 179, uuid: MOCK_USER_UUID, email: 'you@posthog.com', hedgehog_config: null }
const TEAMMATE = { id: 2, uuid: 'mate-uuid', email: 'mate@posthog.com', hedgehog_config: null }

function grant(
    id: string,
    name: string,
    sharedBy = YOU,
    scope = 'team',
    connectionState = 'ready'
): Record<string, unknown> {
    return {
        id,
        shared_by: sharedBy,
        scope,
        name,
        description: `${name} workspace`,
        icon_key: name.toLowerCase(),
        icon_domain: `${name.toLowerCase()}.com`,
        connection_state: connectionState,
        reachable: true,
    }
}

const scoutAccount = {
    id: 'scout-account-id',
    name: 'Scout',
    description: 'Scheduled scouts',
    handle: 'svc-scout',
    agent_key: 'scout',
    status: 'active',
    server_ids: ['linear-id', 'notion-id', 'github-id', 'stripe-id', 'slack-id'],
    servers: [
        grant('linear-id', 'Linear'),
        grant('notion-id', 'Notion', TEAMMATE),
        grant('github-id', 'GitHub', TEAMMATE),
        grant('stripe-id', 'Stripe', YOU, 'team', 'needs_reauth'),
        grant('slack-id', 'Slack'),
        // The viewer's "Only me" grant never backs a scout run, so it renders as a row that cannot be selected.
        grant('zendesk-id', 'Zendesk', YOU, 'personal'),
        // A teammate's "Only me" grant is not the viewer's to share, so it does not render.
        grant('sentry-id', 'Sentry', TEAMMATE, 'personal'),
    ],
    last_active_at: null,
    created_at: '2026-07-22T00:00:00Z',
    updated_at: '2026-07-22T00:00:00Z',
}

const meta: Meta<typeof ScoutMcpServersPicker> = {
    title: 'Scenes-App/Inbox/ScoutMcpServersPicker',
    component: ScoutMcpServersPicker,
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/mcp_gateway/service_accounts/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [scoutAccount] },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: { waitForLoadersToDisappear: true },
        featureFlags: [FEATURE_FLAGS.MCP_GATEWAY],
    },
}
export default meta
type Story = StoryObj<typeof ScoutMcpServersPicker>

export const CreateDialogVariant: Story = {
    render: () => (
        <div className="max-w-2xl p-4">
            <ControlledPicker />
        </div>
    ),
}

export const ScoutSettingsVariant: Story = {
    render: () => (
        <div className="max-w-md p-4">
            <ControlledPicker compact />
        </div>
    ),
}
