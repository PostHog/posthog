import { RowFilter, RowFilterOperator } from '~/types'

import type { RowFilterColumnApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

// Client-side mirror of the backend classifier (predicates.py) so the UI can validate before
// the PATCH. The backend re-validates and is the source of truth.

export type RowFilterColumnCategory = 'integer' | 'numeric' | 'string' | 'boolean' | 'date' | 'timestamp' | 'unknown'

export const ROW_FILTER_OPERATORS: RowFilterOperator[] = ['>', '>=', '<', '<=', '=', '!=', 'IN', 'NOT IN']

// Mirrors `MAX_ROW_FILTERS` in predicates.py so the editor can cap before the PATCH 400s.
export const MAX_ROW_FILTERS = 20

const OPERATOR_LABELS: Record<RowFilterOperator, string> = {
    '>': '> greater than',
    '>=': '≥ greater than or equal',
    '<': '< less than',
    '<=': '≤ less than or equal',
    '=': '= equals',
    '!=': '≠ not equal',
    IN: 'IN one of',
    'NOT IN': 'NOT IN any of',
}

export function rowFilterOperatorLabel(operator: RowFilterOperator): string {
    return OPERATOR_LABELS[operator]
}

export function isMultiValueOperator(operator: RowFilterOperator): boolean {
    return operator === 'IN' || operator === 'NOT IN'
}

const INTEGER_TYPES = new Set([
    'int',
    'int2',
    'int4',
    'int8',
    'int16',
    'int32',
    'int64',
    'int128',
    'int256',
    'integer',
    'smallint',
    'mediumint',
    'bigint',
    'tinyint',
    'byteint',
    'serial',
    'smallserial',
    'bigserial',
    'uint8',
    'uint16',
    'uint32',
    'uint64',
    'uint128',
    'uint256',
])

const NUMERIC_TYPES = new Set([
    'numeric',
    'decimal',
    'decimal128',
    'decimal256',
    'real',
    'double',
    'double precision',
    'float',
    'float4',
    'float8',
    'float16',
    'halffloat',
    'float32',
    'float64',
    'number',
    'money',
    'smallmoney',
    'bignumeric',
    'dec',
    'fixed',
])

const STRING_TYPES = new Set([
    'char',
    'character',
    'character varying',
    'varchar',
    'varchar2',
    'nchar',
    'nvarchar',
    'nvarchar2',
    'text',
    'tinytext',
    'mediumtext',
    'longtext',
    'ntext',
    'string',
    'large_string',
    'utf8',
    'large_utf8',
    'fixedstring',
    'clob',
    'nclob',
    'uuid',
    'uniqueidentifier',
    'name',
    'citext',
    'enum',
    // json / jsonb excluded (unfilterable) — mirror of `_STRING_TYPES` in predicates.py.
])

const BOOLEAN_TYPES = new Set(['bool', 'boolean', 'bit'])
const DATE_TYPES = new Set(['date', 'date32', 'date64'])
const TIMESTAMP_TYPES = new Set([
    'timestamp',
    'timestamptz',
    'timestamp with time zone',
    'timestamp without time zone',
    'datetime',
    'datetime2',
    'datetime64',
    'smalldatetime',
    'datetimeoffset',
])

function stripNullableWrappers(dataType: string): string {
    let current = dataType.trim()
    // eslint-disable-next-line no-constant-condition
    while (true) {
        if (current.startsWith('Nullable(') && current.endsWith(')')) {
            current = current.slice('Nullable('.length, -1).trim()
        } else if (current.startsWith('LowCardinality(') && current.endsWith(')')) {
            current = current.slice('LowCardinality('.length, -1).trim()
        } else {
            return current
        }
    }
}

const ARROW_BRACKET_PARAM_TYPES = new Set(['date32', 'date64', 'timestamp'])

function stripTypeParams(dataType: string): string {
    const paren = dataType.indexOf('(')
    let base = paren === -1 ? dataType : dataType.slice(0, paren)
    const bracket = base.indexOf('[')
    if (bracket !== -1 && base.endsWith(']') && bracket < base.length - 2) {
        const prefix = base.slice(0, bracket).trim()
        if (ARROW_BRACKET_PARAM_TYPES.has(prefix.toLowerCase())) {
            base = prefix
        }
    }
    return base.trim()
}

export function classifyColumnType(dataType: string | undefined | null): RowFilterColumnCategory {
    if (!dataType || !dataType.trim()) {
        return 'unknown'
    }
    const inner = stripNullableWrappers(dataType)
    if (inner.includes('[]')) {
        return 'unknown'
    }
    const base = stripTypeParams(inner).toLowerCase()
    if (INTEGER_TYPES.has(base)) {
        return 'integer'
    }
    if (NUMERIC_TYPES.has(base)) {
        return 'numeric'
    }
    if (BOOLEAN_TYPES.has(base)) {
        return 'boolean'
    }
    if (DATE_TYPES.has(base)) {
        return 'date'
    }
    if (STRING_TYPES.has(base)) {
        return 'string'
    }
    if (TIMESTAMP_TYPES.has(base) || base.startsWith('timestamp') || base.startsWith('datetime')) {
        return 'timestamp'
    }
    return 'unknown'
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/
const ISO_DATETIME = /^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?)?$/

/** Validate a scalar value against the column's type. Returns an error string, or `null` if valid. */
export function validateRowFilterValue(
    category: RowFilterColumnCategory,
    value: string | number | boolean
): string | null {
    switch (category) {
        case 'unknown':
            return 'This column type is not supported for filtering'
        case 'boolean':
            if (typeof value === 'boolean') {
                return null
            }
            return 'Pick true or false'
        case 'integer': {
            const raw = String(value).trim()
            if (raw === '' || !/^[+-]?\d+$/.test(raw)) {
                return 'Enter a whole number'
            }
            return null
        }
        case 'numeric': {
            const raw = String(value).trim()
            if (raw === '' || !Number.isFinite(Number(raw))) {
                return 'Enter a number'
            }
            return null
        }
        case 'string':
            return typeof value === 'string' ? null : 'Enter a text value'
        case 'date': {
            const raw = String(value).trim()
            if (!ISO_DATE.test(raw) || Number.isNaN(Date.parse(raw))) {
                return 'Enter a date as YYYY-MM-DD'
            }
            return null
        }
        case 'timestamp': {
            const raw = String(value).trim()
            if (!ISO_DATETIME.test(raw) || Number.isNaN(Date.parse(raw))) {
                return 'Enter a date or timestamp (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)'
            }
            return null
        }
    }
}

// Split on commas that are not inside single quotes; quote chars stay in each piece.
// Throws on an unterminated quote (mirrors the backend `_split_top_level_commas`).
function splitTopLevelCommas(raw: string): string[] {
    const pieces: string[] = []
    let buf = ''
    let inQuote = false
    for (let i = 0; i < raw.length; i++) {
        const ch = raw[i]
        if (ch === "'") {
            buf += ch
            if (inQuote && raw[i + 1] === "'") {
                buf += "'"
                i++
                continue
            }
            inQuote = !inQuote
        } else if (ch === ',' && !inQuote) {
            pieces.push(buf)
            buf = ''
        } else {
            buf += ch
        }
    }
    if (inQuote) {
        throw new Error('Unterminated quote in list')
    }
    pieces.push(buf)
    return pieces
}

/**
 * Parse a comma-separated `IN` / `NOT IN` list into element strings. Mirrors the backend
 * `_split_in_list`: trims, keeps quoted contents verbatim, unescapes `''`. Throws on an open quote.
 */
export function parseInList(raw: string): string[] {
    if (!raw.trim()) {
        return []
    }
    return splitTopLevelCommas(raw).map((piece) => {
        const token = piece.trim()
        if (token.length >= 2 && token.startsWith("'") && token.endsWith("'")) {
            return token.slice(1, -1).replace(/''/g, "'")
        }
        return token
    })
}

function validateInElement(category: RowFilterColumnCategory, element: string): string | null {
    switch (category) {
        case 'unknown':
            return 'This column type is not supported for filtering'
        case 'string':
            return null
        case 'integer':
            return /^[+-]?\d+$/.test(element) ? null : `"${element}" is not a whole number`
        case 'numeric':
            return element !== '' && Number.isFinite(Number(element)) ? null : `"${element}" is not a number`
        case 'boolean':
            return element === 'true' || element === 'false' ? null : `"${element}" must be true or false`
        case 'date':
            return ISO_DATE.test(element) && !Number.isNaN(Date.parse(element))
                ? null
                : `"${element}" is not a date (YYYY-MM-DD)`
        case 'timestamp':
            return ISO_DATETIME.test(element) && !Number.isNaN(Date.parse(element))
                ? null
                : `"${element}" is not a date or timestamp`
    }
}

/** Validate an `IN` / `NOT IN` value (comma-separated) against the column type. Error string, or `null`. */
export function validateInListValue(
    category: RowFilterColumnCategory,
    value: string | number | boolean
): string | null {
    if (typeof value !== 'string') {
        return 'Enter a comma-separated list'
    }
    let elements: string[]
    try {
        elements = parseInList(value)
    } catch {
        return 'Unterminated quote in list'
    }
    if (elements.length === 0) {
        return 'Enter at least one value'
    }
    for (const element of elements) {
        if (element === '') {
            return 'The list has an empty value'
        }
        const error = validateInElement(category, element)
        if (error) {
            return error
        }
    }
    return null
}

export interface RowFilterColumnOption {
    name: string
    data_type?: string
    is_nullable?: boolean
    operators?: readonly string[]
}

/**
 * Columns selectable in `RowFilterEditor` for a schema.
 *
 * - `pushdownColumns == null` (full pushdown) or `[]` (pipeline fallback): uses observed `availableColumns`.
 * - Non-empty `pushdownColumns` before first sync (`availableColumns` empty): exposes only the declared
 *   pushdown columns with their restricted operators.
 * - Non-empty `pushdownColumns` after first sync: unions pushdown columns (preserving their `data_type`
 *   and unlocking all operators via pipeline fallback) with every observed column.
 */
export function buildRowFilterColumns(
    availableColumns: readonly RowFilterColumnOption[],
    pushdownColumns: readonly RowFilterColumnApi[] | null | undefined
): RowFilterColumnOption[] {
    if (!pushdownColumns || pushdownColumns.length === 0) {
        return [...availableColumns]
    }
    if (availableColumns.length === 0) {
        return pushdownColumns.map((column) => ({
            name: column.name,
            data_type: column.data_type,
            operators: column.operators,
        }))
    }
    const pushdownNames = new Set(pushdownColumns.map((column) => column.name))
    const merged: RowFilterColumnOption[] = pushdownColumns.map((column) => ({
        name: column.name,
        data_type: column.data_type,
    }))
    for (const column of availableColumns) {
        if (!pushdownNames.has(column.name)) {
            merged.push(column)
        }
    }
    return merged
}

export function isRowFilterPushedDown(
    filter: RowFilter,
    pushdownColumns: readonly RowFilterColumnApi[] | null | undefined
): boolean {
    if (pushdownColumns == null) {
        return true
    }
    return pushdownColumns.some((column) => column.name === filter.column && column.operators.includes(filter.operator))
}

export function hasPipelineRowFilters(
    filters: readonly RowFilter[] | null | undefined,
    pushdownColumns: readonly RowFilterColumnApi[] | null | undefined
): boolean {
    if (pushdownColumns == null) {
        return false
    }
    return (filters ?? []).some((filter) => !isRowFilterPushedDown(filter, pushdownColumns))
}

export interface RowFilterValidationContext {
    availableColumns: readonly RowFilterColumnOption[]
}

/** Validate every filter. Returns a per-index error map (empty when all valid). */
export function validateRowFilters(
    filters: RowFilter[],
    { availableColumns }: RowFilterValidationContext
): Record<number, string> {
    const columnByName = new Map(availableColumns.map((c) => [c.name, c]))
    const errors: Record<number, string> = {}
    filters.forEach((filter, index) => {
        if (!filter.column) {
            errors[index] = 'Pick a column'
            return
        }
        const column = columnByName.get(filter.column)
        if (!column) {
            errors[index] = `Unknown column "${filter.column}"`
            return
        }
        if (!ROW_FILTER_OPERATORS.includes(filter.operator)) {
            errors[index] = 'Pick an operator'
            return
        }
        if (column.operators && !column.operators.includes(filter.operator)) {
            errors[index] = `Operator "${filter.operator}" is not supported for "${filter.column}"`
            return
        }
        const category = classifyColumnType(column.data_type)
        const valueError = isMultiValueOperator(filter.operator)
            ? validateInListValue(category, filter.value)
            : validateRowFilterValue(category, filter.value)
        if (valueError) {
            errors[index] = valueError
        }
    })
    return errors
}
