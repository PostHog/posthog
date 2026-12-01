import { LemonTable } from '@posthog/lemon-ui'

import { Link } from 'lib/lemon-ui/Link'

import { ServerIcon } from 'products/mcp_store/frontend/scene/icons'
import type { MemberOffboardingResourceApi } from 'products/platform_features/frontend/generated/api.schemas'

export function MemberOffboardingMcpSection({ resources }: { resources: MemberOffboardingResourceApi[] }): JSX.Element {
    return (
        <section className="space-y-3">
            <h3>MCP connections</h3>
            <p className="text-warning">
                Removing this member disconnects these for the project. Reconnect them first if your team needs them.
            </p>
            <LemonTable
                dataSource={resources}
                rowKey="id"
                pagination={resources.length > 5 ? { pageSize: 5 } : undefined}
                columns={[
                    {
                        title: 'Name',
                        key: 'name',
                        render: (_, resource) => (
                            <div className="flex items-center gap-2 min-w-0">
                                <ServerIcon
                                    iconDomain={resource.icon_domain}
                                    serverUrl={resource.server_url}
                                    size={20}
                                    className="shrink-0"
                                />
                                <Link
                                    to={resource.url ?? undefined}
                                    target="_blank"
                                    targetBlankIcon={false}
                                    className="break-words min-w-0"
                                    data-attr="offboarding-mcp-connection-link"
                                >
                                    {resource.name}
                                </Link>
                            </div>
                        ),
                    },
                    {
                        title: 'Project',
                        dataIndex: 'project_name',
                        key: 'project',
                        width: 124,
                        render: (name) => <span className="break-words">{name}</span>,
                    },
                    {
                        title: 'Used by',
                        key: 'used_by',
                        width: 160,
                        render: (_, resource) => resource.agent_name ?? 'Everyone (shared)',
                    },
                ]}
            />
        </section>
    )
}
