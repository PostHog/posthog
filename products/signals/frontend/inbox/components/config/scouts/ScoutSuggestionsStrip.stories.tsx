import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'
import { useMountedLogic } from 'kea'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import {
    mockScoutConfigs,
    mockScoutRuns,
    mockScoutSuggestions,
    mockScoutSuggestionSet,
} from '../../../__mocks__/scoutConfigs'
import { scoutSuggestionsLogic } from '../../../logics/scoutSuggestionsLogic'
import { ScoutsRoster } from './ScoutsRoster'

// The "Suggested scouts" strip above the roster. Use these to check how the batch reads
// when it has aged, when it shrank to one pick, and when the last scan failed.

const SUGGESTIONS_URL = '/api/projects/:id/signals/scout/suggestions/'

/** The strip opens collapsed, so the stories open it unless one asks for the collapsed line. */
function StripState({
    collapsed,
    refreshing,
    children,
}: {
    collapsed: boolean
    refreshing: boolean
    children: React.ReactNode
}): JSX.Element {
    const logic = useMountedLogic(scoutSuggestionsLogic)
    useEffect(() => {
        logic.actions.showStrip()
        logic.actions.setCollapsed(collapsed)
        if (refreshing) {
            const baseline = mockScoutSuggestionSet()
            logic.actions.startRefreshPolling({
                startedAt: Date.now(),
                baselineGeneratedAt: baseline.generated_at,
                baselineStatus: baseline.status,
            })
        }
        return () => logic.actions.refreshFinished()
    }, [logic, collapsed, refreshing])
    return <>{children}</>
}

const meta: Meta<typeof ScoutsRoster> = {
    title: 'Scenes-App/Inbox/ScoutSuggestionsStrip',
    component: ScoutsRoster,
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-06-11',
        featureFlags: {
            [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true,
        },
        testOptions: { waitForLoadersToDisappear: false },
    },
    decorators: [
        (Story, { parameters }) => (
            <StripState collapsed={parameters.stripCollapsed === true} refreshing={parameters.stripRefreshing === true}>
                <Story />
            </StripState>
        ),
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [200, mockScoutConfigs],
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, mockScoutRuns(mockScoutConfigs)],
                '/api/projects/:id/signals/scout/runs/findings/summary/': () => [200, null],
                '/api/projects/:id/signals/scout/metadata/current/': () => [200, null],
                '/api/projects/:id/signals/scout/scratchpad/': () => [200, []],
            },
            post: {
                '/api/projects/:id/signals/scout/suggestions/refresh/': () => [200, { workflow_id: 'workflow-1' }],
            },
        }),
    ],
}
export default meta

type Story = StoryObj<typeof ScoutsRoster>

export const Fresh: Story = {
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// How the strip opens on a first visit: one bar naming the picks, until Show suggestions opens it.
export const Collapsed: Story = {
    parameters: { stripCollapsed: true },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// The steady state: any scout turned on or off since the scan flips the batch to stale. The picks
// are still valid, so this is a footer note rather than an error.
export const Stale: Story = {
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ status: 'stale' })] },
        }),
    ],
}

// The test arm of the prominence experiment: the collapsed bar gets an accent box and a primary button.
// Expanded, the strip goes back to the default box.
export const ProminentCollapsed: Story = {
    parameters: {
        stripCollapsed: true,
        featureFlags: { [FEATURE_FLAGS.SCOUT_SUGGESTIONS_PROMINENT]: 'test' },
        testOptions: { waitForLoadersToDisappear: false, snapshotBrowsers: [] },
    },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// A pick from a batch stored before goals existed, with its evidence open: the row falls back to the
// first sentence of the evidence, and the full text keeps its cited link.
export const EvidenceOpen: Story = {
    play: async ({ canvasElement }) => {
        await userEvent.click((await within(canvasElement).findAllByText('Why this?'))[0])
    },
    decorators: [
        mswDecorator({
            get: {
                [SUGGESTIONS_URL]: () => [
                    200,
                    mockScoutSuggestionSet({
                        items: [
                            {
                                ...mockScoutSuggestions[0],
                                goal: '',
                                why_here:
                                    'Checkout is the slowest page in this project on every Core Web Vital, and it has been getting slower for three weeks. Nothing in your fleet reads web vitals today, so a regression here only shows up once someone opens [web analytics](https://example.com/web) and looks.',
                            },
                            ...mockScoutSuggestions.slice(1),
                        ],
                    }),
                ],
            },
        }),
    ],
}

// A batch shrinks on its own as its picks get created, so one row has to look deliberate.
export const SingleRow: Story = {
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ items: [mockScoutSuggestions[1]] })] },
        }),
    ],
}

// The prior picks stay on screen when a scan fails, since they are still the best batch we have.
export const LastScanFailed: Story = {
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ status: 'failed' })] },
        }),
    ],
}

// A project too quiet for a scheduled scan keeps its prior picks, so the footer is what says the
// scan was skipped rather than run.
export const LowActivity: Story = {
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ status: 'low_activity' })] },
        }),
    ],
}

// Every pick acted on or dismissed. No strip at all: an empty box helps nobody, and the scene
// header's "Suggest a scout" button is what asks for a new batch.
export const NothingLeft: Story = {
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ items: [] })] },
        }),
    ],
}

// A scan over a batch that already has picks: they stay readable until it replaces them.
export const Scanning: Story = {
    parameters: { stripRefreshing: true },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// A scan still running after the strip was collapsed: the bar keeps naming the picks and the note
// says how long the scan has been going.
export const ScanningCollapsed: Story = {
    parameters: { stripCollapsed: true, stripRefreshing: true },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// The one case skeletons are left for: every pick was acted on while the scan ran.
export const ScanningWithNothingToShow: Story = {
    parameters: { stripRefreshing: true },
    decorators: [
        mswDecorator({
            get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet({ items: [] })] },
        }),
    ],
}

// No batch has ever been generated, so the roster looks exactly as it did before the strip existed.
export const NeverGenerated: Story = {
    decorators: [
        mswDecorator({
            get: {
                [SUGGESTIONS_URL]: () => [
                    200,
                    mockScoutSuggestionSet({ status: 'empty', generated_at: null, items: [] }),
                ],
            },
        }),
    ],
}

// An empty fleet gets the same rows as the body of the empty state.
export const EmptyFleet: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [200, []],
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, []],
                [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()],
            },
        }),
    ],
}

// The narrow scene a sidebar plus an open side panel leaves: the actions wrap under the text.
export const Narrow: Story = {
    parameters: {
        testOptions: { viewport: { width: 520, height: 900 }, waitForLoadersToDisappear: false },
    },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}

// A phone: the Review button and the menu wrap under each row's text, and nothing scrolls sideways.
export const Phone: Story = {
    parameters: {
        testOptions: { viewport: { width: 390, height: 900 }, waitForLoadersToDisappear: false },
    },
    decorators: [mswDecorator({ get: { [SUGGESTIONS_URL]: () => [200, mockScoutSuggestionSet()] } })],
}
