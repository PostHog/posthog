import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { IntegrationType } from '~/types'

import type { SignalScoutConfigApi } from 'products/signals/frontend/generated/api.schemas'

import { mockScoutConfigs } from '../../../__mocks__/scoutConfigs'
import { ScoutMessagesSection } from './ScoutMessagesSection'

jest.mock('lib/utils/accessControlUtils', () => ({
    ...jest.requireActual('lib/utils/accessControlUtils'),
    getAccessControlDisabledReason: jest.fn(() => null),
}))

// The pickers search the Slack workspace over the network, so a stub stands in with one pick each.
jest.mock('lib/integrations/SlackIntegrationHelpers', () => ({
    SlackChannelPicker: ({ onChange, value }: { onChange: (value: string[]) => void; value: string[] }) => (
        <button type="button" onClick={() => onChange([...value, 'C0456DEF789|#alerts'])}>
            Pick channel
        </button>
    ),
    SlackUserPicker: ({ onChange, values }: { onChange: (values: string[]) => void; values: string[] }) => (
        <button type="button" onClick={() => onChange([...values, 'U0123ABC456|@ana'])}>
            Pick person
        </button>
    ),
}))

const mockGetAccessControlDisabledReason = getAccessControlDisabledReason as jest.MockedFunction<
    typeof getAccessControlDisabledReason
>

const WORKSPACE = { id: 1, kind: 'slack', display_name: 'PostHog' } as IntegrationType
const ROUTE = {
    key: 'big-change',
    when: 'A pull request from outside the team changes billing',
    to: [{ type: 'slack_dm' as const, user: 'U0123ABC456|@ana' }],
}
const DESTINATIONS = {
    slack: { integration_id: 1, channel: 'C0999XYZ000|#reports', thread_reports: false },
    inbox: false,
    webhook: { hog_function_id: 'hog-1' },
}

function makeConfig(overrides: Partial<SignalScoutConfigApi> = {}): SignalScoutConfigApi {
    return {
        ...mockScoutConfigs[0],
        id: 'config-1',
        output_destinations: DESTINATIONS,
        max_messages_per_day: null,
        message_cap: 5,
        message_cap_default: 5,
        message_cap_ceiling: 24,
        spend_limit_usd: null,
        spend_limit_window: null,
        spend_in_window_usd: null,
        spend_limit_reached: false,
        spend_limit_resumes_at: null,
        ...overrides,
    }
}

function renderOpen(config: SignalScoutConfigApi, onUpdate = jest.fn()): ReturnType<typeof render> {
    const view = render(<ScoutMessagesSection config={config} onUpdate={onUpdate} />)
    fireEvent.click(screen.getByText('Messages'))
    return view
}

describe('ScoutMessagesSection', () => {
    beforeEach(() => {
        initKeaTests()
        mockGetAccessControlDisabledReason.mockReturnValue(null)
        useMocks({ get: { '/api/projects/:team_id/integrations/': () => [200, { results: [WORKSPACE] }] } })
    })
    afterEach(cleanup)

    it.each([
        ['no routes', makeConfig(), ['Off']],
        [
            'a route on the project default',
            makeConfig({ output_destinations: { ...DESTINATIONS, messages: [ROUTE] } }),
            ['1 route', 'Up to 5 messages a day (default)'],
        ],
        // 0 keeps the routes and stops sending, so the header must not read like a live route.
        [
            'a route with sending turned off',
            makeConfig({
                output_destinations: { ...DESTINATIONS, messages: [ROUTE] },
                max_messages_per_day: 0,
                message_cap: 0,
            }),
            ['1 route', 'Sending off'],
        ],
    ])('summarizes %s in the header', (_name, config, expected) => {
        render(<ScoutMessagesSection config={config} onUpdate={jest.fn()} />)

        for (const text of expected) {
            expect(screen.getByText(text)).toBeInTheDocument()
        }
    })

    it('saves a new route with the stored Slack destination, inbox opt-out, and webhook kept', async () => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig(), onUpdate)

        fireEvent.click(await screen.findByText('Add route'))
        fireEvent.change(screen.getByLabelText('Route name'), { target: { value: 'Big Change' } })
        fireEvent.change(screen.getByLabelText('Send a message when'), { target: { value: ROUTE.when } })
        fireEvent.click(await screen.findByText('Pick person'))
        fireEvent.click(screen.getByText('Save messages'))

        expect(onUpdate).toHaveBeenCalledWith('config-1', {
            output_destinations: { ...DESTINATIONS, messages: [ROUTE] },
        })
    })

    it('blocks a save until a new route names a recipient', async () => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig(), onUpdate)

        fireEvent.click(await screen.findByText('Add route'))
        fireEvent.change(screen.getByLabelText('Route name'), { target: { value: 'big-change' } })
        fireEvent.change(screen.getByLabelText('Send a message when'), { target: { value: ROUTE.when } })
        fireEvent.click(screen.getByText('Save messages'))

        expect(screen.getAllByText('Pick a channel or at least one person').length).toBeGreaterThan(0)
        expect(onUpdate).not.toHaveBeenCalled()
    })

    it('saves an empty route list when the last route is removed', () => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig({ output_destinations: { ...DESTINATIONS, messages: [ROUTE] } }), onUpdate)

        fireEvent.click(screen.getByLabelText('Remove route'))
        fireEvent.click(screen.getByText('Save messages'))

        expect(onUpdate).toHaveBeenCalledWith('config-1', { output_destinations: { ...DESTINATIONS, messages: [] } })
    })

    it.each<[string, number | null, (() => void) | string, number | null]>([
        ['sets an explicit 0 over the default', null, '0', 0],
        ['sets a limit under the ceiling', null, '12', 12],
        [
            'reverts a stored limit to the project default',
            3,
            () => fireEvent.click(screen.getByText('Use the project default')),
            null,
        ],
    ])('%s', (_name, stored, edit, expected) => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig({ max_messages_per_day: stored, message_cap: stored ?? 5 }), onUpdate)

        if (typeof edit === 'string') {
            fireEvent.change(screen.getByLabelText('Daily message limit'), { target: { value: edit } })
        } else {
            edit()
        }
        fireEvent.click(screen.getByText('Save messages'))

        expect(onUpdate).toHaveBeenCalledWith('config-1', { max_messages_per_day: expected })
    })

    // Null is the server default, which combines, so the switch must read it as on.
    it.each<[boolean | null, boolean]>([
        [null, false],
        [false, true],
    ])('toggles a stored combine setting of %s and saves %s at once', (stored, expected) => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig({ combine_messages: stored }), onUpdate)

        const toggle = screen.getByLabelText('Combine messages to the same place')
        expect(toggle).toHaveAttribute('aria-checked', String(!expected))
        fireEvent.click(toggle)

        expect(onUpdate).toHaveBeenCalledWith('config-1', { combine_messages: expected })
    })

    it('shows the project default in an empty limit field and refuses a limit above the ceiling', () => {
        const onUpdate = jest.fn()
        renderOpen(makeConfig(), onUpdate)

        const limit = screen.getByLabelText('Daily message limit')
        expect(limit).toHaveAttribute('placeholder', 'Default (5)')
        fireEvent.change(limit, { target: { value: '25' } })
        fireEvent.click(screen.getByText('Save messages'))

        expect(onUpdate).not.toHaveBeenCalled()
    })

    it('keeps the typed routes on screen when the save is refused', () => {
        const onUpdate = jest.fn()
        const config = makeConfig({ output_destinations: { ...DESTINATIONS, messages: [ROUTE] } })
        const { rerender } = renderOpen(config, onUpdate)

        fireEvent.change(screen.getByLabelText('Route name'), { target: { value: 'renamed' } })
        fireEvent.click(screen.getByText('Save messages'))
        rerender(<ScoutMessagesSection config={config} onUpdate={onUpdate} updating />)
        rerender(<ScoutMessagesSection config={config} onUpdate={onUpdate} updating={false} />)

        expect(screen.getByLabelText('Route name')).toHaveValue('renamed')
    })

    it('shows routes to someone without skill editor access without letting them change anything', () => {
        mockGetAccessControlDisabledReason.mockReturnValue("You don't have sufficient permissions for this skill.")
        const onUpdate = jest.fn()
        renderOpen(makeConfig({ output_destinations: { ...DESTINATIONS, messages: [ROUTE] } }), onUpdate)

        expect(screen.getByLabelText('Route name')).toBeDisabled()
        fireEvent.click(screen.getByText('Add route'))
        fireEvent.click(screen.getByLabelText('Remove route'))
        fireEvent.click(screen.getByText('Save messages'))

        expect(screen.getAllByLabelText('Route name')).toHaveLength(1)
        expect(onUpdate).not.toHaveBeenCalled()
    })
})
