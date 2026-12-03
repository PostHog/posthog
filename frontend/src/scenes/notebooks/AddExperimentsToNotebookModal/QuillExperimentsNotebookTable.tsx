import type { ColumnDef, SortingState } from '@tanstack/react-table'
import { useActions, useValues } from 'kea'

import { IconFlask, IconPlus } from '@posthog/icons'
import { Badge, Card, DataTable, Text, cn } from '@posthog/quill'

import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'
import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { TZLabel } from 'lib/components/TZLabel'
import { LemonTagType } from 'lib/lemon-ui/LemonTag'
import { AnalyticsOwner } from 'scenes/analytics/AnalyticsOwner'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'

import { Experiment } from '~/types'

import { getExperimentStatus } from 'products/experiments/frontend/experimentStatus'
import {
    getExperimentStatusColor,
    getExperimentStatusLabel,
} from 'products/experiments/frontend/scenes/experimentsLogic'

import { addExperimentsToNotebookModalLogic } from './addExperimentsToNotebookModalLogic'

const STATUS_BADGE_VARIANTS: Partial<
    Record<LemonTagType, 'default' | 'info' | 'success' | 'warning' | 'completed' | 'destructive'>
> = {
    success: 'success',
    warning: 'warning',
    highlight: 'info',
    completion: 'completed',
}

const COLUMNS: ColumnDef<Experiment>[] = [
    {
        id: 'icon',
        header: '',
        enableSorting: false,
        cell: () => <IconFlask className="size-4 text-muted-foreground" />,
    },
    {
        id: 'name',
        header: 'Name',
        enableSorting: false,
        meta: { expand: true },
        cell: ({ row }) => {
            const experiment = row.original
            return (
                <div className="flex w-64 min-w-full flex-col gap-0.5">
                    <div className="flex min-w-0 items-center gap-1">
                        <Text size="xs" className="truncate font-medium" title={experiment.name}>
                            {experiment.name}
                        </Text>
                        {experiment.is_legacy && <Badge variant="warning">Legacy</Badge>}
                    </div>
                    {experiment.description && (
                        <Text size="xs" variant="muted" className="line-clamp-2" title={experiment.description}>
                            {experiment.description}
                        </Text>
                    )}
                </div>
            )
        },
    },
    {
        id: 'status',
        header: 'Status',
        enableSorting: false,
        cell: ({ row }) => {
            const status = getExperimentStatus(row.original)
            return (
                <Badge variant={STATUS_BADGE_VARIANTS[getExperimentStatusColor(status)] ?? 'default'}>
                    {getExperimentStatusLabel(status)}
                </Badge>
            )
        },
    },
    {
        id: 'created_by',
        header: 'Created by',
        enableSorting: false,
        cell: ({ row }) => <AnalyticsOwner owner={row.original.created_by ?? null} className="max-w-40" />,
    },
    {
        id: 'created_at',
        header: 'Created',
        sortDescFirst: true,
        cell: ({ row }) =>
            row.original.created_at ? (
                <Text size="xs" variant="muted" className="whitespace-nowrap" render={<span />}>
                    <TZLabel time={row.original.created_at} />
                </Text>
            ) : null,
    },
    {
        id: 'action',
        header: '',
        enableSorting: false,
        meta: { align: 'right' },
        cell: () => <IconPlus aria-hidden className="size-4 text-muted-foreground" />,
    },
]

export function QuillExperimentsNotebookTable({ onSelect }: { onSelect: (experimentId: number) => void }): JSX.Element {
    const { experiments, experimentsLoading, filters, sorting, experimentsPerPage, count, modalPage } = useValues(
        addExperimentsToNotebookModalLogic
    )
    const { setModalPage, setModalFilters } = useActions(addExperimentsToNotebookModalLogic)

    const tableSorting = sorting ? [{ id: sorting.columnKey, desc: sorting.order === -1 }] : []
    const onSortingChange = ([sort]: SortingState): void =>
        setModalFilters({ order: sort ? `${sort.desc ? '-' : ''}${sort.id}` : undefined })

    const renderBody = (): JSX.Element => {
        if (experimentsLoading && experiments.results.length === 0) {
            return <QuillTableSkeleton label="Loading experiments" />
        }
        return (
            <Card size="sm" flush className="pt-0">
                <div
                    className={cn('transition-opacity', experimentsLoading && 'opacity-60')}
                    aria-busy={experimentsLoading}
                >
                    <DataTable
                        columns={COLUMNS}
                        data={experiments.results}
                        fullWidth
                        size="sm"
                        getRowId={(experiment) => String(experiment.id)}
                        onRowClick={(experiment) => onSelect(experiment.id as number)}
                        sorting={tableSorting}
                        onSortingChange={onSortingChange}
                        empty={
                            <Text size="xs" variant="muted">
                                No experiments found
                            </Text>
                        }
                    />
                </div>
                {count > experimentsPerPage && (
                    <QuillTablePagination
                        currentPage={modalPage}
                        pageCount={Math.ceil(count / experimentsPerPage)}
                        pageSize={experimentsPerPage}
                        total={count}
                        onPageChange={setModalPage}
                    />
                )}
            </Card>
        )
    }

    return (
        <div data-quill className="experiments-notebook-table flex flex-col gap-2">
            <AnalyticsSearchInput
                value={filters.search || ''}
                onChange={(search) => setModalFilters({ search, page: 1 })}
                label="Search experiments"
                placeholder="Search experiments"
                dataAttr="experiments-notebook-search"
                className="w-72 max-w-full"
                autoFocus
            />
            {renderBody()}
        </div>
    )
}
