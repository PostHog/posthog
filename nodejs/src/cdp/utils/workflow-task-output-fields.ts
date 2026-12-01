import { HogFlow, HogFlowAction } from '../schema/hogflow'

const OUTPUT_FIELD_PATH = /^output\.([A-Za-z_][A-Za-z0-9_]*)$/

export type WorkflowTaskOutputFieldType = 'string' | 'number' | 'boolean' | 'json'
const FIELD_TYPES: ReadonlySet<string> = new Set<WorkflowTaskOutputFieldType>(['string', 'number', 'boolean', 'json'])

export type WorkflowTaskOutputRequest = {
    output_fields: Record<string, WorkflowTaskOutputFieldType>
    output_field_descriptions?: Record<string, string>
}

export const buildWorkflowTaskOutputFields = (
    outputVariable: HogFlowAction['output_variable'],
    variables: HogFlow['variables']
): WorkflowTaskOutputRequest | null => {
    const mappings = Array.isArray(outputVariable) ? outputVariable : outputVariable ? [outputVariable] : []
    const variablesByKey = new Map((variables ?? []).map((variable) => [variable.key, variable]))
    const fields: Record<string, WorkflowTaskOutputFieldType> = {}
    const descriptions: Record<string, string> = {}

    for (const mapping of mappings) {
        const field = mapping.key ? OUTPUT_FIELD_PATH.exec(mapping.result_path ?? '')?.[1] : undefined
        if (!field) {
            continue
        }
        const variable = variablesByKey.get(mapping.key)
        fields[field] =
            variable?.type && FIELD_TYPES.has(variable.type) ? (variable.type as WorkflowTaskOutputFieldType) : 'string'
        if (variable?.description) {
            descriptions[field] = variable.description
        } else {
            delete descriptions[field]
        }
    }

    if (Object.keys(fields).length === 0) {
        return null
    }
    return Object.keys(descriptions).length > 0
        ? { output_fields: fields, output_field_descriptions: descriptions }
        : { output_fields: fields }
}
