import { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import { useValues } from 'kea'

import { execHog } from 'lib/hog'

import { themeLogic } from '~/layout/navigation-3000/themeLogic'
import { conditionalFormattingColor } from '~/queries/nodes/DataVisualization/conditionalFormatting'
import { BIConfig, BIField } from '~/queries/schema/schema-business-intelligence'
import { ChartDisplayType } from '~/types'

import { expect } from 'storybook/test'

import { DEFAULT_BI_CONFIG } from './biEditorTypes'
import { BIPivotTable } from './BIPivotTable'

const field = (name: string): BIField => ({
    id: name,
    name,
    expression: name,
    type: 'string',
    source: { table: 'events' },
})
const config: BIConfig = {
    ...DEFAULT_BI_CONFIG,
    source: { table: 'events' },
    chartType: ChartDisplayType.TwoDimensionalHeatmap,
    rows: [field('Region'), field('City')],
    columns: [field('Year'), field('Quarter')],
    values: [
        {
            field: field('revenue'),
            aggregation: 'sum',
            formatting: { style: 'number', prefix: '€', decimalPlaces: 0 },
            display: { label: 'Revenue' },
        },
        {
            field: field('user'),
            aggregation: 'count_distinct',
            display: { label: 'Customers' },
            formatting: { style: 'number', decimalPlaces: 0 },
        },
    ],
    totals: { rows: true, columns: true, subtotals: true },
}
const detail: [string, string, string, number, number][] = [
    ['Europe', 'Paris', 'Q1', 1200, 18],
    ['Europe', 'Paris', 'Q2', 1500, 23],
    ['Europe', 'Rome', 'Q1', 800, 12],
    ['Europe', 'Rome', 'Q2', 950, 14],
    ['Americas', 'Boston', 'Q1', 2100, 31],
    ['Americas', 'Boston', 'Q2', 2400, 34],
]
const results = [
    ['Europe', 'Paris'],
    ['Europe', 'Rome'],
    ['Europe', 'Total'],
    ['Americas', 'Boston'],
    ['Americas', 'Total'],
    ['Total', 'Total'],
].flatMap((row) =>
    [
        ['2026', 'Q1'],
        ['2026', 'Q2'],
        ['2026', 'Total'],
        ['Total', 'Total'],
    ].map((column) => {
        const matching = detail.filter(
            ([region, city, quarter]) =>
                (row[0] === 'Total' || region === row[0]) &&
                (row[1] === 'Total' || city === row[1]) &&
                (column[1] === 'Total' || quarter === column[1])
        )
        return [
            JSON.stringify(row),
            JSON.stringify(column),
            matching.reduce((sum, item) => sum + item[3], 0),
            matching.reduce((sum, item) => sum + item[4], 0),
        ]
    })
)

const meta: Meta<typeof BIPivotTable> = {
    title: 'Products/Business intelligence/Pivot table',
    component: BIPivotTable,
    parameters: { layout: 'fullscreen' },
    args: { config, columns: ['bi_rows', 'bi_columns', 'sum_revenue', 'count_distinct_user_2'], results },
    decorators: [
        (Story) => (
            <div className="w-full max-w-5xl">
                <Story />
            </div>
        ),
    ],
}
export default meta
export const MultipleMeasuresAndHierarchies: StoryObj<typeof BIPivotTable> = {}

export const Scrolling: StoryObj<typeof BIPivotTable> = {
    args: {
        embedded: true,
        config: {
            ...config,
            columns: [],
            values: Array.from({ length: 8 }, (_, index) => ({
                field: field(`value_${index}`),
                aggregation: 'sum',
                shelf: 'columns',
                display: { label: `Measure ${index + 1}` },
            })),
        },
        columns: [
            'bi_rows',
            ...Array.from({ length: 8 }, (_, index) => `sum_value_${index}${index ? `_${index + 1}` : ''}`),
        ],
        results: Array.from({ length: 120 }, (_, index) => [
            JSON.stringify([
                index < 60 ? 'A group with a long label' : 'B',
                index < 60 ? `A longer detail label ${index}` : `B${index}`,
            ]),
            ...Array.from({ length: 8 }, (_, measure) => index * (measure + 1)),
        ]),
    },
    decorators: [
        (Story) => (
            <div className="h-80 w-full max-w-3xl">
                <Story />
            </div>
        ),
    ],
    play: async ({ canvasElement }) => {
        const table = canvasElement.querySelector('[data-attr="bi-pivot-table"] table')!
        const scroll = canvasElement.querySelector('.ScrollableShadows__inner')!
        const widths = (): number[] =>
            Array.from(table.querySelectorAll('col')).map((col) => col.getBoundingClientRect().width)
        await waitFor(() => expect(table.textContent).toContain('A longer detail label 0'))
        const initialWidths = widths()
        const headerTop = table.querySelector('thead')!.getBoundingClientRect().top
        scroll.scrollTop = scroll.scrollHeight
        await waitFor(() => expect(table.textContent).toContain('B119'))
        expect(widths()).toEqual(initialWidths)
        expect(table.querySelector('thead')!.getBoundingClientRect().top).toBe(headerTop)
        scroll.scrollTop = 0
        await waitFor(() => expect(table.textContent).toContain('A longer detail label 0'))
    },
}

export const ScrollingMeasuresOnRows: StoryObj<typeof BIPivotTable> = {
    ...Scrolling,
    args: {
        ...Scrolling.args,
        config: {
            ...Scrolling.args!.config!,
            values: Scrolling.args!.config!.values.map((measure) => ({ ...measure, shelf: 'rows' })),
        },
    },
    parameters: { testOptions: { snapshotBrowsers: [] } },
}

export const ConditionalFormatting: StoryObj<typeof BIPivotTable> = {
    render: function Render(args) {
        const { isDarkModeOn } = useValues(themeLogic)
        return (
            <BIPivotTable
                {...args}
                onInspect={() => {}}
                cellBackground={(record, column) =>
                    conditionalFormattingColor(
                        [
                            {
                                id: 'revenue',
                                templateId: 'greater_than',
                                columnName: 'sum_revenue',
                                input: '1500',
                                color: '#CAFFBF',
                                colorMode: 'light',
                                bytecode: ['_H', 1, 32, 'input', 1, 1, 32, 'value', 1, 1, 13, 38],
                            },
                        ],
                        execHog,
                        column,
                        'INTEGER',
                        record[column],
                        isDarkModeOn
                    )
                }
            />
        )
    },
}
