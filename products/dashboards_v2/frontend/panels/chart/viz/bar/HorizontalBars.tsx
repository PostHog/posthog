import { useMemo } from 'react'

import { BarChart, type Series } from '@posthog/quill-charts'

import { largestFirst } from '../../data/frameShapes'

const HORIZONTAL_CONFIG = { axisOrientation: 'horizontal', barLayout: 'stacked' } as const

// Each category is its own series with a value only in its own row, so every bar keeps its own color, as v1 draws it.
export function HorizontalBars({ categories }: { categories: Series[] }): JSX.Element {
    const { labels, series } = useMemo(() => {
        const sorted = largestFirst(categories)
        // The axis places bars by label, so a label two targets share gets a number to keep both rows.
        const seen = new Map<string, number>()
        return {
            labels: sorted.map((category) => {
                const count = (seen.get(category.label) ?? 0) + 1
                seen.set(category.label, count)
                return count > 1 ? `${category.label} (${count})` : category.label
            }),
            series: sorted.map((category, row) => ({
                ...category,
                data: sorted.map((_, index) => (index === row ? category.data[0] : 0)),
            })),
        }
    }, [categories])
    return <BarChart series={series} labels={labels} config={HORIZONTAL_CONFIG} />
}
