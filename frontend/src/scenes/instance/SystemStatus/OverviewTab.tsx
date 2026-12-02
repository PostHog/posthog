import { useValues } from 'kea'

import { LemonTable } from '@posthog/lemon-ui'

import { SystemStatusSubrows } from '~/types'

import { RenderMetricValue } from './RenderMetricValue'
import { systemStatusLogic } from './systemStatusLogic'

export function OverviewTab(): JSX.Element {
    const { overview, systemStatusLoading } = useValues(systemStatusLogic)

    return (
        <LemonTable
            className="system-status-table"
            rowKey="metric"
            dataSource={overview}
            columns={[
                {
                    title: 'Metric',
                    className: 'metric-column',
                    dataIndex: 'metric',
                },
                {
                    title: 'Value',
                    render: RenderMetricValue,
                },
            ]}
            loading={systemStatusLoading}
            expandable={{
                expandedRowRender: function renderExpand(row) {
                    return row.subrows?.rows.length ? <Subrows {...row.subrows} /> : null
                },
                rowExpandable: (row) => !!row.subrows?.rows.length,
            }}
        />
    )
}

function Subrows(props: SystemStatusSubrows): JSX.Element {
    return (
        <LemonTable
            dataSource={props.rows}
            columns={props.columns.map((title, dataIndex) => ({ title, dataIndex }))}
            embedded
        />
    )
}
