import type { HogFlowAction, HogFlowEdge, HogFlowTemplate } from '../hogflows/types'

const TRIGGER_LABELS: Record<string, string> = {
    event: 'Starts on an event',
    'internal-event': 'Starts on an event',
    webhook: 'Starts on a webhook',
    manual: 'Starts manually',
    schedule: 'Starts on a schedule',
    tracking_pixel: 'Starts on a tracking pixel',
    batch: 'Starts for an audience',
    'data-warehouse-table': 'Starts on warehouse data',
    'data-warehouse-view': 'Starts on warehouse data',
}

const SCOPE_LABELS: Record<string, string> = {
    organization: 'Organization',
    team: 'Team',
}

type TriggerAction = Extract<HogFlowAction, { type: 'trigger' }>

export interface TemplateTrigger {
    type: string
    label: string
}

export function getTemplateTrigger(template: Pick<HogFlowTemplate, 'trigger' | 'actions'>): TemplateTrigger | null {
    const triggerAction = template.actions?.find((action): action is TriggerAction => action.type === 'trigger')
    const type = triggerAction?.config.type ?? template.trigger?.type
    if (!type) {
        return null
    }
    return { type, label: TRIGGER_LABELS[type] ?? 'Starts on a trigger' }
}

export function getTemplateScopeLabel(scope: HogFlowTemplate['scope']): string | null {
    return scope ? (SCOPE_LABELS[scope] ?? null) : null
}

const AI_STEP_TEMPLATE_IDS = new Set([
    'template-posthog-create-task',
    'template-posthog-run-scout',
    'template-posthog-replay-vision',
])

const AI_TAG = 'ai'

export function isAiTemplate(template: Pick<HogFlowTemplate, 'actions' | 'tags'>): boolean {
    if (template.tags?.some((tag) => tag.toLowerCase() === AI_TAG)) {
        return true
    }
    return (template.actions ?? []).some(
        (action) => 'template_id' in action.config && AI_STEP_TEMPLATE_IDS.has(action.config.template_id)
    )
}

function compareEdges(a: HogFlowEdge, b: HogFlowEdge): number {
    if (a.type !== b.type) {
        return a.type === 'branch' ? -1 : 1
    }
    return (a.index ?? 0) - (b.index ?? 0)
}

function getSortedEdgesByFrom(edges: HogFlowEdge[]): Map<string, HogFlowEdge[]> {
    const byFrom = new Map<string, HogFlowEdge[]>()
    for (const edge of edges) {
        const group = byFrom.get(edge.from) ?? []
        group.push(edge)
        byFrom.set(edge.from, group)
    }
    for (const group of byFrom.values()) {
        group.sort(compareEdges)
    }
    return byFrom
}

export function getOrderedActions(actions: HogFlowAction[], edges: HogFlowEdge[] | undefined): HogFlowAction[] {
    const trigger = actions.find((action) => action.type === 'trigger')
    if (!trigger) {
        return actions
    }

    const actionsById = new Map(actions.map((action) => [action.id, action]))
    const edgesByFrom = getSortedEdgesByFrom(edges ?? [])

    const reached: string[] = []
    const visited = new Set<string>([trigger.id])
    const queue: string[] = [trigger.id]
    for (let cursor = 0; cursor < queue.length; cursor++) {
        const id = queue[cursor]
        reached.push(id)
        for (const edge of edgesByFrom.get(id) ?? []) {
            if (!visited.has(edge.to)) {
                visited.add(edge.to)
                queue.push(edge.to)
            }
        }
    }

    const ordered = reached.map((id) => actionsById.get(id)).filter((action) => !!action)
    return [...ordered, ...actions.filter((action) => !visited.has(action.id))]
}
