import { act, cleanup, fireEvent, render, within } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { DropdownMenu, DropdownMenuContent } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import * as featureFlags from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { SidePanelSupport } from '~/layout/navigation-3000/sidepanel/panels/support/SidePanelSupport'
import { SupportBookingCallout } from '~/layout/support/SupportBookingCallout'
import { QuillSupportBookingCard } from '~/layout/support/SupportBookingCard'
import preflightJson from '~/mocks/fixtures/_preflight.json'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    liveTicketsLogic,
    sidepanelTicketsLogic,
} from 'products/conversations/frontend/components/SidePanel/sidepanelTicketsLogic'

import { TodayHelpSupportItem } from './TodayHelpSupportItem'
import { TodaySupportPanel } from './TodaySupportPanel'
import { TodayTopBarPanelTabs } from './TodayTopBarPanelTabs'

describe('support ticket fetching', () => {
    let getTickets: jest.Mock

    beforeEach(() => {
        window.localStorage.clear()
        useMocks({ get: { '/_preflight': { ...preflightJson, cloud: true, realm: 'cloud' } } })
        initKeaTests()
        getTickets = jest.fn().mockResolvedValue({ results: [] })
        ;(posthog as any).conversations = { isAvailable: () => true, getTickets }
        preflightLogic.mount()
        preflightLogic.actions.loadPreflightSuccess({ cloud: true, is_debug: false } as any)
    })

    afterEach(() => {
        cleanup()
        delete (posthog as any).conversations
    })

    it('does not fetch from the top bar, which renders on every page', async () => {
        const { getByLabelText, unmount } = render(<TodayTopBarPanelTabs />)
        expect(getByLabelText('Support')).toBeTruthy()

        await expectLogic(sidepanelTicketsLogic).toFinishAllListeners()

        expect(getTickets).not.toHaveBeenCalled()
        unmount()
    })

    it('shows the open ticket count in the account menu once loaded, without polling', async () => {
        getTickets.mockResolvedValue({
            results: [
                { id: 't1', status: 'open', message_count: 1, created_at: '2026-07-13T00:00:00Z' },
                { id: 't2', status: 'resolved', message_count: 1, created_at: '2026-07-12T00:00:00Z' },
            ],
        })
        const { findByText, queryByText, unmount } = render(
            <DropdownMenu open>
                <DropdownMenuContent>
                    <TodayHelpSupportItem />
                </DropdownMenuContent>
            </DropdownMenu>
        )

        expect(queryByText('No open tickets')).toBeNull()
        expect(await findByText('1 open ticket')).toBeTruthy()
        expect(getTickets).toHaveBeenCalledTimes(1)
        expect(liveTicketsLogic.isMounted()).toBe(false)
        unmount()
    })

    it.each([
        ['sidebar', FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED, QuillSupportBookingCard],
        [
            'popup',
            FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED,
            () => <SupportBookingCallout onClose={() => {}} />,
        ],
    ])('uses the %s flag payload for booking content, with safe fallbacks', (_placement, flag, Surface) => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'test',
        })
        const payload = jest
            .spyOn(featureFlags, 'getFeatureFlagPayload')
            .mockImplementation((key) =>
                key === flag
                    ? {
                          url: 'https://example.com/book',
                          title: 'Custom title',
                          subtitle: 'Custom subtitle',
                          button_label: 'Schedule time',
                      }
                    : undefined
            )
        const { getByLabelText, getByText, rerender } = render(<Surface />)
        expect(getByLabelText('Schedule time (opens in a new tab)').getAttribute('href')).toBe(
            'https://example.com/book'
        )
        expect(getByText('Schedule time')).toBeTruthy()
        expect(getByText('Custom title')).toBeTruthy()
        expect(getByText('Custom subtitle')).toBeTruthy()

        for (const invalid of [
            undefined,
            { url: '', title: '', subtitle: ' ', button_label: ' ' },
            { url: 'javascript:alert(1)', title: 1, subtitle: null, button_label: 123 },
        ]) {
            payload.mockReturnValue(invalid)
            rerender(<Surface />)
            expect(getByLabelText('Book a call (opens in a new tab)').getAttribute('href')).toBe(
                'https://calendly.com/posthog-onboarding-team'
            )
            expect(getByText('Talk to the PostHog team')).toBeTruthy()
            expect(
                getByText('Get advice on what to track and how to get more out of the data you already collect.')
            ).toBeTruthy()
        }
        payload.mockRestore()
    })

    it.each([
        ['the Today panel', TodaySupportPanel],
        ['the side panel', SidePanelSupport],
    ])('fetches from %s and keeps existing tickets reachable on a free plan', async (_case, Surface) => {
        getTickets.mockResolvedValue({
            results: [{ id: 't1', status: 'open', message_count: 1, created_at: '2026-07-13T00:00:00Z' }],
        })
        const { findByText, unmount } = render(<Surface />)

        expect(await findByText('Your tickets')).toBeTruthy()
        unmount()
    })

    it.each([
        ['the Today panel', TodaySupportPanel],
        ['the classic side panel', SidePanelSupport],
    ])('offers and tracks booking for the test variant in %s', async (_case, Surface) => {
        const bookingLinkLabel = 'Book a call (opens in a new tab)'
        const eventProperties = { placement: 'support_panel' }
        const capture = jest.spyOn(posthog, 'capture')
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'control',
        })
        const { findByText, getByLabelText, queryByLabelText, unmount } = render(<Surface />)
        await findByText('Chat with PostHog AI')
        expect(queryByLabelText(bookingLinkLabel)).toBeNull()
        expect(capture).not.toHaveBeenCalledWith('onboarding booking link shown', eventProperties)

        act(() => {
            featureFlagLogic.actions.setFeatureFlags([], {
                [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'test',
            })
        })
        const link = getByLabelText(bookingLinkLabel)
        expect(link.getAttribute('href')).toBe('https://calendly.com/posthog-onboarding-team')
        expect(link.getAttribute('target')).toBe('_blank')
        expect(capture).toHaveBeenCalledWith('onboarding booking link shown', eventProperties)
        expect(capture).not.toHaveBeenCalledWith('onboarding-book-call-clicked', { location: 'support_sidebar' })
        fireEvent.click(link)
        expect(capture).toHaveBeenCalledWith('onboarding-book-call-clicked', { location: 'support_sidebar' })

        unmount()
        capture.mockRestore()
    })

    it.each([
        ['the Today panel', TodaySupportPanel],
        ['the classic side panel', SidePanelSupport],
    ])('shows the focused teammate’s bio in %s', async (_case, Surface) => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED]: 'test',
        })
        const { findByLabelText, findByRole, unmount } = render(<Surface />)
        await act(async () => {
            await expectLogic(preflightLogic).toFinishAllListeners()
        })
        const portrait = await findByLabelText('Jordan Terry')
        fireEvent.keyDown(document.body, { key: 'Tab' })
        act(() => portrait.focus())

        expect(document.activeElement?.getAttribute('aria-label')).toBe('Jordan Terry')
        const tooltip = within(await findByRole('tooltip'))
        expect(tooltip.getByText('Jordan Terry')).toBeTruthy()
        expect(tooltip.getByText(/background in software engineering and customer support/)).toBeTruthy()
        unmount()
    })
})
