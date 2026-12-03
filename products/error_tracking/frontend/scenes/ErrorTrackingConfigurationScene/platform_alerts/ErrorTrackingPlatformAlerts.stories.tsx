import { MOCK_DEFAULT_ORGANIZATION_MEMBER } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { mswDecorator } from '~/mocks/browser'

import { expect, userEvent } from 'storybook/test'

import { ISSUE_ALERT } from './errorTrackingAlertFixture'
import { ErrorTrackingPlatformAlerts } from './ErrorTrackingPlatformAlerts'

const ALERTS_ENDPOINT = '/api/projects/:team_id/platform_alerts/'
const meta: Meta<typeof ErrorTrackingPlatformAlerts> = {
    component: ErrorTrackingPlatformAlerts,
    title: 'Scenes-App/Error Tracking/Settings/Alerts',
    decorators: [
        mswDecorator({
            get: {
                '/api/organizations/:organization_id/members/': { results: [MOCK_DEFAULT_ORGANIZATION_MEMBER] },
                '/api/organizations/:organization_id/roles/': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [{ id: '0192a5b0-0000-7000-8000-000000000001', name: 'On-call', members: [] }],
                },
            },
        }),
    ],
    parameters: { layout: 'padded', featureFlags: [FEATURE_FLAGS.PLATFORM_ALERTS_SOURCE_ERROR_TRACKING] },
}
export default meta
type Story = StoryObj<typeof ErrorTrackingPlatformAlerts>

const enabledAndDisabled = {
    count: 2,
    next: null,
    previous: null,
    results: [
        { ...ISSUE_ALERT, destination_types: ['slack', 'webhook', 'email', 'in_app'] },
        { ...ISSUE_ALERT, id: '0192a5b0-0000-7000-8000-000000000002', name: 'API issues', enabled: false },
    ],
}

export const Alerts: Story = {
    parameters: {
        msw: { mocks: { get: { [ALERTS_ENDPOINT]: enabledAndDisabled } } },
        testOptions: { waitForSelector: 'text=Checkout issue changes' },
    },
}

export const LoadFailed: Story = {
    decorators: [
        (Story) => (
            <div className="w-130">
                <Story />
            </div>
        ),
    ],
    parameters: {
        msw: { mocks: { get: { [ALERTS_ENDPOINT]: () => [500, { detail: 'Could not load alerts' }] } } },
        testOptions: { waitForSelector: 'text=Could not load Error tracking alerts.' },
    },
}

export const QueuedDestination: Story = {
    parameters: {
        msw: { mocks: { get: { [ALERTS_ENDPOINT]: enabledAndDisabled } } },
        testOptions: { snapshotBrowsers: [] },
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('Checkout issue changes')
        await userEvent.click(canvas.getByText('New alert'))
        const body = within(canvasElement.ownerDocument.body)
        const dialog = within(await body.findByRole('dialog'))
        await userEvent.click(dialog.getByRole('button', { name: 'Add destination' }))
        await userEvent.click(dialog.getByRole('button', { name: 'Notification type' }))
        await userEvent.click(body.getByText('Webhook', { exact: true }))
        await userEvent.type(dialog.getByLabelText('Destination URL'), 'https://example.com/alerts')
        await userEvent.click(dialog.getByRole('button', { name: 'Add' }))
        await expect(await dialog.findByText('Pending')).toBeVisible()
        await expect(dialog.getByText('https://example.com')).toBeVisible()
    },
}

export const NewAlertQuill: Story = {
    decorators: [
        (Story) => (
            <QuillSurfaceContext.Provider value={true}>
                <div data-quill className="w-full max-w-130">
                    <Story />
                </div>
            </QuillSurfaceContext.Provider>
        ),
    ],
    parameters: {
        msw: { mocks: { get: { [ALERTS_ENDPOINT]: { count: 0, next: null, previous: null, results: [] } } } },
        testOptions: { waitForSelector: '[role="dialog"]', snapshotTargetSelector: '[role="dialog"]' },
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('No alerts yet. Create one to get notified when an issue changes.')
        await userEvent.click(canvas.getByText('New alert'))
        const dialog = await within(canvasElement.ownerDocument.body).findByRole('dialog')
        await expect(dialog).toBeVisible()
    },
}

export const DestinationFormQuill: Story = {
    ...NewAlertQuill,
    parameters: {
        msw: { mocks: { get: { [ALERTS_ENDPOINT]: { count: 0, next: null, previous: null, results: [] } } } },
        testOptions: { snapshotBrowsers: [] },
    },
    play: async (context) => {
        await NewAlertQuill.play?.(context)
        const body = within(context.canvasElement.ownerDocument.body)
        const dialog = within(await body.findByRole('dialog'))
        await userEvent.click(dialog.getByRole('button', { name: 'Add destination' }))
        await userEvent.click(dialog.getByRole('combobox', { name: 'Notification type' }))
        await userEvent.click(body.getByText('Webhook', { exact: true }))
        await expect(await dialog.findByLabelText('Destination URL')).toBeVisible()
    },
}
