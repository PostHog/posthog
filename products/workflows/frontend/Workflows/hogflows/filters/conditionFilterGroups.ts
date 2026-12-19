import { AnyPropertyFilter, FilterLogicalOperator } from '~/types'

import { HogFlow } from '../types'

export type ConditionFilterGroup = { type: FilterLogicalOperator; values: AnyPropertyFilter[] }

/** A branch condition as the editor shows it and the API stores a grouped one: groups of filters joined by AND or OR. */
export type ConditionFilterGroups = { type: FilterLogicalOperator; values: ConditionFilterGroup[] }

export function isConditionFilterGroups(value: unknown): value is ConditionFilterGroups {
    return (
        typeof value === 'object' &&
        value !== null &&
        Array.isArray((value as ConditionFilterGroups).values) &&
        Object.values(FilterLogicalOperator).includes((value as ConditionFilterGroups).type)
    )
}

/** Reads a condition's stored `filters.properties`. A flat list, or no filters, is one AND group. */
export function toConditionFilterGroups(
    properties: AnyPropertyFilter[] | ConditionFilterGroups | null | undefined
): ConditionFilterGroups {
    if (isConditionFilterGroups(properties)) {
        return properties
    }
    return { type: FilterLogicalOperator.And, values: [{ type: FilterLogicalOperator.And, values: properties ?? [] }] }
}

/** One AND group is stored as a flat list, the shape every condition had before groups existed. */
export function fromConditionFilterGroups(groups: ConditionFilterGroups): AnyPropertyFilter[] | ConditionFilterGroups {
    if (groups.values.length === 1 && groups.values[0].type === FilterLogicalOperator.And) {
        return groups.values[0].values
    }
    return groups
}

// A condition reads the event that started the run. Without a fixed set of stored trigger events,
// returns nothing so the property list stays unscoped.
export function conditionTriggerEventNames(trigger: HogFlow['trigger'] | null | undefined): string[] {
    if (trigger?.type !== 'event') {
        return []
    }
    // Drafts saved over the API can store an event trigger without filters.
    const events = trigger.filters?.events ?? []
    const actions = trigger.filters?.actions ?? []
    if (actions.length > 0 || events.length === 0 || events.some((event) => !event?.id)) {
        return []
    }
    return events.map((event) => String(event.id))
}
