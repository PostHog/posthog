import { Meta, StoryObj } from '@storybook/react'
import { waitFor, within } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'

import type { ServiceAccountApi } from '~/generated/core/api.schemas'
import { mswDecorator } from '~/mocks/browser'

import { expect, userEvent } from 'storybook/test'

import { QuillServiceAccountPage } from './QuillServiceAccountPage'
import { ServiceAccountPage } from './ServiceAccountPage'
import { ServiceAccountsTable } from './ServiceAccountsTable'

const account: ServiceAccountApi = {
    id: '11111111-1111-4111-8111-111111111111',
    name: 'Build runner',
    user: {
        id: 2,
        uuid: '22222222-2222-4222-8222-222222222222',
        type: 'service_account',
        first_name: 'Build runner',
        email: 'user-22222222-2222-4222-8222-222222222222@service.posthog.com',
        hedgehog_config: null,
    },
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
}
const meta: Meta<typeof ServiceAccountsTable> = {
    title: 'Scenes-Other/Settings/Organization/Service accounts',
    component: ServiceAccountsTable,
    args: { organizationId: 'test-organization' },
    parameters: {
        mockDate: '2026-01-10',
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/organizations/:organization_id/service_accounts/': { results: [account], next: null },
                '/api/organizations/:organization_id/service_accounts/:id/': account,
                '/api/organizations/:organization_id/service_accounts/:id/api_keys/': [
                    {
                        id: 'example-key',
                        label: 'Build reports',
                        mask_value: 'phx_...demo',
                        scopes: ['insight:read'],
                        scoped_teams: null,
                        scoped_organizations: null,
                        created_at: '2026-01-02T00:00:00Z',
                        last_used_at: null,
                        expires_at: null,
                        description: null,
                        last_rolled_at: null,
                    },
                ],
            },
            post: {
                '/api/organizations/:organization_id/service_accounts/': [201, account],
                '/api/organizations/:organization_id/service_accounts/:id/disable/': { ...account, is_active: false },
                '/api/organizations/:organization_id/service_accounts/:id/enable/': account,
            },
        }),
    ],
}
export default meta

type Story = StoryObj<typeof ServiceAccountsTable>

export const List: Story = {}
export const Details: Story = {
    render: () => <ServiceAccountPage organizationId="test-organization" accountId={account.id} />,
}
export const Create: Story = {
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByText('Create service account'))
    },
}
export const QuillList: Story = { parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] } }
export const QuillDetails: Story = {
    render: () => <QuillServiceAccountPage organizationId="test-organization" accountId={account.id} />,
    parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}
export const QuillCreate: Story = { ...Create, parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] } }
export const Rename: Story = {
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Actions for Build runner' }))
        await userEvent.click(await within(document.body).findByText('Rename', { exact: true }))
        await within(document.body).findByRole('dialog')
    },
}
export const QuillRename: Story = { ...Rename, parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] } }
export const Empty: Story = {
    decorators: [
        mswDecorator({ get: { '/api/organizations/:organization_id/service_accounts/': { results: [], next: null } } }),
    ],
}
export const LoadError: Story = {
    decorators: [
        mswDecorator({
            get: { '/api/organizations/:organization_id/service_accounts/': [500, { detail: 'Unavailable' }] },
        }),
    ],
}

export const CreateKey: Story = {
    ...Details,
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Create API key' }))
    },
}
export const QuillCreateKey: Story = {
    ...QuillDetails,
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Create API key…' }))
    },
}

export const EditKey: Story = {
    ...Details,
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Actions for Build reports' }))
        await userEvent.click(await within(document.body).findByText('Edit', { exact: true }))
    },
}
export const RollKey: Story = {
    ...Details,
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Actions for Build reports' }))
        await userEvent.click(await within(document.body).findByText(/^Roll(?:…)?$/))
    },
}
export const DeleteKey: Story = {
    ...Details,
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByRole('button', { name: 'Actions for Build reports' }))
        await userEvent.click(await within(document.body).findByText('Delete', { exact: true }))
    },
}
export const QuillEditKey: Story = { ...EditKey, render: QuillDetails.render, parameters: QuillDetails.parameters }
export const QuillRollKey: Story = { ...RollKey, render: QuillDetails.render, parameters: QuillDetails.parameters }
export const QuillDeleteKey: Story = { ...DeleteKey, render: QuillDetails.render, parameters: QuillDetails.parameters }

export const ChangeAccountStatus: Story = {
    ...Details,
    play: async ({ canvasElement }) => {
        const page = within(canvasElement)
        for (const action of ['Disable', 'Enable']) {
            await userEvent.click(await page.findByRole('switch', { name: 'Service account enabled' }))
            const dialog = await within(document.body).findByRole('dialog')
            await userEvent.click(await within(dialog).findByRole('button', { name: action }))
            await waitFor(() => expect(dialog).not.toBeInTheDocument())
            await page.findByRole('switch', {
                name: 'Service account enabled',
                checked: action === 'Enable',
            })
        }
    },
}
export const QuillChangeAccountStatus: Story = {
    ...ChangeAccountStatus,
    render: QuillDetails.render,
    parameters: QuillDetails.parameters,
}
