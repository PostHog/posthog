import { Counter, Histogram } from 'prom-client'

export const personResolveKeysPerCallHistogram = new Histogram({
    name: 'person_resolve_keys_per_call',
    help: 'Distinct ids sent in one distinct-id-to-person resolve call, by persons backend and call site, before transport retries',
    labelNames: ['backend', 'site'],
    buckets: [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, Infinity],
})

export const personProfileUpdateOutcomeCounter = new Counter({
    name: 'person_profile_update_outcome_total',
    help: 'Outcome of person profile update operations at event level',
    labelNames: ['outcome'], // outcome: changed, ignored, no_change, unsupported
})

export const personProfileIgnoredPropertiesCounter = new Counter({
    name: 'person_profile_ignored_properties_total',
    help: 'Count of specific properties that were ignored during person profile updates at event level',
    labelNames: ['property'],
})

export const personCreateConflictResolvedCounter = new Counter({
    name: 'person_create_conflict_resolved_total',
    help: 'Person creations that lost the (team_id, uuid) key, by how the conflict was resolved',
    // uuid: resolved to the row already holding the uuid, after recovery by distinct ID found nothing
    // none: the holder was gone by the time we looked, so the create failed
    labelNames: ['resolved_by'],
})
