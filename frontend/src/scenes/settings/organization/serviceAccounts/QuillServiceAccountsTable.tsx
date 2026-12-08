import type { ColumnDef } from '@tanstack/react-table'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconEllipsis, IconPlus } from '@posthog/icons'
import {
    Badge,
    Button,
    DataTable,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    InputGroup,
    InputGroupInput,
    Skeleton,
    Text,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { urls } from 'scenes/urls'

import type { ServiceAccountApi } from '~/generated/core/api.schemas'

import { QuillCreateServiceAccountModal } from './QuillCreateServiceAccountModal'
import { QuillRenameServiceAccountModal } from './QuillRenameServiceAccountModal'
import { ServiceAccountsLogicProps, serviceAccountsLogic } from './serviceAccountsLogic'
import { accountStatusAction, confirmAccountStatusChange } from './serviceAccountStatus'

export function QuillServiceAccountsTable(props: ServiceAccountsLogicProps): JSX.Element {
    const logic = serviceAccountsLogic(props)
    const { accounts, filteredAccounts, accountsLoading, loadFailed, search } = useValues(logic)
    const { loadAccounts, setSearch, setCreating, startRename } = useActions(logic)
    const columns = useMemo<ColumnDef<ServiceAccountApi>[]>(
        () => [
            {
                accessorKey: 'name',
                header: 'Name',
                cell: ({ row }) => (
                    <div className="flex items-center gap-2">
                        <ProfilePicture user={row.original.user} size="md" />
                        <Link to={urls.serviceAccount(row.original.id)} data-attr="service-account-open">
                            <span className="block truncate max-w-60 font-semibold">{row.original.name}</span>
                        </Link>
                    </div>
                ),
            },
            {
                accessorKey: 'is_active',
                header: 'Status',
                cell: ({ row }) => (
                    <Badge variant={row.original.is_active ? 'success' : 'default'}>
                        {row.original.is_active ? 'Active' : 'Disabled'}
                    </Badge>
                ),
            },
            {
                accessorKey: 'created_at',
                header: 'Created',
                cell: ({ row }) => <TZLabel time={row.original.created_at} />,
            },
            {
                id: 'actions',
                header: '',
                enableSorting: false,
                meta: { align: 'right' },
                cell: ({ row }) => (
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    size="icon"
                                    aria-label={`Actions for ${row.original.name}`}
                                    data-attr="service-account-actions"
                                    className="my-0.5"
                                />
                            }
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                            <DropdownMenuItem
                                render={
                                    <Button
                                        size="row"
                                        left
                                        render={<LinkPrimitive to={urls.serviceAccount(row.original.id)} />}
                                    />
                                }
                                data-attr="service-account-manage"
                            >
                                Manage credentials
                            </DropdownMenuItem>
                            <DropdownMenuItem
                                data-attr="service-account-rename"
                                onClick={() => startRename(row.original)}
                            >
                                Rename
                            </DropdownMenuItem>
                            <DropdownMenuItem
                                variant={row.original.is_active ? 'destructive' : 'default'}
                                data-attr={
                                    row.original.is_active ? 'service-account-disable' : 'service-account-enable'
                                }
                                onClick={() =>
                                    confirmAccountStatusChange(props.organizationId, row.original, () => loadAccounts())
                                }
                            >
                                {accountStatusAction(row.original)}
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>
                ),
            },
        ],
        [props.organizationId, loadAccounts, startRename]
    )

    return (
        <div data-quill className="flex flex-col gap-4">
            <div className="flex flex-wrap items-center gap-2">
                <InputGroup size="sm" className="flex-1 basis-72 max-w-full">
                    <InputGroupInput
                        type="search"
                        placeholder="Search by name"
                        aria-label="Search service accounts"
                        value={search}
                        onChange={(event) => setSearch(event.target.value)}
                    />
                </InputGroup>
                <Button
                    variant="primary"
                    onClick={() => setCreating(true)}
                    data-attr="service-account-create"
                    className="ml-auto"
                >
                    <IconPlus />
                    Create service account
                </Button>
            </div>
            {loadFailed && !accountsLoading ? (
                <div role="alert">
                    <Text size="xs">Couldn't load service accounts. Try again.</Text>
                    <Button onClick={() => loadAccounts()}>Retry</Button>
                </div>
            ) : accounts === null ? (
                <Skeleton className="h-32" />
            ) : (
                <div aria-busy={accountsLoading}>
                    <DataTable
                        data={filteredAccounts}
                        columns={columns}
                        fullWidth
                        getRowId={(account) => account.id}
                        pageSize={20}
                        empty={
                            <Text size="xs">
                                {search.trim() ? 'No service accounts match your search.' : 'No service accounts yet.'}
                            </Text>
                        }
                    />
                </div>
            )}
            <QuillCreateServiceAccountModal {...props} />
            <QuillRenameServiceAccountModal {...props} />
        </div>
    )
}
