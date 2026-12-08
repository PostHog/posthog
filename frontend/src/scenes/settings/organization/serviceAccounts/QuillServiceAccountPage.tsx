import type { ColumnDef } from '@tanstack/react-table'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconPlus } from '@posthog/icons'
import {
    Badge,
    Button,
    DataTable,
    Empty,
    EmptyHeader,
    EmptyTitle,
    Heading,
    Skeleton,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { organizationLogic } from 'scenes/organizationLogic'
import { isExpired } from 'scenes/settings/shared/apiKeyExpiration'
import { QuillOptionalTime } from 'scenes/settings/shared/QuillOptionalTime'
import { EXPIRY_DATE_FORMAT, EXPIRY_TIME_FORMAT } from 'scenes/settings/user/personalAPIKeysUtils'
import { QuillTagList } from 'scenes/settings/user/QuillTagList'
import { ScopeGroupSummary } from 'scenes/settings/user/scopes/ScopeGroupSummary'
import { urls } from 'scenes/urls'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { QuillServiceAccountKeyActions } from './QuillServiceAccountKeyActions'
import { ServiceAccountKeyModal } from './ServiceAccountKeyModal'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
import { serviceAccountResourceType } from './serviceAccountResourceType'
import { accountStatusAction, confirmAccountStatusChange } from './serviceAccountStatus'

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
    const { loadAccount, loadAccountSuccess, loadApiKeys, startKeyCreation, startKeyEdit } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    const columns = useMemo<ColumnDef<ServiceAccountAPIKeyApi>[]>(
        () => [
            {
                id: 'label',
                header: 'Label',
                accessorKey: 'label',
                cell: ({ row: { original: key } }) => (
                    <div className="flex min-w-0 flex-col items-start">
                        <Button
                            variant="link-foreground"
                            size="sm"
                            className="max-w-60 truncate font-semibold"
                            data-attr="service-account-key-edit"
                            onClick={() => startKeyEdit(key)}
                        >
                            {key.label}
                        </Button>
                        {key.description && (
                            <Tooltip>
                                <TooltipTrigger
                                    render={
                                        <Text
                                            size="xs"
                                            variant="muted"
                                            render={<span />}
                                            className="max-w-60 truncate"
                                        />
                                    }
                                >
                                    {key.description}
                                </TooltipTrigger>
                                <TooltipContent className="max-w-80">{key.description}</TooltipContent>
                            </Tooltip>
                        )}
                    </div>
                ),
            },
            {
                id: 'status',
                header: 'Status',
                enableSorting: false,
                cell: ({ row: { original: key } }) =>
                    isExpired(key.expires_at) ? (
                        <Badge variant="destructive">Expired</Badge>
                    ) : !account?.is_active ? (
                        <Badge variant="default">Disabled</Badge>
                    ) : (
                        <Badge variant="success">Active</Badge>
                    ),
            },
            {
                id: 'mask_value',
                header: 'Secret key',
                enableSorting: false,
                cell: ({ row }) =>
                    row.original.mask_value ? (
                        <span className="font-mono ph-no-capture">{row.original.mask_value}</span>
                    ) : (
                        <span>No preview</span>
                    ),
            },
            {
                id: 'scopes',
                header: 'Scopes',
                enableSorting: false,
                cell: ({ row: { original: key } }) =>
                    key.scopes[0] === '*' ? (
                        <Badge variant="warning">All access</Badge>
                    ) : (
                        <QuillTagList
                            tags={[...key.scopes].sort(
                                (a, b) => Number(b.endsWith(':write')) - Number(a.endsWith(':write'))
                            )}
                            tooltip={<ScopeGroupSummary scopes={key.scopes} />}
                            onMoreClick={() => startKeyEdit(key)}
                        />
                    ),
            },
            {
                id: 'project_access',
                header: 'Project access',
                enableSorting: false,
                cell: ({ row: { original: key } }) =>
                    key.scoped_organizations?.length && !key.scoped_organizations.includes(props.organizationId) ? (
                        <Badge variant="destructive">No access</Badge>
                    ) : key.scoped_teams?.length ? (
                        <QuillTagList
                            tags={key.scoped_teams.map(
                                (id) =>
                                    currentOrganization?.teams.find((team) => team.id === id)?.name ?? `Project ${id}`
                            )}
                            onMoreClick={() => startKeyEdit(key)}
                        />
                    ) : (
                        <Badge variant="warning">All projects</Badge>
                    ),
            },
            {
                id: 'expires_at',
                header: 'Expires',
                accessorFn: (key) => (key.expires_at ? dayjs(key.expires_at).valueOf() : Number.MAX_SAFE_INTEGER),
                cell: ({ row }) =>
                    row.original.expires_at ? (
                        <TZLabel
                            time={row.original.expires_at}
                            formatDate={EXPIRY_DATE_FORMAT}
                            formatTime={EXPIRY_TIME_FORMAT}
                        />
                    ) : (
                        <QuillOptionalTime time={null} />
                    ),
            },
            {
                id: 'last_used_at',
                header: 'Last used',
                accessorFn: (key) => (key.last_used_at ? dayjs(key.last_used_at).valueOf() : 0),
                cell: ({ row }) => <QuillOptionalTime time={row.original.last_used_at} />,
            },
            {
                id: 'created_at',
                header: 'Created',
                enableSorting: false,
                cell: ({ row }) => <TZLabel time={row.original.created_at} />,
            },
            {
                id: 'last_rolled_at',
                header: 'Last rolled',
                enableSorting: false,
                cell: ({ row }) => <QuillOptionalTime time={row.original.last_rolled_at} />,
            },
            {
                id: 'actions',
                header: '',
                enableSorting: false,
                meta: { align: 'right' },
                cell: ({ row }) => <QuillServiceAccountKeyActions {...props} apiKey={row.original} />,
            },
        ],
        [currentOrganization, props.organizationId, props.accountId, account?.is_active, startKeyEdit]
    )

    return (
        <SceneContent className="pb-8">
            <SceneTitleSection
                name={account?.name ?? 'Service account'}
                resourceType={serviceAccountResourceType(account)}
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
                            <Button
                                variant="outline"
                                size="sm"
                                className="ml-auto"
                                onClick={() =>
                                    confirmAccountStatusChange(props.organizationId, account, loadAccountSuccess)
                                }
                            >
                                {accountStatusAction(account)}
                            </Button>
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
                                rowClassName={(key) =>
                                    !account.is_active || isExpired(key.expires_at) ? 'opacity-50' : undefined
                                }
                                pageSize={20}
                                empty={
                                    <Empty>
                                        <EmptyHeader>
                                            <EmptyTitle>No API keys</EmptyTitle>
                                        </EmptyHeader>
                                    </Empty>
                                }
                            />
                        )}
                    </>
                )}
            </div>
            <ServiceAccountKeyModal {...props} />
        </SceneContent>
    )
}
