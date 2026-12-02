import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { TeamType } from '~/types'

import { ReplayTriggers } from './ReplayTriggers'
import { ReplayPlatform, replayTriggersLogic } from './replayTriggersLogic'

const TEAM_WITH_LEGACY_TRIGGERS: Partial<TeamType> = {
    session_recording_url_trigger_config: [{ url: '^https://example\\.com/checkout$', matching: 'regex' }],
    session_recording_event_trigger_config: ['purchase'],
    session_recording_trigger_match_type_config: 'all',
    session_recording_trigger_groups: null,
}

describe('ReplayTriggers mobile tab', () => {
    const renderTab = ({
        v2Enabled,
        todayRailNav,
        platform = 'mobile',
        team = {},
    }: {
        v2Enabled: boolean
        todayRailNav: boolean
        platform?: ReplayPlatform
        team?: Partial<TeamType>
    }): void => {
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.REPLAY_TRIGGERS_V2]: v2Enabled,
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: todayRailNav,
        })
        teamLogic.mount()
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, session_recording_opt_in: true, ...team })
        replayTriggersLogic.mount()
        replayTriggersLogic.actions.selectPlatform(platform)
        render(<ReplayTriggers />)
    }

    beforeEach(() => {
        useMocks({ get: { '/api/environments/:team_id/': MOCK_DEFAULT_TEAM } })
    })

    afterEach(cleanup)

    describe.each([false, true])('with today rail nav %s', (todayRailNav) => {
        it('shows the trigger groups editor when the flag is on', () => {
            renderTab({ v2Enabled: true, todayRailNav })

            expect(screen.getByText(/Trigger groups apply to every platform/)).toBeInTheDocument()
            expect(screen.getByText(/@posthog\/react-native-plugin 3\.0\.0 or later/)).toBeInTheDocument()
            expect(screen.getByText('Trigger groups')).toBeInTheDocument()
            expect(screen.queryByText(/Trigger groups aren't available on mobile yet/)).toBeNull()
        })

        it('keeps the old banner and no editor when the flag is off', () => {
            renderTab({ v2Enabled: false, todayRailNav })

            expect(screen.getByText(/Trigger groups aren't available on mobile yet/)).toBeInTheDocument()
            expect(screen.queryByText(/Trigger groups apply to every platform/)).toBeNull()
            expect(screen.queryByText('Trigger groups')).toBeNull()
        })

        it('mentions screen names in the trigger group URL pattern hint', () => {
            renderTab({ v2Enabled: true, todayRailNav })

            fireEvent.click(screen.getByRole('button', { name: 'Add' }))
            const urlSection = screen.getByText('URL or screen name patterns (regex)').closest('div')?.parentElement
            fireEvent.click(within(urlSection as HTMLElement).getByRole('button', { name: 'Add' }))

            expect(screen.getByText(/CheckoutScreen/)).toBeInTheDocument()
        })

        it.each(['Legacy recording conditions', 'Event emitted', 'Sample rate', 'Duration threshold'])(
            'keeps the legacy control "%s" visible when the flag is on',
            (label) => {
                renderTab({ v2Enabled: true, todayRailNav })

                expect(screen.getAllByText(new RegExp(label)).length).toBeGreaterThan(0)
            }
        )

        it.each([
            ['mobile', 0],
            ['web', 1],
        ] as const)('offers legacy migration on the %s tab %s times', (platform, expected) => {
            renderTab({ v2Enabled: true, todayRailNav, platform, team: TEAM_WITH_LEGACY_TRIGGERS })

            expect(screen.queryAllByText(/Migrate from legacy recording conditions/)).toHaveLength(expected)
        })
    })
})
