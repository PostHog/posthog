import {
    AccountsTableAccountField,
    AccountsTableAccountFieldOperator,
    type AccountsTableQuery,
} from '~/queries/schema/schema-general'

export function getAccountsTableSearchEmptyState(query: AccountsTableQuery | null): {
    emptyStateHeading: string
    emptyStateDetail: string
} | null {
    if (!query?.filters?.some((filter) => filter.kind === 'search')) {
        return null
    }

    const filters = [...query.filters, ...(query.filterGroups ?? []).flat()]
    const accountFieldFilters = filters.filter((filter) => filter.kind === 'account_field')
    const hasLifecycleInclusionFilter = accountFieldFilters.some(
        (filter) =>
            (filter.field === AccountsTableAccountField.ChurnedAt ||
                filter.field === AccountsTableAccountField.IgnoredAt) &&
            filter.operator !== AccountsTableAccountFieldOperator.IsNotSet
    )
    const hasChurnExclusion = accountFieldFilters.some(
        (filter) =>
            filter.field === AccountsTableAccountField.ChurnedAt &&
            filter.operator === AccountsTableAccountFieldOperator.IsNotSet
    )

    let emptyStateDetail =
        'Churned accounts are hidden by default. To search them, add the “Churned at” filter and choose “is set”.'
    if (query.includeChurned || hasLifecycleInclusionFilter) {
        emptyStateDetail = 'Try a different search or adjust your filters.'
    } else if (hasChurnExclusion) {
        emptyStateDetail = 'Change the “Churned at” filter to “is set” to search churned accounts.'
    }

    return {
        emptyStateHeading: filters.some((filter) => filter.kind !== 'search')
            ? 'No accounts match your search with these filters'
            : 'No accounts match your search',
        emptyStateDetail,
    }
}
