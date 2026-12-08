import { z } from 'zod'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { AppliedFilter } from '../filtersContext'
import type { FilterSpec } from '../filterSpec'

export const VARIABLE_FILTER_TYPE = 'variable'

/**
 * Where a variable's options come from: a fixed list (`custom`, `interval`), typed text (`textbox`), or a query the
 * host runs (`query`). The host decides what a `query` means, such as PromQL `label_values(...)` or a HogQL `SELECT`.
 */
export const VARIABLE_SOURCES = ['custom', 'textbox', 'interval', 'query'] as const
export type VariableSource = (typeof VARIABLE_SOURCES)[number]

/** Letters, digits and underscores, so every query language can refer to it, as `$name` or `{variables.name}`. */
export const VARIABLE_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/

/** Why a name can't be used, or undefined when it can. A name starting `__` belongs to the runner, such as `$__interval`. */
export function variableNameProblem(name: string, others: SavedFilter[]): string | undefined {
    if (!VARIABLE_NAME.test(name)) {
        return 'Use letters, digits and underscores, starting with a letter'
    }
    if (name.startsWith('__')) {
        return 'Names starting with two underscores are reserved'
    }
    const taken = others.some(
        (other) =>
            other.type === VARIABLE_FILTER_TYPE && (other.config as { name?: unknown } | undefined)?.name === name
    )
    return taken ? `Another variable is already called ${name}` : undefined
}

/** Whether a query's text refers to the variable: `$name`, `${name}`, `[[name]]` or `{variables.name}`, never a longer name. */
export function refersTo(queryText: string, name: string): boolean {
    // A saved config isn't parsed before it gets here, so a bad name must not reach the RegExp.
    if (!VARIABLE_NAME.test(name)) {
        return false
    }
    return new RegExp(`(\\$\\{?|\\[\\[|\\{\\s*variables\\.)${name}(?![A-Za-z0-9_])`).test(queryText)
}

/** How SQL binds a pick. A pick is text, so without one `10` reaches a SQL variable as a string. */
export const VARIABLE_VALUE_TYPES = ['number', 'boolean'] as const
export type VariableValueType = (typeof VARIABLE_VALUE_TYPES)[number]

/** The picked values, or All. All stands for every option, and the runner decides how a query matches it. */
export type VariableFilterValue = { values: string[]; all?: boolean }

export const variableValueSchema: z.ZodType<VariableFilterValue> = z.strictObject({
    values: z.array(z.string()),
    all: z.boolean().optional(),
})

export const variableConfigSchema = z.strictObject({
    name: z.string().regex(VARIABLE_NAME),
    source: z.enum(VARIABLE_SOURCES),
    options: z.array(z.string()).optional(),
    query: z.string().optional(),
    multi: z.boolean().optional(),
    includeAll: z.boolean().optional(),
    valueType: z.enum(VARIABLE_VALUE_TYPES).optional(),
    /** What All stands for in a query that can match a pattern, such as Grafana's custom all value `prod-.*`. */
    allValue: z.string().optional(),
    /** The value until a viewer picks one, so queries that refer to the variable run from the start. */
    default: variableValueSchema.optional(),
})

/**
 * A named value that queries refer to, such as `$service` in PromQL or `{variables.service}` in HogQL. The dashboard
 * saves its definition. Each viewer picks a value, like any other filter.
 */
export type VariableFilterConfig = z.infer<typeof variableConfigSchema>

/** Clearing stores an empty pick when there's a default, so the default doesn't come back. */
export function clearedVariableValue(config: VariableFilterConfig): VariableFilterValue | undefined {
    return config.default ? { values: [] } : undefined
}

/** The filters without the variables a query never names, so picking one doesn't re-run or re-key charts that don't use it. */
export function withoutUnusedVariables(filters: AppliedFilter[], queryText: string): AppliedFilter[] {
    return filters.filter(
        (filter) =>
            filter.type !== VARIABLE_FILTER_TYPE || refersTo(queryText, (filter.config as VariableFilterConfig).name)
    )
}

export function variableFilterSpec(): FilterSpec<VariableFilterConfig> {
    return {
        type: VARIABLE_FILTER_TYPE,
        addFilterOptions: [],
        input: true,
        pickerLabel: 'Variable',
        configSchema: variableConfigSchema,
        valueSchema: variableValueSchema,
        fieldOf: (config) => config.name,
        defaultValue: (config) => config.default,
        clearedValue: clearedVariableValue,
    }
}

/** A picked variable as a runner sends it. `multi` keeps one pick a list, so SQL such as `has(...)` still gets an array. */
export type AppliedVariable = VariableFilterValue & {
    multi?: true
    allValue?: string
    valueType?: VariableValueType
}

/** The picked variables by name, the shape a runner sends with each query. */
export function appliedVariables(
    filters: AppliedFilter[],
    /** Keeps only the variables this query text names, so picking one doesn't re-run charts that never use it. */
    queryText?: string
): Record<string, AppliedVariable> | undefined {
    const picked = filters
        .filter(
            (filter): filter is AppliedFilter<VariableFilterConfig, VariableFilterValue> =>
                filter.type === VARIABLE_FILTER_TYPE
        )
        .filter(({ config }) => queryText === undefined || refersTo(queryText, config.name))
        // An empty pick means the viewer cleared it, so the query runs as if the variable had no value.
        .filter(({ value }) => value.all || value.values.length > 0)
    // All over a fixed list sends the list, so a runner that can't match everything, such as SQL, gets every option.
    const withOptions = ({
        config,
        value,
    }: AppliedFilter<VariableFilterConfig, VariableFilterValue>): AppliedVariable => ({
        ...(value.all && config.options?.length ? { values: config.options, all: true } : value),
        ...(config.multi ? { multi: true } : {}),
        ...(config.valueType ? { valueType: config.valueType } : {}),
        ...(value.all && config.allValue !== undefined ? { allValue: config.allValue } : {}),
    })
    return picked.length > 0
        ? Object.fromEntries(picked.map((filter) => [filter.config.name, withOptions(filter)]))
        : undefined
}
