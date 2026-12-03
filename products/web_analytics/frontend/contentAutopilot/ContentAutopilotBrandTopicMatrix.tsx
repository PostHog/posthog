import { useState } from 'react'

import { ToggleGroup, ToggleGroupItem, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import type { LemonTableColumn, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import type { Sorting } from 'lib/lemon-ui/LemonTable/sorting'
import { pluralize } from 'lib/utils/strings'

import { AiVisibilityCard } from './AiVisibilityCard'
import { topicLabel } from './aiVisibilityFilters'
import { AiVisibilityHeatCell } from './AiVisibilityHeatCell'
import { AiVisibilityTable } from './AiVisibilityTable'
import {
    type BrandTopicCell,
    type BrandTopicMatrix,
    type BrandTopicMetric,
    type BrandTopicRow,
    brandTopicCellView,
    sortBrandTopicRows,
} from './brandTopicMatrix'
import { ContentAutopilotSiteLabel } from './ContentAutopilotSiteLabel'

const METRICS: { value: BrandTopicMetric; label: string; tooltip: string }[] = [
    { value: 'visibility', label: 'Visibility', tooltip: 'Share of the answers that name the brand or cite its site' },
    {
        value: 'position',
        label: 'First mention',
        tooltip: 'Average place among these brands in the answer text, by first mention. Lower is better.',
    },
]

/** Each brand's visibility or first mention per topic, your brand first. A cell opens that topic's prompts for the brand. */
export const ContentAutopilotBrandTopicMatrix = ({
    matrix,
    metric,
    loading,
    onMetricChange,
    onOpenCell,
}: {
    matrix: BrandTopicMatrix
    metric: BrandTopicMetric
    loading?: boolean
    onMetricChange: (metric: BrandTopicMetric) => void
    onOpenCell: (cell: BrandTopicCell) => void
}): JSX.Element => {
    const [sorting, setSorting] = useState<Sorting | null>(null)
    const columns: LemonTableColumns<BrandTopicRow> = [
        {
            title: 'Topic',
            key: 'topic',
            render: (_, row) => (
                <Tooltip>
                    <TooltipTrigger
                        render={
                            <span
                                className={`block max-w-60 truncate font-semibold ${row.topic ? '' : 'text-muted-foreground'}`}
                            />
                        }
                    >
                        {topicLabel(row.topic)}
                    </TooltipTrigger>
                    <TooltipContent>{pluralize(row.answers, 'answer')}</TooltipContent>
                </Tooltip>
            ),
        },
        ...matrix.brands.map(
            (brand, index): LemonTableColumn<BrandTopicRow, keyof BrandTopicRow | undefined> => ({
                title: (
                    <ContentAutopilotSiteLabel domain={brand.domain} isTarget={brand.isTarget}>
                        {brand.label}
                    </ContentAutopilotSiteLabel>
                ),
                key: brand.domain,
                align: 'center',
                sorter: true,
                defaultSortOrder: -1,
                render: (_, row) => {
                    const cell = row.cells[index]
                    const view = brandTopicCellView(cell, metric)
                    return (
                        <AiVisibilityHeatCell
                            heat={view.heat}
                            tooltip={view.tooltip}
                            onClick={cell.answers > 0 ? () => onOpenCell(cell) : undefined}
                            aria-label={`${brand.label} in ${topicLabel(row.topic)}: ${view.label}`}
                            data-attr="content-autopilot-rankings-topic-matrix-cell"
                        >
                            <span className="font-semibold">{view.label}</span>
                        </AiVisibilityHeatCell>
                    )
                },
            })
        ),
    ]
    const sortedIndex = matrix.brands.findIndex((brand) => brand.domain === sorting?.columnKey)
    const sortedRows =
        sorting && sortedIndex !== -1
            ? sortBrandTopicRows(matrix.rows, sortedIndex, metric, sorting.order)
            : matrix.rows
    return (
        <AiVisibilityCard
            title="Brands by topic"
            actions={
                <ToggleGroup
                    variant="outline"
                    size="sm"
                    aria-label="Matrix metric"
                    value={[metric]}
                    onValueChange={(next: string[]) => {
                        // Clicking the chosen metric again empties the group, which keeps the current metric.
                        if (next[0]) {
                            onMetricChange(next[0] as BrandTopicMetric)
                        }
                    }}
                    data-attr="content-autopilot-rankings-topic-matrix-metric"
                >
                    {METRICS.map(({ value, label, tooltip }) => (
                        <Tooltip key={value}>
                            <TooltipTrigger render={<ToggleGroupItem value={value} />}>{label}</TooltipTrigger>
                            <TooltipContent>{tooltip}</TooltipContent>
                        </Tooltip>
                    ))}
                </ToggleGroup>
            }
        >
            <div className="overflow-x-auto" data-attr="content-autopilot-rankings-topic-matrix">
                <AiVisibilityTable
                    size="small"
                    embedded
                    loading={loading}
                    dataSource={sortedRows}
                    sorting={sorting}
                    onSort={setSorting}
                    rowKey="topic"
                    columns={columns}
                    emptyState="No topics in these answers."
                />
            </div>
        </AiVisibilityCard>
    )
}
