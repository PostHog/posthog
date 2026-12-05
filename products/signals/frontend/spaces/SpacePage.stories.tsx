import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import type { SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { SpacePage } from './SpacePage'
import { inboxSpaceUrl } from './spaceUrls'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails. Watch checkout drop-offs and payment retries.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [
        {
            id: 'goal-1',
            text: 'Keep checkout completion above 65% on web and mobile.',
            position: 0,
            insight: null,
        },
    ],
    counts: { open_reports: 4, scouts: 2, open_specs: 1 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const meta: Meta<typeof SpacePage> = {
    title: 'Scenes-App/Signals/Spaces/Space page',
    component: SpacePage,
    args: {
        spaceId: SPACE_ID,
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
            },
        }),
    ],
    parameters: {
        layout: 'padded',
        mockDate: '2026-12-05 12:00:00',
        pageUrl: inboxSpaceUrl(SPACE_ID),
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
        },
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: 'text=Checkout',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpacePage>

export const Overview: Story = {}

export const SpecsTabFromUrl: Story = {
    parameters: {
        pageUrl: inboxSpaceUrl(SPACE_ID, 'specs'),
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-placeholder"]',
        },
    },
}

export const PhoneWidth: Story = {
    render: (args) => (
        <div className="w-[390px] border border-border bg-background">
            <SpacePage {...args} />
        </div>
    ),
}

export const PhoneWidthRenaming: Story = {
    render: (args) => (
        <div className="w-[360px] border border-border bg-background">
            <SpacePage {...args} />
        </div>
    ),
    play: async ({ canvasElement }) => {
        const renameButton = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLButtonElement>('[data-attr="inbox-space-rename-start"]')
            if (!button) {
                throw new Error('Rename button not rendered yet')
            }
            return button
        })
        await userEvent.click(renameButton)
        await waitFor(() => {
            if (!canvasElement.querySelector('[data-attr="inbox-space-rename-input"]')) {
                throw new Error('Rename input not rendered yet')
            }
        })
    },
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-rename-input"]',
        },
    },
}
