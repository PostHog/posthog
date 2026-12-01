import { parseSelectAst } from 'lib/monaco/hogqlParser'

import { DataTableNode, DataVisualizationNode, HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { ChartDisplayType } from '~/types'

import { CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS } from '../../constants'
import { getTileRecord, getTileString, type AccountViewTileConfig } from './accountViewTileConfig'

// pinned: saved tile queries reference this placeholder name.
export const ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME = 'account_external_id'
export const ACCOUNT_SQL_QUERY_PLACEHOLDER = `{${ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME}}`

type ASTNode = Awaited<ReturnType<typeof parseSelectAst>>

type AccountSqlQueryPlaceholderUse = 'none' | 'account' | 'unsupported'

function getAccountSqlQueryPlaceholderUse(value: unknown): AccountSqlQueryPlaceholderUse {
    if (!value || typeof value !== 'object') {
        return 'none'
    }
    const node = value as ASTNode
    if (node.node === 'Placeholder') {
        return node.expr?.node === 'Field' &&
            node.expr.chain.length === 1 &&
            node.expr.chain[0] === ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME
            ? 'account'
            : 'unsupported'
    }
    if (node.node === 'HogQLXTag' || (node.node === 'JoinExpr' && node.table_args?.length)) {
        return 'unsupported'
    }
    let use: AccountSqlQueryPlaceholderUse = 'none'
    for (const child of Object.values(value)) {
        const childUse = getAccountSqlQueryPlaceholderUse(child)
        if (childUse === 'unsupported') {
            return 'unsupported'
        }
        if (childUse === 'account') {
            use = 'account'
        }
    }
    return use
}

export function getAccountSqlQuery(config: AccountViewTileConfig | undefined): string {
    return getTileString(config, 'query')
}

export function getAccountSqlVisualizationConfig(query: DataVisualizationNode): AccountViewTileConfig {
    return {
        display: query.display ?? ChartDisplayType.ActionsTable,
        ...(query.chartSettings ? { chartSettings: query.chartSettings } : {}),
        ...(query.tableSettings ? { tableSettings: query.tableSettings } : {}),
    }
}

export function createAccountSqlVisualizationNode(
    source: HogQLQuery,
    config: AccountViewTileConfig | undefined
): DataVisualizationNode {
    const visualization = getTileRecord(config, 'visualization') ?? {}
    return {
        kind: NodeKind.DataVisualizationNode,
        source,
        display: Object.values(ChartDisplayType).includes(visualization.display as ChartDisplayType)
            ? (visualization.display as ChartDisplayType)
            : ChartDisplayType.ActionsTable,
        ...(getTileRecord(visualization, 'chartSettings')
            ? { chartSettings: visualization.chartSettings as DataVisualizationNode['chartSettings'] }
            : {}),
        ...(getTileRecord(visualization, 'tableSettings')
            ? { tableSettings: visualization.tableSettings as DataVisualizationNode['tableSettings'] }
            : {}),
    }
}

async function hasAccountSqlQueryPlaceholder(query: string): Promise<boolean> {
    try {
        const ast = await parseSelectAst(query)
        return (
            ['SelectQuery', 'SelectSetQuery'].includes(ast.node) && getAccountSqlQueryPlaceholderUse(ast) === 'account'
        )
    } catch {
        return false
    }
}

export async function getAccountSqlQueryConfigError(config: AccountViewTileConfig): Promise<string | undefined> {
    const query = getAccountSqlQuery(config)
    if (!query.trim()) {
        return 'Enter a SQL query'
    }
    return (await hasAccountSqlQueryPlaceholder(query))
        ? undefined
        : `Enter a valid SQL query that uses ${ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to the current account. Other placeholders, table functions, and query tags are not supported.`
}

export async function createAccountSqlQueryNode(query: string, externalId: string): Promise<DataTableNode | null> {
    if (!query.trim() || !externalId.trim()) {
        return null
    }
    if (!(await hasAccountSqlQueryPlaceholder(query))) {
        return null
    }
    return {
        kind: NodeKind.DataTableNode,
        source: {
            kind: NodeKind.HogQLQuery,
            query,
            values: { [ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME]: externalId },
            tags: CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS,
        },
        showTimings: false,
        showOpenEditorButton: false,
        embedded: true,
    }
}
