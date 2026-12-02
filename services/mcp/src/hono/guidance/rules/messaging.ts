import { areaFlag } from 'products/workflows/mcp/messagingPlacements'

import type { GuidanceCall } from '../engine'
import type { GuidanceRule } from '../rule-schema'

const COHORTS_CREATE_FIELDS = new Set(['name', 'description', 'filters', 'query', 'is_static', 'cohort_type'])
const GROUP_TYPES = new Set(['AND', 'OR'])

function personPropertyLeafCount(node: unknown): number | null {
    if (typeof node !== 'object' || node === null || Array.isArray(node)) {
        return null
    }
    const { type, values } = node as { type?: unknown; values?: unknown }
    if (typeof type === 'string' && GROUP_TYPES.has(type) && Array.isArray(values)) {
        let count = 0
        for (const child of values) {
            const childCount = personPropertyLeafCount(child)
            if (childCount === null) {
                return null
            }
            count += childCount
        }
        return count
    }
    return type === 'person' ? 1 : null
}

function batchAudienceAccepts({ args }: GuidanceCall): boolean {
    if (!args || Object.keys(args).some((key) => !COHORTS_CREATE_FIELDS.has(key))) {
        return false
    }
    if (args.is_static === true) {
        return true
    }
    const filters = args.filters
    if (args.query !== undefined || typeof filters !== 'object' || filters === null) {
        return false
    }
    if (Object.keys(filters).some((key) => key !== 'properties')) {
        return false
    }
    return (personPropertyLeafCount((filters as { properties?: unknown }).properties) ?? 0) > 0
}

const rules: GuidanceRule[] = [
    {
        id: 'cohorts-create-messaging',
        flag: areaFlag('mcp'),
        trigger: { tool: 'cohorts-create', outcome: 'success', presets: ['user'] },
        threshold: 1,
        maxPerSession: 1,
        suppressIfCalled: ['broadcasts-create', 'workflows-create'],
        requiresTool: ['broadcasts-create'],
        condition: ({ call }) => batchAudienceAccepts(call),
        experiment: {
            placement: 'mcp.after_cohorts_create',
            text: ({ attemptId }) =>
                'You can offer the user an email to the people in the cohort this call returned. ' +
                'They review and launch it in the broadcast editor. ' +
                'If they want it, call broadcasts-create with a batch trigger on that cohort, ' +
                `and pass entry_attempt_id: "${attemptId}".`,
        },
    },
]

export default rules
