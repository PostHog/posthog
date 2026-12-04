import type { GuidanceCall } from '../../../../services/mcp/src/hono/guidance/engine'
import type { GuidanceRule } from '../../../../services/mcp/src/hono/guidance/rule-schema'
import { areaFlag } from '../messagingPlacements'

function createsStaticCohort({ args }: GuidanceCall): boolean {
    return (args?.is_static ?? args?.isStatic) === true
}

const rules: GuidanceRule[] = [
    {
        id: 'cohorts-create-messaging',
        flag: areaFlag('mcp'),
        trigger: { tool: 'cohorts-create', outcome: 'success', presets: ['user'] },
        threshold: 1,
        maxPerSession: 1,
        oncePerUserDays: 30,
        suppressIfCalled: ['broadcasts-create', 'workflows-create'],
        requiresTool: ['broadcasts-create'],
        condition: ({ call }) => createsStaticCohort(call),
        experiment: {
            placement: 'mcp.after_cohorts_create',
            text: ({ attemptId }) =>
                'This static cohort can be the audience of a broadcast in broadcasts-create, ' +
                'through a batch trigger on the cohort. ' +
                `A broadcast for this cohort takes entry_attempt_id: "${attemptId}". ` +
                'The user reviews and launches a broadcast in the broadcast editor.',
        },
    },
]

export default rules
