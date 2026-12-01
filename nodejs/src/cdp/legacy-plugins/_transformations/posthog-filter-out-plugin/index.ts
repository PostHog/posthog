import { parseJSON } from '~/common/utils/json-parse'
import { createTrackedRE2 } from '~/common/utils/tracked-re2'
import { Meta, PluginAttachment, PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

export interface Filter {
    property: string
    type: 'string' | 'number' | 'boolean'
    operator: string
    value: string | number | boolean
}

export type PluginMeta = Meta<{
    config: {
        eventsToDrop?: string
        keepUndefinedProperties?: 'Yes' | 'No'
    }
    global: {
        filters: Filter[][] | Filter[]
        eventsToDrop: string[]
        keepUndefinedProperties?: boolean
    }
    attachments: {
        filters?: PluginAttachment
    }
}>

const safeRegexTest = (value: any, pattern: any): boolean => {
    try {
        return createTrackedRE2(pattern, undefined, 'filter-out:regex').test(value)
    } catch {
        return false
    }
}

const operations: Record<Filter['type'], Record<string, (a: any, b: any) => boolean>> = {
    string: {
        is: (a, b) => a === b,
        is_not: (a, b) => a !== b,
        contains: (a, b) => a.includes(b),
        not_contains: (a, b) => !a.includes(b),
        regex: (a, b) => safeRegexTest(a, b),
        not_regex: (a, b) => !safeRegexTest(a, b),
    },
    number: {
        gt: (a, b) => a > b,
        lt: (a, b) => a < b,
        gte: (a, b) => a >= b,
        lte: (a, b) => a <= b,
        eq: (a, b) => a === b,
        neq: (a, b) => a !== b,
    },
    boolean: {
        is: (a, b) => a === b,
        is_not: (a, b) => a !== b,
    },
}

export function setupPlugin({ global, config }: LegacyTransformationPluginMeta) {
    if (config.filters) {
        try {
            const filters = typeof config.filters === 'string' ? parseJSON(config.filters) : config.filters
            const filterGroups = parseFiltersAndMigrate(filters)
            if (!filterGroups) {
                throw new Error('No filters found')
            }

            for (const filters of filterGroups) {
                for (const filter of filters) {
                    if (!operations[filter.type][filter.operator]) {
                        throw new Error(
                            `Invalid operator "${filter.operator}" for type "${filter.type}" in filter for "${filter.property}"`
                        )
                    }
                }
            }
            global.filters = filterGroups
        } catch (err) {
            throw new Error('Could not parse filters attachment: ' + err.message)
        }
    } else {
        global.filters = []
    }
    global.eventsToDrop = config?.eventsToDrop?.split(',')?.map((event: string) => event.trim()) || []

    global.keepUndefinedProperties = config.keepUndefinedProperties === 'Yes'
}

export function processEvent(event: PluginEvent, meta: LegacyTransformationPluginMeta): PluginEvent | undefined {
    if (!event.properties) {
        return event
    }
    const { eventsToDrop, keepUndefinedProperties } = meta.global
    const filters = parseFiltersAndMigrate(meta.global.filters)

    if (eventsToDrop.some((e: any) => event.event === e)) {
        return undefined
    }

    const keepEvent = filters.some((filterGroup) =>
        filterGroup.every((filter) => {
            const value = event.properties?.[filter.property]
            if (value === undefined) {
                return keepUndefinedProperties
            }

            const operation = operations[filter.type][filter.operator]
            if (!operation) {
                throw new Error(`Invalid operator ${filter.operator}`)
            }

            return operation(value, filter.value)
        })
    )

    return keepEvent ? event : undefined
}

const parseFiltersAndMigrate = (filters: Filter[][] | Filter[]): Filter[][] => {
    if (!Array.isArray(filters)) {
        throw new Error('No filters found')
    }

    if (filters.length === 0 || !Array.isArray(filters[0])) {
        return [filters as Filter[]]
    }
    return filters as Filter[][]
}
