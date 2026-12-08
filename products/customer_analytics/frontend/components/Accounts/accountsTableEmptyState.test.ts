import {
    AccountsTableAccountField,
    type AccountsTableAccountFieldFilter,
    AccountsTableAccountFieldOperator,
    type AccountsTableQuery,
    NodeKind,
} from '~/queries/schema/schema-general'

import { getAccountsTableSearchEmptyState } from './accountsTableEmptyState'

describe('getAccountsTableSearchEmptyState', () => {
    const searchQuery = {
        kind: NodeKind.AccountsTableQuery,
        columns: [],
        filters: [{ kind: 'search', query: 'example.com' }],
    } satisfies AccountsTableQuery
    const churnedFilter: AccountsTableAccountFieldFilter = {
        kind: 'account_field',
        field: AccountsTableAccountField.ChurnedAt,
        operator: AccountsTableAccountFieldOperator.IsSet,
        values: [],
    }

    it('offers the churn filter for the default search', () => {
        expect(getAccountsTableSearchEmptyState(searchQuery)).toEqual({
            emptyStateHeading: 'No accounts match your search',
            emptyStateDetail:
                'Churned accounts are hidden by default. To search them, add the “Churned at” filter and choose “is set”.',
        })
    })

    const churnExclusion = { ...churnedFilter, operator: AccountsTableAccountFieldOperator.IsNotSet }

    it.each<[string, AccountsTableQuery]>([
        ['a global filter', { ...searchQuery, filters: [...searchQuery.filters, churnExclusion] }],
        ['a filter group', { ...searchQuery, filterGroups: [[churnExclusion]] }],
    ])('suggests changing the existing churn exclusion in %s', (_, query) => {
        expect(getAccountsTableSearchEmptyState(query)).toEqual({
            emptyStateHeading: 'No accounts match your search with these filters',
            emptyStateDetail: 'Change the “Churned at” filter to “is set” to search churned accounts.',
        })
    })

    it.each<[string, AccountsTableQuery]>([
        ['churn inclusion', { ...searchQuery, includeChurned: true }],
        ['a churned-at is set filter', { ...searchQuery, filters: [...searchQuery.filters, churnedFilter] }],
        [
            'a churn date filter',
            {
                ...searchQuery,
                filters: [
                    ...searchQuery.filters,
                    {
                        ...churnedFilter,
                        operator: AccountsTableAccountFieldOperator.DateAfter,
                        values: ['2026-01-01'],
                    },
                ],
            },
        ],
        [
            'an ignored-at is set filter in an OR group',
            {
                ...searchQuery,
                filterGroups: [
                    [
                        {
                            kind: 'account_field',
                            field: AccountsTableAccountField.Name,
                            operator: AccountsTableAccountFieldOperator.IsSet,
                            values: [],
                        },
                    ],
                    [{ ...churnedFilter, field: AccountsTableAccountField.IgnoredAt }],
                ],
            },
        ],
    ])('suggests adjusting the search or filters with %s', (_, query) => {
        expect(getAccountsTableSearchEmptyState(query)?.emptyStateDetail).toBe(
            'Try a different search or adjust your filters.'
        )
    })

    it('keeps the ordinary empty state when there is no search', () => {
        expect(getAccountsTableSearchEmptyState({ ...searchQuery, filters: [] })).toBeNull()
    })
})
