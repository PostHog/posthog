import type { Meta, StoryObj } from '@storybook/react'
import { createRef } from 'react'

import type { TraceListItemApi } from '../../../generated/api.schemas'
import { makeTraceListItem, ready } from '../../traces/testFixtures'
import { makeToolDetail, makeToolListItem } from '../testFixtures'
import { ToolDrawerBody } from './ToolDrawerBody'

const ITEM = makeToolListItem()
const traces = (ids: string[]): TraceListItemApi[] =>
    ids.map((id, index) => makeTraceListItem({ id, createdAt: `2026-09-07T1${index}:30:00Z` }))
// Kept out of args: the snapshot runner serializes args, and an attached ref pulls in the whole React fiber tree
const CONTAINER_REF = createRef<HTMLElement>()

const meta: Meta<typeof ToolDrawerBody> = {
    title: 'Scenes-App/AI observability/Tools/Tool drawer body',
    component: ToolDrawerBody,
    parameters: { mockDate: '2026-09-08T09:00:00Z', testOptions: { snapshotBrowsers: [] } },
    render: (args) => <ToolDrawerBody {...args} containerRef={CONTAINER_REF} />,
    args: {
        rect: { top: 0, right: 360, height: 900, width: 360 },
        width: 360,
        resizer: null,
        onClose: () => {},
        name: ITEM.name,
        item: ITEM,
        detail: ready(makeToolDetail()),
        showsFailures: true,
        recentFailures: ready(traces(['failed-1'])),
        recentCalls: ready(traces(['call-1', 'call-2'])),
        previews: new Map(),
        momentOf: (section) =>
            ready(
                section === 'failures'
                    ? { at: '2026-09-07T10:05:00Z', countLabel: null }
                    : { at: '2026-09-07T10:00:00Z', countLabel: '3 calls' }
            ),
        timezone: 'UTC',
        viewAllHref: '/ai-observability/traces',
        onRetry: () => {},
        onOpenTrace: () => {},
    },
}
export default meta

type Story = StoryObj<typeof ToolDrawerBody>

export const Loaded: Story = {}

export const RangeTooLong: Story = {
    args: { item: null, detail: { status: 'range_too_long', detail: 'Pick a range of 90 days or less.' } },
}
