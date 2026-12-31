import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { copyToClipboard } from 'lib/utils/copyToClipboard'
import type { ResultSeries } from 'scenes/insights/utils/resultSeries'

import { EventsNode, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { HogQLMathType, PropertyMathType } from '~/types'

import { InsightLabel } from './index'

jest.mock('lib/utils/copyToClipboard', () => ({
    copyToClipboard: jest.fn().mockResolvedValue(true),
}))

const HOGQL_EXPRESSION = 'avg(properties.usd_amount)'

function hogqlSeries(overrides: Partial<EventsNode> = {}): ResultSeries {
    const node: EventsNode = {
        kind: NodeKind.EventsNode,
        event: '$pageview',
        name: '$pageview',
        math: HogQLMathType.HogQL,
        math_hogql: HOGQL_EXPRESSION,
        ...overrides,
    }
    return {
        order: 0,
        node,
        math: { math: node.math, math_property: node.math_property, math_hogql: node.math_hogql },
    }
}

describe('InsightLabel — hideHogQLTagWhenCustomName', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    function renderLabel(props: Parameters<typeof InsightLabel>[0]): void {
        render(
            <Provider>
                <InsightLabel {...props} />
            </Provider>
        )
    }

    it.each<[string, Partial<EventsNode>]>([
        ['a custom name', { custom_name: 'Revenue' }],
        ['a rename through its name', { name: 'Revenue' }],
    ])('hides the SQL expression tag when the flag is on, the series has %s, and math is hogql', (_, overrides) => {
        renderLabel({ series: hogqlSeries(overrides), hideHogQLTagWhenCustomName: true })

        expect(screen.queryByText(HOGQL_EXPRESSION)).not.toBeInTheDocument()
    })

    it('keeps the SQL expression tag by default (opt-in), even with a custom name', () => {
        renderLabel({ series: hogqlSeries({ custom_name: 'Revenue' }) })

        expect(screen.getByText(HOGQL_EXPRESSION)).toBeInTheDocument()
    })

    it('keeps the SQL expression tag when the flag is on but the series has no custom name', () => {
        renderLabel({ series: hogqlSeries(), hideHogQLTagWhenCustomName: true })

        expect(screen.getByText(HOGQL_EXPRESSION)).toBeInTheDocument()
    })

    it('does not affect non-hogql math tags — a named sum series still shows its tag', () => {
        renderLabel({
            series: hogqlSeries({ custom_name: 'Revenue', math: PropertyMathType.Sum, math_property: 'usd_amount' }),
            hideHogQLTagWhenCustomName: true,
        })

        expect(screen.getByText('Sum')).toBeInTheDocument()
    })
})

describe('InsightLabel — copyable breakdown values', () => {
    beforeEach(() => {
        initKeaTests()
        jest.clearAllMocks()
    })

    afterEach(() => {
        cleanup()
    })

    function renderLabel(props: Parameters<typeof InsightLabel>[0]): void {
        render(
            <Provider>
                <InsightLabel {...props} />
            </Provider>
        )
    }

    it('copies the full breakdown value when its pill is clicked, even when the label is truncated', () => {
        const breakdownValue = 'user-0123456789abcdef0123456789abcdef0123456789abcdef'
        renderLabel({ breakdownValue, pillMidEllipsis: true })

        expect(screen.queryByText(breakdownValue)).not.toBeInTheDocument()
        fireEvent.click(screen.getByRole('button'))

        expect(copyToClipboard).toHaveBeenCalledWith(breakdownValue, 'breakdown value')
    })

    it('copies compare values shown beside the breakdown value', () => {
        renderLabel({ breakdownValue: 'Chrome', compareValue: 'Previous period' })

        const pills = screen.getAllByRole('button')
        expect(pills).toHaveLength(2)
        fireEvent.click(pills[1])

        expect(copyToClipboard).toHaveBeenCalledWith('Previous period', 'breakdown value')
    })
})
