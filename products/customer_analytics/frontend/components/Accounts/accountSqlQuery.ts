import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { parseSelectAst } from 'lib/monaco/hogqlParser'
import type { SQLEditorPlaceholder } from 'scenes/data-warehouse/editor/sqlEditorPlaceholders'

import { DataTableNode, DataVisualizationNode, HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { ChartDisplayType } from '~/types'

import { connectionSelectorLogic } from 'products/data_warehouse/frontend/shared/logics/connectionSelectorLogic'

import { CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS } from '../../constants'
import type { CustomPropertyDefinitionApi, CustomPropertyValueApi } from '../../generated/api.schemas'
import { getTileRecord, getTileString, type AccountViewTileConfig } from './accountViewTileConfig'

// pinned: saved tile queries reference this placeholder name.
export const ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME = 'account_external_id'
export const ACCOUNT_SQL_QUERY_PLACEHOLDER = `{${ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME}}`

// pinned: saved tile queries reference custom properties as `{custom_<key>}`.
export const CUSTOM_PROPERTY_PLACEHOLDER_PREFIX = 'custom_'
const CUSTOM_PROPERTY_PLACEHOLDER_PATTERN = /^custom_[a-z0-9_]+$/

export type CustomPropertyPlaceholderValues = Record<string, CustomPropertyValueApi['value'] | null>

export type AccountSqlQueryResult =
    | { kind: 'ready'; node: DataTableNode; boundCustomPropertyValues: CustomPropertyPlaceholderValues }
    | { kind: 'invalid'; message: string }
    | { kind: 'needs-custom-property-values' }

type ASTNode = Awaited<ReturnType<typeof parseSelectAst>>

function getSupportedPlaceholderName(placeholder: ASTNode): string | null {
    const name =
        placeholder.expr?.node === 'Field' && placeholder.expr.chain.length === 1 ? placeholder.expr.chain[0] : null
    return name === ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME ||
        (typeof name === 'string' && CUSTOM_PROPERTY_PLACEHOLDER_PATTERN.test(name))
        ? name
        : null
}

function collectAccountSqlQueryPlaceholderNames(value: unknown, names: Set<string>): boolean {
    if (!value || typeof value !== 'object') {
        return true
    }
    const node = value as ASTNode
    if (node.node === 'Placeholder') {
        const name = getSupportedPlaceholderName(node)
        if (!name) {
            return false
        }
        names.add(name)
        return true
    }
    if (node.node === 'HogQLXTag' || (node.node === 'JoinExpr' && node.table_args?.length)) {
        return false
    }
    return Object.values(value).every((child) => collectAccountSqlQueryPlaceholderNames(child, names))
}

async function parseAccountSqlQueryPlaceholderNames(query: string): Promise<Set<string> | null> {
    try {
        const ast = await parseSelectAst(query)
        const names = new Set<string>()
        return ['SelectQuery', 'SelectSetQuery'].includes(ast.node) &&
            collectAccountSqlQueryPlaceholderNames(ast, names) &&
            names.has(ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME)
            ? names
            : null
    } catch {
        return null
    }
}

function filterKeyedCustomPropertyDefinitions(
    definitions: CustomPropertyDefinitionApi[]
): (CustomPropertyDefinitionApi & { key: string })[] {
    return definitions.filter((definition): definition is CustomPropertyDefinitionApi & { key: string } =>
        Boolean(definition.key)
    )
}

export function createCustomPropertyPlaceholderValues(
    definitions: CustomPropertyDefinitionApi[],
    values: CustomPropertyValueApi[]
): CustomPropertyPlaceholderValues {
    const valueByDefinitionId = new Map(values.map(({ definition_id, value }) => [definition_id, value]))
    return Object.fromEntries(
        filterKeyedCustomPropertyDefinitions(definitions).map(({ id, key }) => [
            `${CUSTOM_PROPERTY_PLACEHOLDER_PREFIX}${key}`,
            valueByDefinitionId.get(id) ?? null,
        ])
    )
}

export function createCustomPropertyPlaceholders(
    definitions: CustomPropertyDefinitionApi[],
    values: CustomPropertyValueApi[]
): SQLEditorPlaceholder[] {
    const placeholderValues = createCustomPropertyPlaceholderValues(definitions, values)
    return filterKeyedCustomPropertyDefinitions(definitions)
        .map(({ key, name }) => {
            const placeholderName = `${CUSTOM_PROPERTY_PLACEHOLDER_PREFIX}${key}`
            const value = placeholderValues[placeholderName]
            // Metadata globals can't hold null, so an unset property previews as an empty string.
            return { name: placeholderName, description: name, previewValue: value ?? '' }
        })
        .sort((first, second) => first.description.localeCompare(second.description))
}

export function getAccountSqlQuery(config: AccountViewTileConfig | undefined): string {
    return getTileString(config, 'query')
}

export function getAccountSqlQueryConnectionEngine(config: AccountViewTileConfig): string {
    if (!config.connectionId) {
        return 'posthog_warehouse'
    }
    return (
        connectionSelectorLogic.findMounted()?.values.connectionOptions?.find(({ id }) => id === config.connectionId)
            ?.engine ?? 'unknown'
    )
}

export function getAccountSqlQueryConnectionError(connectionId: unknown): string | undefined {
    return connectionId === undefined ||
        (typeof connectionId === 'string' &&
            /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(connectionId))
        ? undefined
        : 'This SQL query has an invalid connection. Edit the tile and choose a connection again.'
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

export async function getAccountSqlQueryConfigError(config: AccountViewTileConfig): Promise<string | undefined> {
    const connectionError = getAccountSqlQueryConnectionError(config.connectionId)
    if (connectionError) {
        return connectionError
    }
    const query = getAccountSqlQuery(config)
    if (!query.trim()) {
        return 'Enter a SQL query'
    }
    const names = await parseAccountSqlQueryPlaceholderNames(query)
    const customPropertyPlaceholdersEnabled = areCustomPropertyPlaceholdersEnabled()
    if (names && (customPropertyPlaceholdersEnabled || names.size === 1)) {
        return undefined
    }
    return customPropertyPlaceholdersEnabled
        ? `Enter a valid SQL query that uses ${ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to the current account. You can also use custom property placeholders, such as {custom_arr}. Other placeholders, table functions, and query tags are not supported.`
        : `Enter a valid SQL query that uses ${ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to the current account. Other placeholders, table functions, and query tags are not supported.`
}

export function areCustomPropertyPlaceholdersEnabled(): boolean {
    return !!featureFlagLogic.findMounted()?.values.featureFlags[
        FEATURE_FLAGS.CUSTOMER_ANALYTICS_SQL_CUSTOM_PROPERTY_PLACEHOLDERS
    ]
}

export async function createAccountSqlQueryNode(
    query: string,
    externalId: string,
    connectionId?: unknown,
    customPropertyValues: CustomPropertyPlaceholderValues | null = null
): Promise<AccountSqlQueryResult> {
    const connectionError = getAccountSqlQueryConnectionError(connectionId)
    if (connectionError) {
        return { kind: 'invalid', message: connectionError }
    }
    if (!externalId.trim()) {
        return {
            kind: 'invalid',
            message: "This account isn't linked to analytics data yet, so the query can't be filtered to it.",
        }
    }
    const names = query.trim() ? await parseAccountSqlQueryPlaceholderNames(query) : null
    if (!names) {
        return {
            kind: 'invalid',
            message: `Couldn't validate this query. Edit this tile and use ${ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to this account.`,
        }
    }
    const customPropertyNames = [...names].filter((name) => name !== ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME)
    if (customPropertyNames.length > 0 && !customPropertyValues) {
        return { kind: 'needs-custom-property-values' }
    }
    const unknownName = customPropertyNames.find((name) => !(name in (customPropertyValues ?? {})))
    if (unknownName) {
        return {
            kind: 'invalid',
            message: `{${unknownName}} doesn't match any custom property. Edit this tile and choose a placeholder from the list.`,
        }
    }
    const boundCustomPropertyValues = Object.fromEntries(
        customPropertyNames.map((name) => [name, customPropertyValues?.[name] ?? null])
    )
    return {
        kind: 'ready',
        boundCustomPropertyValues,
        node: {
            kind: NodeKind.DataTableNode,
            source: {
                kind: NodeKind.HogQLQuery,
                query,
                ...(typeof connectionId === 'string' ? { connectionId } : {}),
                values: { [ACCOUNT_SQL_QUERY_PLACEHOLDER_NAME]: externalId, ...boundCustomPropertyValues },
                tags: CUSTOMER_ANALYTICS_DEFAULT_QUERY_TAGS,
            },
            showTimings: false,
            showOpenEditorButton: false,
            embedded: true,
        },
    }
}
