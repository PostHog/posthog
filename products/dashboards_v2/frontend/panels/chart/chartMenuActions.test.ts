import type { MenuAction } from '../../menu/menuAction'
import { type ContentPanel } from '../core/panelSchema'
import { chartMenuActions } from './chartMenuActions'
import type { ChartConfig } from './chartSpec'
import { barSpec } from './viz/bar/barSpec'
import { lineSpec } from './viz/line/lineSpec'
import { metricSpec } from './viz/metric/metricSpec'

const query = { language: 'hogql', query: 'select 1' } as const

function select(panel: ContentPanel<ChartConfig>, path: string[]): ChartConfig | undefined {
    let saved: ChartConfig | undefined
    let entries: MenuAction[] = chartMenuActions([metricSpec, lineSpec, barSpec], {
        panel,
        setConfig: (config) => (saved = config),
        disabledReason: null,
    })
    for (const key of path) {
        const entry = entries.find((candidate) => candidate.key === key)!
        if (entry.submenu) {
            entries = entry.submenu
        } else {
            entry.onSelect?.()
        }
    }
    return saved
}

describe('chartMenuActions', () => {
    test.each<{ name: string; viz: ChartConfig['viz']; path: string[]; expected: ChartConfig['viz'] }>([
        {
            name: 'switches the kind of chart and drops options the new kind does not have',
            viz: { type: 'bar', options: { stack: true } },
            path: ['chart-type', 'line'],
            expected: { type: 'line' },
        },
        {
            name: 'turns on a boolean option',
            viz: { type: 'bar' },
            path: ['chart-options', 'stack'],
            expected: { type: 'bar', options: { stack: true } },
        },
        {
            name: 'switches the kind of chart and keeps the options the new kind also has',
            viz: { type: 'bar', options: { stack: true, legend: { position: 'right' } } },
            path: ['chart-type', 'line'],
            expected: { type: 'line', options: { legend: { position: 'right' } } },
        },
        {
            name: 'turns on an option and keeps the others',
            viz: { type: 'bar', options: { stack: true } },
            path: ['chart-options', 'valueLabels'],
            expected: { type: 'bar', options: { stack: true, valueLabels: true } },
        },
        {
            name: 'picks a value for an enum option',
            viz: { type: 'metric' },
            path: ['chart-options', 'format', 'currency'],
            expected: { type: 'metric', options: { format: 'currency' } },
        },
    ])('$name', ({ viz, path, expected }) => {
        expect(select({ type: 'chart', config: { query, viz } }, path)).toEqual({ query, viz: expected })
    })

    test('lists the main options, then a submenu per group, leaving out what a horizontal bar chart does not draw with', () => {
        const chartOptions = (options?: object): MenuAction[] | undefined =>
            chartMenuActions([barSpec], {
                panel: { type: 'chart', config: { query, viz: { type: 'bar', options } } },
                setConfig: () => {},
                disabledReason: null,
            }).find((entry) => entry.key === 'chart-options')?.submenu
        const keys = (entries?: MenuAction[]): string[] | undefined => entries?.map((entry) => entry.key)
        expect(keys(chartOptions())).toEqual([
            'stack',
            'orientation',
            'valueLabels',
            'group-Legend',
            'group-Axes',
            'group-Bars',
            'group-Hover',
        ])
        expect(keys(chartOptions()?.find((entry) => entry.key === 'group-Legend')?.submenu)).toEqual([
            'legend.show',
            'legend.position-bottom',
            'legend.position-top',
            'legend.position-left',
            'legend.position-right',
        ])
        const horizontal = keys(chartOptions({ orientation: 'horizontal' }))
        expect(horizontal?.filter((key) => !key.startsWith('group-'))).toEqual(['orientation'])
    })

    test('keeps the options when the kind of chart already shown is picked again', () => {
        const viz = { type: 'bar', options: { stack: true } }
        expect(select({ type: 'chart', config: { query, viz } }, ['chart-type', 'bar'])).toBeUndefined()
    })
})
