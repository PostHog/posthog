import { Meta, StoryObj } from '@storybook/react'
import { useActions, useMountedLogic } from 'kea'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { useStorybookMocks } from '~/mocks/browser'
import { EMPTY_PAGINATED_RESPONSE, toPaginatedResponse } from '~/mocks/handlers'

import { CommandKSearch } from './CommandKSearch'
import { commandKSearchLogic } from './commandKSearchLogic'
import type { CommandKTab } from './commandKTabs'

const minutesAgo = (minutes: number): string => new Date(Date.now() - 1000 * 60 * minutes).toISOString()

const MOCK_ENTRIES = [
    { id: '1', path: 'Key metrics', type: 'dashboard', ref: '1', href: '/dashboard/1', last_viewed_at: minutesAgo(5) },
    { id: '2', path: 'Signup funnel', type: 'insight', ref: '2', href: '/insights/2', last_viewed_at: minutesAgo(30) },
    {
        id: '3',
        path: 'new-onboarding',
        type: 'feature_flag',
        ref: '3',
        href: '/feature_flags/3',
        last_viewed_at: minutesAgo(120),
    },
]

const fileSystemMock = (): [number, unknown] => [200, toPaginatedResponse(MOCK_ENTRIES)]

const STARRED_NAMES = [
    'Revenue',
    'Activation',
    'Weekly signups',
    'Checkout funnel',
    'Churn',
    'Retention',
    'Pricing page',
]
const MOCK_STARRED = STARRED_NAMES.map((name, index) => ({
    id: `star-${index}`,
    path: name,
    type: index % 2 ? 'insight' : 'dashboard',
    ref: `${index}`,
    href: index % 2 ? `/insights/${index}` : `/dashboard/${index}`,
}))
const shortcutsMock = (): [number, unknown] => [200, toPaginatedResponse(MOCK_STARRED)]

const MOCKS = {
    '/api/projects/:team_id/file_system/': fileSystemMock,
    '/api/environments/:team_id/file_system/': fileSystemMock,
    '/api/environments/:team_id/file_system/log_view/': () => [200, []],
    '/api/environments/:team_id/persons/': () => [200, EMPTY_PAGINATED_RESPONSE],
    '/api/environments/:team_id/groups/': () => [200, EMPTY_PAGINATED_RESPONSE],
    '/api/projects/:team_id/file_system_shortcut/': shortcutsMock,
    '/api/environments/:team_id/file_system_shortcut/': shortcutsMock,
}

const meta: Meta = {
    title: 'Components/Command K search',
    parameters: {
        layout: 'centered',
        testOptions: { snapshotBrowsers: ['chromium'] },
    },
}
export default meta

type Story = StoryObj<{}>

function Frame({ text, tab }: { text?: string; tab?: CommandKTab }): JSX.Element {
    useStorybookMocks({ get: MOCKS })
    useMountedLogic(commandKSearchLogic)
    const { inputChanged, setActiveTab } = useActions(commandKSearchLogic)
    useEffect(() => {
        if (text) {
            inputChanged(text, text.length, true)
        }
        if (tab) {
            setActiveTab(tab, 'click')
        }
    }, [text, tab, inputChanged, setActiveTab])
    return (
        <div className="flex h-[480px] w-[640px] flex-col overflow-hidden rounded-lg border border-border bg-background">
            <CommandKSearch />
        </div>
    )
}

export const Empty: Story = {
    render: () => <Frame />,
}

export const ChipAndValueSuggestions: Story = {
    render: () => <Frame text="is:dashboard is:" />,
}

export const RailTabs: Story = {
    render: () => <Frame />,
    parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}

export const RailTabsSearch: Story = {
    render: () => <Frame text="key" />,
    parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}

export const RailTabAnalytics: Story = {
    render: () => <Frame tab="analytics" />,
    parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}
