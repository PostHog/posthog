import './AccountSqlQueryTile.scss'

import clsx from 'clsx'
import { useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { LemonBanner, Spinner } from '@posthog/lemon-ui'

import { projectLogic } from 'scenes/projectLogic'

import { Query } from '~/queries/Query/Query'
import { DataVisualizationNode, NodeKind } from '~/queries/schema/schema-general'
import { ChartDisplayType } from '~/types'

import {
    ACCOUNT_SQL_QUERY_PLACEHOLDER,
    createAccountSqlVisualizationNode,
    getAccountSqlQuery,
    getAccountSqlQueryConnectionError,
} from './accountSqlQuery'
import { accountSqlQueryLogic } from './accountSqlQueryLogic'
import type { AccountViewTileConfig } from './accountViewTileConfig'

interface AccountSqlQueryTileProps {
    projectId?: number
    accountId: string
    externalId: string
    instanceId?: string
    initialConfig?: AccountViewTileConfig
    onVisualizationChange?: (query: DataVisualizationNode) => void
    onLoadingChange?: (loading: boolean) => void
}

export function AccountSqlQueryTile({
    projectId: suppliedProjectId,
    accountId,
    externalId,
    instanceId,
    initialConfig,
    onVisualizationChange,
    onLoadingChange,
}: AccountSqlQueryTileProps): JSX.Element {
    const [resultLoading, setResultLoading] = useState(true)
    const { currentProjectId } = useValues(projectLogic)
    const projectId = suppliedProjectId ?? currentProjectId ?? 0
    const query = getAccountSqlQuery(initialConfig)
    const connectionId = initialConfig?.connectionId
    const connectionError = getAccountSqlQueryConnectionError(connectionId)
    const { queryResult, queryResultLoading, queryKey, customPropertyValuesLoadFailed } = useValues(
        accountSqlQueryLogic({ projectId, accountId, externalId, instanceId, query, connectionId })
    )
    const node = queryResult?.kind === 'ready' ? queryResult.node : null
    const waitingForCustomProperties =
        queryResult?.kind === 'needs-custom-property-values' && !customPropertyValuesLoadFailed
    const queryNodeLoading = queryResultLoading || !queryResult || waitingForCustomProperties
    const visualization = useMemo(
        () =>
            node && node.source.kind === NodeKind.HogQLQuery && (initialConfig?.visualization || onVisualizationChange)
                ? createAccountSqlVisualizationNode(node.source, initialConfig)
                : null,
        [node, initialConfig, onVisualizationChange]
    )
    const isSavedChart =
        !!visualization && visualization.display !== ChartDisplayType.ActionsTable && !onVisualizationChange
    useEffect(() => {
        onLoadingChange?.(queryNodeLoading || (!!node && resultLoading))
    }, [onLoadingChange, queryNodeLoading, node, resultLoading])
    useEffect(() => () => onLoadingChange?.(false), [onLoadingChange])
    if (connectionError) {
        return <LemonBanner type="error">{connectionError}</LemonBanner>
    }
    if (!query.trim()) {
        return (
            <p className="m-0 pb-2 text-sm text-secondary">
                Edit this tile to add a SQL query. Use {ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to this
                account.
            </p>
        )
    }
    if (queryNodeLoading) {
        return onLoadingChange ? <></> : <Spinner />
    }
    if (!node) {
        return (
            <LemonBanner type="warning" className="mb-2">
                {queryResult?.kind === 'invalid'
                    ? queryResult.message
                    : "Couldn't load this account's custom properties. Refresh the page to try again."}
            </LemonBanner>
        )
    }
    return (
        <div
            className={clsx('AccountSqlQueryTile ph-no-capture', {
                'AccountSqlQueryTile--chart flex h-80 flex-col has-[.DataVisualizationTable]:h-auto': isSavedChart,
                'AccountSqlQueryTile--table': !onVisualizationChange && !isSavedChart,
            })}
        >
            <Query
                key={queryKey}
                uniqueKey={`SQLEditor-account-sql-${queryKey}`}
                query={visualization ?? node}
                setQuery={
                    onVisualizationChange
                        ? (updated) => {
                              if (updated.kind === NodeKind.DataVisualizationNode) {
                                  onVisualizationChange(updated)
                              }
                          }
                        : undefined
                }
                context={{
                    onLoadingChange: onLoadingChange ? setResultLoading : undefined,
                    externalLoadingIndicator: !!onLoadingChange,
                    dataTableCaptureQueryTelemetry: false,
                    dataTableRenderPlainText: true,
                    insightProps: {
                        dashboardItemId: `new-SQLEditor-account-sql-query-${queryKey}`,
                    },
                }}
                readOnly={!onVisualizationChange}
                embedded={!onVisualizationChange}
            />
        </div>
    )
}
