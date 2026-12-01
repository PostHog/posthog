import { useValues } from 'kea'

import { organizationLogic } from 'scenes/organizationLogic'

import { ServiceAccountsTable } from './ServiceAccountsTable'

export function ServiceAccounts(): JSX.Element | null {
    const { currentOrganization } = useValues(organizationLogic)

    if (!currentOrganization) {
        return null
    }

    return <ServiceAccountsTable organizationId={currentOrganization.id} />
}
