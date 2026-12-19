import type { Meta, StoryObj } from '@storybook/react'

import type { SessionPreviewApi } from '../../../generated/api.schemas'
import { makeSessionListItem, makeSessionPreview } from '../../sessions/testFixtures'
import type { CellLoads } from '../../shared/cellLoads'
import { ready } from '../../traces/testFixtures'
import { RecentSessionsList } from './RecentSessionsList'

const SESSIONS = [
    makeSessionListItem({ id: 'session-1', lastSeen: '2026-11-24T16:42:00Z' }),
    makeSessionListItem({ id: 'session-2', turnCount: 1, lastSeen: '2026-11-22T11:05:00Z' }),
]
const TITLES: CellLoads<SessionPreviewApi> = new Map([
    ['session-1', ready(makeSessionPreview('session-1'))],
    ['session-2', { status: 'error' }],
])

const meta: Meta<typeof RecentSessionsList> = {
    title: 'Scenes-App/AI observability/People/Recent sessions list',
    component: RecentSessionsList,
    parameters: { mockDate: '2026-11-25', testOptions: { snapshotBrowsers: [] } },
    args: {
        sessions: ready(SESSIONS),
        titles: TITLES,
        sessionHref: (session) => `#${session.id}`,
        onRetry: () => {},
        'data-attr': 'ai-observability-person-drawer',
    },
    decorators: [
        (StoryComponent) => (
            <div className="w-80">
                <StoryComponent />
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof RecentSessionsList>

export const Sessions: Story = {}

export const Loading: Story = { args: { sessions: { status: 'loading' } } }

export const Failed: Story = { args: { sessions: { status: 'error' } } }
