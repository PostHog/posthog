import { Histogram } from 'prom-client'

export const personResolveKeysPerCallHistogram = new Histogram({
    name: 'person_resolve_keys_per_call',
    help: 'Distinct ids sent in one distinct-id-to-person resolve call, by persons backend and call site, before transport retries',
    labelNames: ['backend', 'site'],
    buckets: [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, Infinity],
})
