import z from 'zod'

import servedSkillsJson from '@/generated/served-skills.json'
import { POSTHOG_AI_CONSUMER, SLACK_CONSUMER } from '@/lib/client-detection'
import type { EvaluatedFlags } from '@/lib/posthog/flags'

import type { SkillHeader } from './skill-catalog'

// The one audience that `learn` and the CLI serve. A scout run reads its skill from the project's skill
// store, and an internal skill is for PostHog's own jobs, so neither is served.
const SERVED_AUDIENCE = 'customer'

// The PostHog-run agents that read skills through `learn`. Other PostHog consumers read an installed copy.
const SkillConsumerSchema = z.enum([SLACK_CONSUMER, POSTHOG_AI_CONSUMER])

const ServedSkillSchema = z.strictObject({
    // The generated file carries each product skill's audience. A skill with any other audience must not be in it.
    audience: z.literal(SERVED_AUDIENCE).optional(),
    feature_flag: z.string().min(1).optional(),
    consumers: z.array(SkillConsumerSchema).min(1).optional(),
})

// Strict, so a misspelled key fails the load instead of serving a gated skill to everyone.
const ServedSkillsSchema = z.strictObject({
    skills: z.record(z.string(), ServedSkillSchema),
})

export type ServedSkills = ReadonlyMap<string, z.infer<typeof ServedSkillSchema>>

export interface SkillCaller {
    featureFlags?: EvaluatedFlags | undefined
    consumer?: string | undefined
}

export function parseServedSkills(json: unknown): ServedSkills {
    return new Map(Object.entries(ServedSkillsSchema.parse(json).skills))
}

// The product skills, from the file generated from their headers.
export const PRODUCT_SERVED_SKILLS = parseServedSkills(servedSkillsJson)

// Context-mill skills live in another repo, so no generated file lists them. Each one says in its
// own header who it is for, and a skill whose header does not say `customer` is not served.
export function servedSkillsFromHeaders(headers: Iterable<SkillHeader>): ServedSkills {
    const served = new Map<string, z.infer<typeof ServedSkillSchema>>()
    for (const { name, audience, featureFlag, consumers } of headers) {
        // Context-mill has no way to name a consumer, so a header that does is not one this server can honor.
        if (audience === SERVED_AUDIENCE && consumers === undefined) {
            served.set(name, { audience: SERVED_AUDIENCE, ...(featureFlag ? { feature_flag: featureFlag } : {}) })
        }
    }
    return served
}

export function getServedSkillFeatureFlags(served: ServedSkills = PRODUCT_SERVED_SKILLS): string[] {
    return [...new Set([...served.values()].flatMap(({ feature_flag }) => (feature_flag ? [feature_flag] : [])))]
}

// The CLI reads this from the bundle it downloads, not from a list built into its binary, so a newly
// published skill is served without an upgrade. A skill behind a feature flag is served only when the
// CLI's flags turn it on, as on the server. The CLI names no consumer, so it leaves out a skill limited to one.
export function isHeaderServedToCli(header: SkillHeader, featureFlags: EvaluatedFlags = {}): boolean {
    return (
        header.audience === SERVED_AUDIENCE &&
        header.consumers === undefined &&
        (header.featureFlag === undefined || featureFlags[header.featureFlag] === true)
    )
}

export function isSkillServed(
    name: string,
    caller: SkillCaller = {},
    served: ServedSkills = PRODUCT_SERVED_SKILLS
): boolean {
    const entry = served.get(name)
    if (!entry) {
        return false
    }
    if (entry.feature_flag !== undefined && caller.featureFlags?.[entry.feature_flag] !== true) {
        return false
    }
    return entry.consumers === undefined || entry.consumers.some((consumer) => consumer === caller.consumer)
}
