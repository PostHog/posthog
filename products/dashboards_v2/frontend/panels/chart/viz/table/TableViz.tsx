import './TableViz.css'

import { useMemo } from 'react'

import { DataTable, type DataTableProps } from '@posthog/quill-components'

import type { DataFrame } from '../../../../query/queryTypes'
import { categoriesFromFrames, largestFirst } from '../../data/frameShapes'
import type { NoOptions } from '../../vizTypes'

type Row = Record<string, unknown>
type ColumnDef<T> = DataTableProps<T, unknown>['columns'][number]

const PAGE_SIZE = 50

const NUMBER = new Intl.NumberFormat()
const PERCENT = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })

function numberColumn(key: string, header: string, format: Intl.NumberFormat): ColumnDef<Row> {
    return {
        accessorKey: key,
        header,
        cell: ({ getValue }: { getValue: () => unknown }) => {
            const value = getValue()
            return typeof value === 'number' ? format.format(value) : String(value ?? '')
        },
    }
}

export function tableFromFrames(frames: DataFrame[]): { columns: ColumnDef<Row>[]; rows: Row[] } {
    const first = frames[0]
    const hasField = (type: string): boolean => !!first?.fields.some((field) => field.type === type)
    // A series has a name or labels. A SQL result is one unnamed frame, even with a time column.
    const isSeries = !!first && (frames.length > 1 || (hasField('time') && (!!first.name || !!first.labels)))
    // Series results are summed per series. A query's own table, even one of only numbers, keeps its columns.
    if (!first || (!hasField('string') && isSeries)) {
        // Every category, not only the largest a chart draws, so the shares add up to the whole.
        const categories = largestFirst(categoriesFromFrames(frames, Infinity))
        const total = categories.reduce((sum, category) => sum + category.data[0], 0)
        return {
            columns: [
                { accessorKey: 'label', header: seriesHeader(frames) },
                numberColumn('total', 'Total', NUMBER),
                numberColumn('share', '% of total', PERCENT),
            ],
            rows: categories.map((category) => ({
                label: category.label,
                total: category.data[0],
                share: total ? category.data[0] / total : 0,
            })),
        }
    }
    // A breakdown can arrive as one frame per value, so the rows of every frame with the same columns are joined.
    const names = first.fields.map((field) => field.name).join('\u0000')
    const rows = frames
        .filter((frame) => frame.fields.map((field) => field.name).join('\u0000') === names)
        .flatMap((frame) => {
            const rowCount = Math.max(0, ...frame.fields.map((field) => field.values.length))
            return Array.from({ length: rowCount }, (_, row) =>
                Object.fromEntries(frame.fields.map((field, index) => [String(index), field.values[row]]))
            )
        })
    return {
        columns: first.fields.map((field, index) =>
            field.type === 'number'
                ? numberColumn(String(index), field.name, NUMBER)
                : { accessorKey: String(index), header: field.name }
        ),
        rows,
    }
}

function seriesHeader(frames: DataFrame[]): string {
    const breakdown = frames[0]?.labels?.breakdown
    if (!breakdown || frames.some((frame) => frame.labels?.breakdown !== breakdown)) {
        return 'Series'
    }
    const words = breakdown.replace(/^\$/, '').replace(/[_-]+/g, ' ').trim()
    return words.charAt(0).toUpperCase() + words.slice(1)
}

export function TableViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { columns, rows } = useMemo(() => tableFromFrames(frames), [frames])
    return (
        <DataTable
            columns={columns}
            data={rows}
            size="sm"
            fullWidth
            stickyHeader
            pageSize={PAGE_SIZE}
            // SQL rows can be customer data, so they stay out of app replay like the v1 SQL table.
            className="TableViz ph-no-capture"
        />
    )
}
