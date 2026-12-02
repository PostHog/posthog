import type {
    ResourceReferenceApi,
    ResourceReferenceTypeEnumApi,
} from 'products/event_definitions/frontend/generated/api.schemas'

/** The most rows the action and event references endpoints return. A response this long may leave matches out. */
export const RESOURCE_REFERENCE_CAP = 50

export const RESOURCE_REFERENCE_TYPE_LABELS: Record<ResourceReferenceTypeEnumApi, string> = {
    insight: 'Insight',
    experiment: 'Experiment',
    shared_metric: 'Shared metric',
    action: 'Action',
    cohort: 'Cohort',
    hog_function: 'Destination',
    workflow: 'Workflow',
    survey: 'Survey',
}

/** The references a table lists: every type but destinations, which the page's own destinations section lists, and only those whose name or type matches the search. */
export function resourceReferenceRows(references: ResourceReferenceApi[], search: string): ResourceReferenceApi[] {
    const term = search.trim().toLowerCase()
    return references.filter(
        (ref) =>
            ref.type !== 'hog_function' &&
            (!term ||
                ref.name.toLowerCase().includes(term) ||
                RESOURCE_REFERENCE_TYPE_LABELS[ref.type].toLowerCase().includes(term))
    )
}
