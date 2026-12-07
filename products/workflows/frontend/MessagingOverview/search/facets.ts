import type { MessagingOverviewCreatorApi } from 'products/workflows/frontend/generated/api.schemas'

import { FacetDefinition, FacetValueOption, parseFacetQuery, serializeFacetQuery } from './facetQuery'

export type SavedViewTable = 'messages' | 'activity'

const MESSAGE_STATUS_VALUES: FacetValueOption[] = [
    { value: 'active', label: 'Active' },
    { value: 'draft', label: 'Draft' },
    { value: 'paused', label: 'Paused' },
    { value: 'scheduled', label: 'Scheduled' },
    { value: 'sending', label: 'Sending' },
    { value: 'sent', label: 'Sent' },
    { value: 'partially_sent', label: 'Partly sent' },
    { value: 'failed', label: 'Failed' },
]

/** The facets the messaging overview endpoint filters on. Tags and owners get their values from the loaded overview. */
export const MESSAGE_FACETS: readonly FacetDefinition[] = [
    {
        key: 'type',
        label: 'Type',
        aliases: ['kind'],
        negatable: true,
        strict: true,
        values: [
            { value: 'workflow', label: 'Workflow' },
            { value: 'broadcast', label: 'Broadcast' },
            { value: 'transactional', label: 'Transactional' },
        ],
    },
    {
        key: 'channel',
        label: 'Channel',
        negatable: true,
        strict: true,
        values: [
            { value: 'email', label: 'Email' },
            { value: 'push', label: 'Push' },
        ],
    },
    { key: 'status', label: 'Status', aliases: ['is'], negatable: true, strict: true, values: MESSAGE_STATUS_VALUES },
    { key: 'tag', label: 'Tag', aliases: ['tags'], negatable: true },
    { key: 'owner', label: 'Owner', aliases: ['by', 'author'], negatable: true },
]

/** The send log filters on one value per key and cannot exclude. */
export const ACTIVITY_FACETS: readonly FacetDefinition[] = [
    {
        key: 'status',
        label: 'Status',
        single: true,
        strict: true,
        values: [
            { value: 'queued', label: 'Queued' },
            { value: 'sent', label: 'Sent' },
            { value: 'delivered', label: 'Delivered' },
            { value: 'bounced', label: 'Bounced' },
            { value: 'complained', label: 'Marked as spam' },
            { value: 'failed', label: 'Failed' },
        ],
    },
    { key: 'message', label: 'Message', single: true },
    {
        key: 'clicked',
        label: 'Clicked',
        single: true,
        strict: true,
        values: [
            { value: 'yes', label: 'Yes' },
            { value: 'no', label: 'No' },
        ],
    },
]

export const FACETS_BY_TABLE: Record<SavedViewTable, readonly FacetDefinition[]> = {
    messages: MESSAGE_FACETS,
    activity: ACTIVITY_FACETS,
}

export function ownerName(owner: Pick<MessagingOverviewCreatorApi, 'first_name' | 'last_name' | 'email'>): string {
    return [owner.first_name, owner.last_name].filter(Boolean).join(' ').trim() || owner.email
}

/** Swaps an owner typed as an email or full name for the id of the one owner it names, so the search can go in a link. */
export function withResolvedOwners(query: string, owners: readonly MessagingOverviewCreatorApi[]): string {
    const parsed = parseFacetQuery(query, MESSAGE_FACETS)
    let changed = false
    const filters = parsed.filters.map((filter) => {
        if (filter.key !== 'owner') {
            return filter
        }
        const typed = filter.value.toLowerCase()
        const matches = owners.filter(
            (owner) => owner.email.toLowerCase() === typed || ownerName(owner).toLowerCase() === typed
        )
        if (matches.length !== 1 || matches[0].uuid === filter.value) {
            return filter
        }
        changed = true
        return { ...filter, value: matches[0].uuid }
    })
    return changed ? serializeFacetQuery({ filters, text: parsed.text }) : query
}

/** The message facets with the tags and owners the overview reports, so the bar suggests real values. */
export function messageFacetsWithValues(
    tags: readonly string[],
    owners: readonly MessagingOverviewCreatorApi[]
): FacetDefinition[] {
    return MESSAGE_FACETS.map((facet) =>
        facet.key === 'tag'
            ? { ...facet, values: tags.map((tag) => ({ value: tag, label: tag })) }
            : facet.key === 'owner'
              ? { ...facet, values: owners.map((owner) => ({ value: owner.uuid, label: ownerName(owner) })) }
              : facet
    )
}

/** Activity's message facet lists the messages the overview knows, by name. */
export function activityFacetsWithMessages(messages: readonly FacetValueOption[]): FacetDefinition[] {
    return ACTIVITY_FACETS.map((facet) => (facet.key === 'message' ? { ...facet, values: messages } : facet))
}
