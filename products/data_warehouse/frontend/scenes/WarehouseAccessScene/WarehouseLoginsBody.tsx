import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import {
    Button,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Table,
    TableBody,
    TableHead,
    TableHeader,
    TableRow,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { orderLogins } from './orderLogins'
import { WarehouseLoginRow } from './WarehouseLoginRow'
import { warehouseLoginsLogic } from './warehouseLoginsLogic'

// pinned: the data-attr values and analytics event names in this file feed autocapture and dashboards, so renaming them breaks both.

export function WarehouseLoginsBody(): JSX.Element {
    const { logins, loginsFailed } = useValues(warehouseLoginsLogic)
    const { loadLogins } = useActions(warehouseLoginsLogic)

    if (logins === null && !loginsFailed) {
        return <Skeleton className="h-24 w-full" />
    }
    if (logins === null) {
        return (
            <Empty>
                <EmptyHeader>
                    <EmptyTitle>Couldn't load logins</EmptyTitle>
                    <EmptyDescription>Check your connection and try again.</EmptyDescription>
                </EmptyHeader>
                <Button
                    onClick={() => {
                        posthog.capture('warehouse access logins retry clicked')
                        loadLogins()
                    }}
                    data-attr="warehouse-access-logins-retry"
                >
                    Try again
                </Button>
            </Empty>
        )
    }
    if (logins.length === 0) {
        return (
            <Empty>
                <EmptyHeader>
                    <EmptyTitle>No logins yet</EmptyTitle>
                    <EmptyDescription>Create a login to connect a tool to the warehouse.</EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }
    return (
        <>
            <div className="max-w-full overflow-x-auto">
                <Table>
                    <TableHeader>
                        <TableRow>
                            <TableHead>Username</TableHead>
                            <TableHead>Access</TableHead>
                            <TableHead>Status</TableHead>
                            <TableHead className="text-right">Queries (30 d)</TableHead>
                            <TableHead className="text-right">Scanned (30 d)</TableHead>
                            <TableHead>Created</TableHead>
                            <TableHead>
                                <span className="sr-only">Actions</span>
                            </TableHead>
                        </TableRow>
                    </TableHeader>
                    <TableBody>
                        {orderLogins(logins).map((login) => (
                            <WarehouseLoginRow key={login.username} login={login} />
                        ))}
                    </TableBody>
                </Table>
            </div>
            <Text size="xs" variant="muted" className="px-3 pt-2">
                These counts cover queries each login ran itself. Queries from the SQL editor and other PostHog features
                use PostHog's own credentials, so they appear on the{' '}
                <LinkPrimitive to={urls.warehouseUsage()} data-attr="warehouse-access-usage-link">
                    usage page
                </LinkPrimitive>
                . A dash means the count isn't available.
            </Text>
            {logins.some((login) => !login.works_with_trino) ? (
                <Text size="xs" variant="muted" className="px-3 pt-2" render={<p />}>
                    Project logins can't sign in to Trino yet, because Trino doesn't support project-scoped access. Use
                    a full-access login to connect.
                </Text>
            ) : null}
        </>
    )
}
