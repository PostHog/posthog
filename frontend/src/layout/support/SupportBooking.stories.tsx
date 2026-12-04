import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_USER } from 'lib/api.mock'

import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import { Button } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import {
    getFileSystemFrequentListUrl,
    getFileSystemHomeFolderCreateUrl,
    getOauthConnectedAppsListUrl,
} from '~/generated/core/api'
import { mswDecorator, useStorybookMocks } from '~/mocks/browser'
import preflight from '~/mocks/fixtures/_preflight.json'
import { EMPTY_PAGINATED_RESPONSE } from '~/mocks/handlers'

import dashboard from 'products/dashboards/frontend/__mocks__/dashboard1.json'
import { getDashboardsRetrieveUrl } from 'products/dashboards/frontend/generated/api'
import {
    getProductPushCampaignActiveRetrieveUrl,
    getSupportBookingPopupClaimCreateUrl,
} from 'products/growth/frontend/generated/api'
import { getSignalsReportsListUrl, getSignalsScoutConfigListUrl } from 'products/signals/frontend/generated/api'
import { getTaskActivityListUrl, getTaskChannelsListUrl } from 'products/tasks/frontend/generated/api'
import { getTodayHighlightsRetrieveUrl, getTodayPulsePinsRetrieveUrl } from 'products/today/frontend/generated/api'
import type { HighlightsApi } from 'products/today/frontend/generated/api.schemas'

import { SupportBookingCallout } from './SupportBookingCallout'
import { QuillSupportBookingCard } from './SupportBookingCard'

const bookingLinkSelector = '[data-attr="onboarding-booking-link"]'
const popupSelector = '[data-attr="onboarding-booking-popup"]'

const eligibleOrganization = mswDecorator({
    post: {
        [getSupportBookingPopupClaimCreateUrl(MOCK_DEFAULT_ORGANIZATION.id)]: [200, { claimed: true, retry_after: 0 }],
    },
})

const highlights: HighlightsApi = {
    status: 'ready',
    day: '2026-09-28',
    generated_at: '2026-09-28T18:00:00Z',
    refresh_at: '2026-09-29T00:00:00Z',
    items: [],
    pulse: [],
    pulse_slots: [],
    pins: [],
}

const noHealthIssues = { total: 0, by_severity: {}, by_kind: {} }

const home = mswDecorator({
    get: {
        [getTodayHighlightsRetrieveUrl(':team_id')]: highlights,
        [getTodayPulsePinsRetrieveUrl(':team_id')]: { pins: [], hidden: [] },
        [getSignalsReportsListUrl(':team_id')]: EMPTY_PAGINATED_RESPONSE,
        [getSignalsScoutConfigListUrl(':team_id')]: [],
        [getTaskActivityListUrl(':team_id')]: { results: [], unread_count: 0, next_before: null },
        [getTaskChannelsListUrl(':team_id')]: [],
        [getFileSystemFrequentListUrl(':team_id')]: [],
        [getDashboardsRetrieveUrl(':team_id', dashboard.id)]: { ...dashboard, tiles: [] },
        [getProductPushCampaignActiveRetrieveUrl(MOCK_DEFAULT_ORGANIZATION.id)]: [204],
        [getOauthConnectedAppsListUrl()]: [],
        '/api/projects/:team_id/health_issues/summary/': { unsnoozed: noHealthIssues, snoozed: noHealthIssues },
    },
    post: {
        [getFileSystemHomeFolderCreateUrl(':team_id')]: { id: 'home-folder', path: 'Home' },
    },
})

const withHomeUser: Decorator = function HomeUser(Story, { globals }) {
    useStorybookMocks({
        get: {
            '/api/users/@me/': {
                ...MOCK_DEFAULT_USER,
                theme_mode: globals.theme === 'dark' ? 'dark' : 'light',
                has_seen_product_intro_for: {
                    ...MOCK_DEFAULT_USER.has_seen_product_intro_for,
                    today_rail_customize: true,
                },
            },
        },
    })
    return <Story />
}

function StandalonePopup(): JSX.Element {
    const [open, setOpen] = useState(true)
    return (
        <div className="flex min-h-screen items-center justify-center">
            {open ? (
                <SupportBookingCallout onClose={() => setOpen(false)} />
            ) : (
                <Button onClick={() => setOpen(true)}>Show booking popup</Button>
            )}
        </div>
    )
}

const meta = {
    title: 'Components/Support booking',
    decorators: [mswDecorator({ get: { '/_preflight': { ...preflight, cloud: true, realm: 'cloud' } } })],
    parameters: { mockDate: '2026-09-28 18:30:00' },
} satisfies Meta
export default meta

type Story = StoryObj<typeof meta>

export const SidebarCard: Story = {
    parameters: {
        featureFlags: { [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'test' },
    },
    render: () => (
        <div className="w-72">
            <QuillSupportBookingCard />
        </div>
    ),
}

export const Popup: Story = {
    parameters: {
        layout: 'fullscreen',
        testOptions: { waitForSelector: popupSelector },
    },
    render: () => <StandalonePopup />,
}

export const SidebarCardOnHome: Story = {
    decorators: [home, withHomeUser],
    parameters: {
        layout: 'fullscreen',
        pageUrl: `${urls.projectHomepage()}#panel=support`,
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'test',
        },
        testOptions: { includeNavigationInSnapshot: true, waitForSelector: bookingLinkSelector },
    },
    render: () => <App />,
}

export const PopupOnHome: Story = {
    decorators: [home, withHomeUser, eligibleOrganization],
    parameters: {
        layout: 'fullscreen',
        pageUrl: urls.projectHomepage(),
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED]: true,
        },
        testOptions: { includeNavigationInSnapshot: true, waitForSelector: popupSelector },
    },
    render: () => <App />,
}
