import { LemonTable, LemonTableColumns, Tooltip } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { Link } from 'lib/lemon-ui/Link'

import { AgentNotFoundPath, notFoundPathUrl } from './pageAudienceCompare'

export interface AgentNotFoundPathsTableProps {
    rows: AgentNotFoundPath[] | null
    loading: boolean
    host: string | null
    onPathClick: (path: string) => void
}

export function AgentNotFoundPathsTable({
    rows,
    loading,
    host,
    onPathClick,
}: AgentNotFoundPathsTableProps): JSX.Element {
    const columns: LemonTableColumns<AgentNotFoundPath> = [
        {
            title: 'Path',
            key: 'path',
            render: (_, row) => {
                const url = notFoundPathUrl(host, row.path)
                return (
                    <span className="font-mono text-xs block min-w-48 max-w-120 truncate" title={row.path}>
                        {url ? (
                            <Link
                                to={url}
                                target="_blank"
                                onClick={() => onPathClick(row.path)}
                                data-attr="page-audience-compare-not-found-path"
                            >
                                {row.path}
                            </Link>
                        ) : (
                            row.path
                        )}
                    </span>
                )
            },
        },
        {
            title: 'Agent requests',
            key: 'agentRequests',
            align: 'right',
            render: (_, row) => <span className="tabular-nums">{row.agentRequests.toLocaleString()}</span>,
        },
        {
            title: 'Agents',
            key: 'agentFamilies',
            align: 'right',
            render: (_, row) => (
                <Tooltip title={row.agentNames.join(', ') || undefined}>
                    <span className="tabular-nums">{row.agentFamilies.toLocaleString()}</span>
                </Tooltip>
            ),
        },
        {
            title: 'Human requests',
            key: 'humanRequests',
            align: 'right',
            tooltip: 'Requests from people for the same path that also returned 404',
            render: (_, row) => <span className="tabular-nums">{row.humanRequests.toLocaleString()}</span>,
        },
        {
            title: 'Last seen',
            key: 'lastSeen',
            render: (_, row) =>
                row.lastSeen ? <TZLabel time={row.lastSeen} /> : <span className="text-secondary">-</span>,
        },
    ]

    return (
        <LemonTable
            columns={columns}
            dataSource={rows ?? []}
            loading={loading}
            rowKey="path"
            embedded
            size="small"
            emptyState="No agent requests for this page or the pages under it returned 404 in this period."
            data-attr="page-audience-compare-not-found-table"
        />
    )
}
