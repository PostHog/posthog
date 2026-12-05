import { type ReactElement, type ReactNode } from 'react'

import { DataTable, type DataTableColumn, ListDetailView, formatDate } from '@posthog/mcp-ui'
import { Badge, Button, Text } from '@posthog/quill'

import { FeatureFlagView, conditionRollout, type FeatureFlagData } from './FeatureFlagView'
import { RolloutBar } from './RolloutBar'

export interface FeatureFlagListData {
    count: number
    results: FeatureFlagData[]
    next: string | null
    previous: string | null
    _posthogUrl?: string
}

export interface FeatureFlagListViewProps {
    data: FeatureFlagListData
    onFlagClick?: (flag: FeatureFlagData) => Promise<FeatureFlagData | null>
}

function NoValue(): ReactElement {
    return (
        <Text size="sm" variant="muted" render={<span />}>
            &mdash;
        </Text>
    )
}

export function FeatureFlagListView({ data, onFlagClick }: FeatureFlagListViewProps): ReactElement {
    return (
        <ListDetailView<FeatureFlagData>
            onItemClick={onFlagClick}
            backLabel="All flags"
            getItemName={(flag) => flag.key}
            renderDetail={(flag) => <FeatureFlagView flag={flag} />}
            renderList={(handleClick) => {
                const columns: DataTableColumn<FeatureFlagData>[] = [
                    {
                        key: 'key',
                        header: 'Key',
                        sortable: true,
                        render: (row): ReactNode =>
                            onFlagClick ? (
                                <Button
                                    variant="link"
                                    size="sm"
                                    onClick={() => handleClick(row)}
                                    className="h-auto px-0 text-left"
                                >
                                    {row.key}
                                </Button>
                            ) : (
                                row.key
                            ),
                    },
                    {
                        key: 'name',
                        header: 'Name',
                        sortable: true,
                    },
                    {
                        key: 'active',
                        header: 'Status',
                        sortable: true,
                        render: (row): ReactNode => (
                            <Badge variant={row.active ? 'success' : 'default'}>
                                {row.active ? 'Active' : 'Inactive'}
                            </Badge>
                        ),
                    },
                    {
                        key: 'filters' as keyof FeatureFlagData,
                        header: 'Rollout',
                        render: (row): ReactNode => {
                            const variants = row.filters?.multivariate?.variants
                            const groups = row.filters?.groups ?? []

                            if (row.is_remote_configuration) {
                                return <Badge variant="info">Remote config</Badge>
                            }

                            if (variants && variants.length > 0) {
                                return (
                                    <div className="flex gap-1 flex-wrap">
                                        {variants.map((v) => (
                                            <Badge key={v.key} variant="info">
                                                {v.key}: {v.rollout_percentage}%
                                            </Badge>
                                        ))}
                                    </div>
                                )
                            }

                            if (groups.length > 0) {
                                return <RolloutBar percentage={conditionRollout(groups[0]!)} className="min-w-25" />
                            }

                            return <NoValue />
                        },
                    },
                    {
                        key: 'tags',
                        header: 'Tags',
                        render: (row): ReactNode =>
                            row.tags?.length ? (
                                <div className="flex gap-1 flex-wrap">
                                    {row.tags.map((tag) => (
                                        <Badge key={tag}>{tag}</Badge>
                                    ))}
                                </div>
                            ) : (
                                <NoValue />
                            ),
                    },
                    {
                        key: 'updated_at',
                        header: 'Last updated',
                        sortable: true,
                        render: (row): ReactNode =>
                            row.updated_at ? (
                                <Text size="sm" variant="muted" render={<span />}>
                                    {formatDate(row.updated_at)}
                                </Text>
                            ) : (
                                <NoValue />
                            ),
                    },
                ]

                return (
                    <div className="p-4">
                        <div className="flex flex-col gap-2">
                            <div className="flex items-center justify-between">
                                <Text size="sm" variant="muted" render={<span />}>
                                    {data.count} {data.count === 1 ? 'flag' : 'flags'}
                                </Text>
                            </div>
                            <DataTable<FeatureFlagData>
                                columns={columns}
                                data={data.results}
                                pageSize={10}
                                defaultSort={{ key: 'key', direction: 'asc' }}
                                emptyMessage="No feature flags found"
                            />
                        </div>
                    </div>
                )
            }}
        />
    )
}
