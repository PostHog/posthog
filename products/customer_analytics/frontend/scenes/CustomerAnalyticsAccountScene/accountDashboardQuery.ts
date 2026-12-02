import { NodeKind } from '~/queries/schema/schema-general'

import type { RunQuery } from 'products/dashboards_v2/frontend/query/queryTypes'

import { ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME } from '../../components/Accounts/accountSqlQuery'
import { CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS } from '../../constants'

/**
 * Binds the open account to every HogQL query on an account dashboard, the same way SQL widgets do, so a saved
 * view's `{account_external_id}` resolves to whichever account is open.
 */
export function bindAccountToRunQuery(runQuery: RunQuery, externalId: string): RunQuery {
    return (request, signal) => {
        if (request.query.language !== 'hogql') {
            return runQuery(request, signal)
        }
        return runQuery(
            {
                ...request,
                query: {
                    language: 'query',
                    query: {
                        kind: NodeKind.HogQLQuery,
                        query: request.query.query,
                        values: { [ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME]: externalId },
                        tags: CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS,
                    },
                },
            },
            signal
        )
    }
}
