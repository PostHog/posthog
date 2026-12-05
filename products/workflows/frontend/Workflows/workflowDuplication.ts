import type { HogFlow } from './hogflows/types'

export function prepareWorkflowDuplicate(workflow: HogFlow): Partial<HogFlow> {
    const duplicate: Partial<HogFlow> & { origin_product?: unknown } = {
        ...workflow,
        name: `${workflow.name} (copy)`,
        status: 'draft',
    }

    delete duplicate.id
    delete duplicate.team_id
    delete duplicate.created_at
    delete duplicate.updated_at
    delete duplicate.origin_product

    return duplicate
}

export function holdsMaskedSecret(value: unknown): boolean {
    if (Array.isArray(value)) {
        return value.some(holdsMaskedSecret)
    }
    if (!value || typeof value !== 'object') {
        return false
    }
    const record = value as Record<string, unknown>
    if (record.secret === true && Object.keys(record).every((key) => key === 'secret' || key === 'value')) {
        return true
    }
    return Object.values(record).some(holdsMaskedSecret)
}
