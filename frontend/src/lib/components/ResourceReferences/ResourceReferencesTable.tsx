import posthog from 'posthog-js'

import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { LemonTable, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { createdAtColumn, createdByColumn } from 'lib/lemon-ui/LemonTable/columnUtils'
import { LemonTableLink } from 'lib/lemon-ui/LemonTable/LemonTableLink'

import type { ResourceReferenceApi } from 'products/event_definitions/frontend/generated/api.schemas'

import { RESOURCE_REFERENCE_CAP, RESOURCE_REFERENCE_TYPE_LABELS } from './resourceReferenceRows'

export interface ResourceReferencesTableProps {
    /** The rows to list, already filtered by `resourceReferenceRows`. */
    references: ResourceReferenceApi[]
    /** Whether the endpoint returned its full cap, so the table may be missing matches. */
    capped: boolean
    loading: boolean
    search: string
    onSearchChange: (search: string) => void
    /** The page the table is on, sent with the analytics event when a row is opened. */
    source: 'action' | 'event_definition'
    emptyState: string
}

export function ResourceReferencesTable({
    references,
    capped,
    loading,
    search,
    onSearchChange,
    source,
    emptyState,
}: ResourceReferencesTableProps): JSX.Element {
    const columns: LemonTableColumns<ResourceReferenceApi> = [
        {
            title: 'Name',
            dataIndex: 'name',
            render: function RenderName(_, ref) {
                return (
                    <LemonTableLink
                        title={ref.name}
                        to={ref.url}
                        onClick={() =>
                            // pinned: analytics event name, renaming it breaks dashboards built on it
                            posthog.capture('resource reference opened', { source, reference_type: ref.type })
                        }
                    />
                )
            },
        },
        {
            title: 'Type',
            dataIndex: 'type',
            render: function RenderType(_, ref) {
                return RESOURCE_REFERENCE_TYPE_LABELS[ref.type]
            },
        },
        createdByColumn() as LemonTableColumns<ResourceReferenceApi>[number],
        createdAtColumn() as LemonTableColumns<ResourceReferenceApi>[number],
    ]

    return (
        <div className="flex flex-col gap-4">
            <LemonInput type="search" placeholder="Search by name or type" value={search} onChange={onSearchChange} />
            <LemonTable
                dataSource={references}
                columns={columns}
                pagination={{ pageSize: 10 }}
                loading={loading}
                emptyState={search ? 'Nothing matches this search.' : emptyState}
                footer={
                    capped ? (
                        <span className="text-secondary">
                            {`Only the first ${RESOURCE_REFERENCE_CAP} are listed, so search covers only these.`}
                        </span>
                    ) : undefined
                }
                data-attr="resource-references-table"
            />
        </div>
    )
}
