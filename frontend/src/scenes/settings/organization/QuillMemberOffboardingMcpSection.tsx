import type { ColumnDef } from '@tanstack/react-table'

import { Button, DataTable, Heading, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { ServerIcon } from 'products/mcp_store/frontend/scene/icons'
import type { MemberOffboardingResourceApi } from 'products/platform_features/frontend/generated/api.schemas'

const PAGE_SIZE = 5

const columns: ColumnDef<MemberOffboardingResourceApi>[] = [
    {
        id: 'name',
        header: 'Name',
        enableSorting: false,
        meta: { expand: true },
        cell: ({ row }) => (
            <div className="flex min-w-0 items-center gap-2">
                <ServerIcon
                    iconDomain={row.original.icon_domain}
                    serverUrl={row.original.server_url}
                    size={20}
                    className="shrink-0"
                />
                <Button
                    variant="link-foreground"
                    size="sm"
                    nativeButton={false}
                    className="max-w-full"
                    render={<LinkPrimitive to={row.original.url ?? undefined} target="_blank" />}
                    data-attr="offboarding-mcp-connection-link"
                >
                    <span className="truncate">{row.original.name}</span>
                </Button>
            </div>
        ),
    },
    {
        id: 'project',
        header: 'Project',
        enableSorting: false,
        cell: ({ row }) => (
            <Text size="xs" render={<span />} className="m-0 whitespace-nowrap">
                {row.original.project_name}
            </Text>
        ),
    },
    {
        id: 'used_by',
        header: 'Used by',
        enableSorting: false,
        cell: ({ row }) => (
            <Text size="xs" render={<span />} className="m-0 whitespace-nowrap">
                {row.original.agent_name ?? 'Everyone (shared)'}
            </Text>
        ),
    },
]

export function QuillMemberOffboardingMcpSection({
    resources,
}: {
    resources: MemberOffboardingResourceApi[]
}): JSX.Element {
    return (
        <section className="flex flex-col gap-2">
            <Heading size="sm" render={<h3 className="m-0" />}>
                MCP connections
            </Heading>
            <Text size="xs" render={<p className="m-0 text-warning-foreground" />}>
                Removing this member disconnects these for the project. Reconnect them first if your team needs them.
            </Text>
            <DataTable
                columns={columns}
                data={resources}
                fullWidth
                size="sm"
                getRowId={(resource) => resource.id}
                pageSize={resources.length > PAGE_SIZE ? PAGE_SIZE : undefined}
            />
        </section>
    )
}
