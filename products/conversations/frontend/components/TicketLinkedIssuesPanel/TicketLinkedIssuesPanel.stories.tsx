import type { Meta, StoryObj } from '@storybook/react'
import { useValues } from 'kea'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { useStorybookMocks } from '~/mocks/browser'

import type { TicketExternalReferenceApi, TicketExternalReferenceStatusApi } from '../../generated/api.schemas'
import { TicketLinkedIssuesPanel } from './TicketLinkedIssuesPanel'

const TICKET_ID = '0190a1b2-0000-7000-8000-000000000001'

const github = {
    id: 11,
    kind: 'github' as 'github' | 'linear',
    display_name: 'example-org',
    icon_url: '',
    config: {},
    created_at: '2024-01-01T00:00:00Z',
}
const linear = { ...github, id: 12, kind: 'linear' as const, display_name: 'Example workspace' }

const references: TicketExternalReferenceApi[] = [
    {
        id: '0190a1b2-0000-7000-8000-0000000000a1',
        provider: 'github',
        external_id: 'web#1234',
        url: 'https://github.com/example-org/web/issues/1234',
        title: 'Checkout button does nothing on Safari',
        created_at: '2024-01-02T00:00:00Z',
        resource_type: 'issue',
        shared_with_customer: false,
    },
    {
        id: '0190a1b2-0000-7000-8000-0000000000a2',
        provider: 'linear',
        external_id: 'ENG-42',
        url: 'https://linear.app/example/issue/ENG-42',
        title: 'Retry payment webhooks after a timeout with a much longer title than fits',
        created_at: '2024-01-03T00:00:00Z',
        resource_type: 'issue',
        shared_with_customer: false,
    },
    {
        id: '0190a1b2-0000-7000-8000-0000000000a3',
        provider: 'github',
        external_id: 'web#1260',
        url: 'https://github.com/example-org/web/pull/1260',
        title: 'Retry the payment webhook after a timeout',
        created_at: '2024-01-04T00:00:00Z',
        resource_type: 'pull_request',
        shared_with_customer: true,
    },
]

const statuses: TicketExternalReferenceStatusApi[] = [
    {
        reference_id: references[0].id,
        category: 'open',
        label: 'Open',
        pull_requests: [
            {
                external_id: 'web#1240',
                title: 'Bind the checkout click handler after hydration',
                url: 'https://github.com/example-org/web/pull/1240',
                state: 'merged',
            },
            {
                external_id: 'web#1251',
                title: 'Add a Safari regression test for checkout',
                url: 'https://github.com/example-org/web/pull/1251',
                state: 'draft',
            },
        ],
    },
    { reference_id: references[1].id, category: 'in_progress', label: 'In review', pull_requests: [] },
    { reference_id: references[2].id, category: 'in_progress', label: 'Changes requested', pull_requests: [] },
]

function PanelStory({
    linked,
    integrations,
}: {
    linked: TicketExternalReferenceApi[]
    integrations: (typeof github)[]
}): JSX.Element {
    useStorybookMocks({
        get: {
            [`/api/projects/:team_id/conversations/tickets/${TICKET_ID}/external_references/`]: linked,
            [`/api/projects/:team_id/conversations/tickets/${TICKET_ID}/external_references/statuses/`]: statuses,
            '/api/projects/:team_id/integrations/': {
                count: integrations.length,
                next: null,
                previous: null,
                results: integrations,
            },
        },
    })
    useValues(integrationsLogic)

    return (
        <div className="w-[380px] p-4">
            <TicketLinkedIssuesPanel ticket={{ id: TICKET_ID }} />
        </div>
    )
}

const meta: Meta<typeof PanelStory> = {
    title: 'Scenes-App/Support/TicketLinkedIssuesPanel',
    component: PanelStory,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        // The panel is used in one sidebar only, so these render as a smoke test without baselines.
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<typeof PanelStory>

export const LinkedIssues: Story = {
    args: { linked: references, integrations: [github, linear] },
}

export const NoLinkedIssues: Story = {
    args: { linked: [], integrations: [github] },
}

export const NoIntegrations: Story = {
    args: { linked: [], integrations: [] },
}
