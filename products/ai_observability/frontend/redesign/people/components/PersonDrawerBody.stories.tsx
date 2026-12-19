import type { Meta, StoryObj } from '@storybook/react'
import { createRef } from 'react'

import type { SessionPreviewApi, TracePreviewApi } from '../../../generated/api.schemas'
import { makeSessionListItem, makeSessionPreview } from '../../sessions/testFixtures'
import type { CellLoads, TraceCellLoad } from '../../shared/cellLoads'
import { makeTraceListItem, makeTracePreview, ready } from '../../traces/testFixtures'
import { makePersonListItem } from '../testFixtures'
import { PersonDrawerBody } from './PersonDrawerBody'

const PERSON = makePersonListItem({
    id: 'person-1',
    person: { distinctId: 'ana@example.com', label: 'Ana Example' },
    sessionCount: 12,
    traceCount: 48,
    cost: 1.2875,
})
const TRACES = [
    makeTraceListItem({ id: 'trace-1', name: 'answer-billing-question', createdAt: '2026-11-24T16:40:00Z' }),
    makeTraceListItem({ id: 'trace-2', name: 'summarize-invoice', createdAt: '2026-11-24T15:02:00Z' }),
    makeTraceListItem({ id: 'trace-3', name: null, createdAt: '2026-11-23T09:30:00Z' }),
]
const SESSIONS = [
    makeSessionListItem({ id: 'session-1', lastSeen: '2026-11-24T16:42:00Z' }),
    makeSessionListItem({ id: 'session-2', turnCount: 1, lastSeen: '2026-11-22T11:05:00Z' }),
]
const PREVIEWS: CellLoads<TracePreviewApi> = new Map<string, TraceCellLoad<TracePreviewApi>>([
    ['trace-1', ready(makeTracePreview('trace-1'))],
    ['trace-2', ready(makeTracePreview('trace-2', { input: 'Summarize my last invoice in two lines.' }))],
    ['trace-3', ready(makeTracePreview('trace-3', { input: null }))],
])
const SESSION_TITLES: CellLoads<SessionPreviewApi> = new Map<string, TraceCellLoad<SessionPreviewApi>>([
    ['session-1', ready(makeSessionPreview('session-1'))],
    ['session-2', ready(makeSessionPreview('session-2', { input: 'Can I change my billing email?' }))],
])

// Kept out of args: the snapshot runner serializes args, and an attached ref pulls in the whole React fiber tree
const CONTAINER_REF = createRef<HTMLElement>()

const meta: Meta<typeof PersonDrawerBody> = {
    title: 'Scenes-App/AI observability/People/Person drawer body',
    component: PersonDrawerBody,
    parameters: { mockDate: '2026-11-25T09:00:00Z', testOptions: { snapshotBrowsers: [] } },
    render: (args) => <PersonDrawerBody {...args} containerRef={CONTAINER_REF} />,
    args: {
        rect: { top: 0, right: 360, height: 900, width: 360 },
        width: 360,
        resizer: null,
        onClose: () => {},
        person: PERSON,
        personLoad: ready(PERSON),
        isNew: true,
        firstSeen: ready({ firstSeen: '2026-11-20T09:15:00Z', checkedFrom: '2026-10-18', isNew: true }),
        recentTraces: ready(TRACES),
        previews: PREVIEWS,
        recentSessions: ready(SESSIONS),
        sessionTitles: SESSION_TITLES,
        sessionHref: (session) => `#${session.id}`,
        timezone: 'UTC',
        viewAllHref: '#traces',
        personHref: '#person',
        onRetry: () => {},
        onOpenTrace: () => {},
    },
}
export default meta

type Story = StoryObj<typeof PersonDrawerBody>

export const Loaded: Story = {}

export const Loading: Story = {
    args: {
        person: null,
        personLoad: { status: 'loading' },
        isNew: false,
        firstSeen: undefined,
        recentTraces: { status: 'loading' },
        recentSessions: { status: 'loading' },
    },
}

export const NoSessionsAndFailedTraces: Story = {
    args: { recentSessions: ready([]), recentTraces: { status: 'error' } },
}

export const NotFound: Story = {
    args: { person: null, personLoad: { status: 'not_found' }, isNew: false, personHref: null },
}

export const Failed: Story = {
    args: { person: null, personLoad: { status: 'error' }, isNew: false, personHref: null },
}
