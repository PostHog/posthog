import type { ColumnDef } from '@tanstack/react-table'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconPlus } from '@posthog/icons'
import { Badge, Button, DataTable, Heading, Skeleton, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { IconKey } from 'lib/lemon-ui/icons'
import { organizationLogic } from 'scenes/organizationLogic'
import { QuillTagList } from 'scenes/settings/user/QuillTagList'
import { urls } from 'scenes/urls'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { QuillServiceAccountKeyActions } from './QuillServiceAccountKeyActions'
import { ServiceAccountKeyModal } from './ServiceAccountKeyModal'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function QuillServiceAccountPage(props: ServiceAccountLogicProps): JSX.Element {
    const logic = serviceAccountLogic(props)
    const {
        account,
        accountLoading,
        accountLoadFailed,
        apiKeys,
        apiKeysLoading,
        keysLoadFailed,
        createKeyDisabledReason,
    } = useValues(logic)
    const { loadAccount, loadApiKeys, startKeyCreation } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    const columns = useMemo<ColumnDef<ServiceAccountAPIKeyApi>[]>(
        () => [
            {
                accessorKey: 'label',
                header: 'Key',
                cell: ({ row: { original: key } }) => (
                    <div className="flex flex-col gap-1">
                        <Text className="break-words" weight="medium">
                            {key.label}
                        </Text>
                        <code>{key.mask_value}</code>
                        <Text size="xs" variant="muted">
                            Created <TZLabel time={key.created_at} />
                        </Text>
                        <Text size="xs" variant="muted">
                            {key.expires_at ? (
                                <>
                                    Expires <TZLabel time={key.expires_at} />
                                </>
                            ) : (
                                'Never expires'
                            )}
                        </Text>
                    </div>
                ),
            },
            {
                id: 'scopes',
                header: 'Scopes',
                cell: ({ row: { original: key } }) => (
                    <QuillTagList
                        tags={[...key.scopes].sort(
                            (a, b) => Number(b.endsWith(':write')) - Number(a.endsWith(':write'))
                        )}
                    />
                ),
            },
            {
                id: 'project_access',
                header: 'Project access',
                cell: ({ row: { original: key } }) =>
                    key.scoped_organizations?.length && !key.scoped_organizations.includes(props.organizationId)
                        ? 'No access to this organization'
                        : key.scoped_teams?.length
                          ? key.scoped_teams
                                .map(
                                    (id) =>
                                        currentOrganization?.teams.find((team) => team.id === id)?.name ??
                                        `Project ${id}`
                                )
                                .join(', ')
                          : 'No project restrictions',
            },
            {
                accessorKey: 'last_used_at',
                header: 'Last used',
                cell: ({ row }) => (row.original.last_used_at ? <TZLabel time={row.original.last_used_at} /> : 'Never'),
            },
            {
                id: 'actions',
                header: '',
                cell: ({ row }) => <QuillServiceAccountKeyActions {...props} apiKey={row.original} />,
                size: 48,
            },
        ],
        [currentOrganization, props.organizationId, props.accountId]
    )

    return (
        <SceneContent className="pb-8">
            <SceneTitleSection
                name={account?.name ?? 'Service account'}
                resourceType={{ type: 'service_account', forceIcon: <IconKey /> }}
                forceBackTo={{
                    key: 'service-accounts',
                    name: 'Service accounts',
                    path: urls.settings('organization-service-accounts'),
                }}
            />
            <div className="flex flex-col gap-4">
                {accountLoadFailed && !accountLoading ? (
                    <div role="alert">
                        <Text size="xs">
                            Couldn't load this service account. It may no longer be available. Try again.
                        </Text>
                        <Button onClick={loadAccount}>Retry</Button>
                    </div>
                ) : account === null ? (
                    <Skeleton className="h-16" />
                ) : (
                    <>
                        <div className="flex flex-wrap items-center gap-2">
                            <Badge variant={account.is_active ? 'success' : 'default'}>
                                {account.is_active ? 'Active' : 'Disabled'}
                            </Badge>
                            <Text size="xs" variant="muted" render={<span />}>
                                Created <TZLabel time={account.created_at} />
                            </Text>
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <Heading render={<h2 className="m-0" />}>API keys</Heading>
                            <Button
                                variant="primary"
                                onClick={startKeyCreation}
                                disabledReason={createKeyDisabledReason}
                                data-attr="service-account-key-create"
                            >
                                <IconPlus />
                                Create API key…
                            </Button>
                        </div>
                        <Text size="xs">
                            Keys authenticate as this service account. Each key can limit its API scopes and project
                            access. Only masked values are shown.
                        </Text>
                        {keysLoadFailed && !apiKeysLoading ? (
                            <div role="alert">
                                <Text size="xs">Couldn't load API keys. Try again.</Text>
                                <Button onClick={loadApiKeys}>Retry</Button>
                            </div>
                        ) : apiKeys === null ? (
                            <Skeleton className="h-32" />
                        ) : (
                            <DataTable
                                data={apiKeys}
                                columns={columns}
                                fullWidth
                                getRowId={(key) => key.id}
                                pageSize={20}
                                empty={<Text size="xs">This service account has no API keys.</Text>}
                            />
                        )}
                    </>
                )}
            </div>
            <ServiceAccountKeyModal {...props} />
        </SceneContent>
    )
}
