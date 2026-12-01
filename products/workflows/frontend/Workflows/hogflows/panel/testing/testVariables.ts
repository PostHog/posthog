import { deepEqual as equal } from 'fast-equals'

export function parseTestVariables(value: string = '{}'): Record<string, any> {
    const variables: unknown = JSON.parse(value.trim() || '{}')
    if (!variables || typeof variables !== 'object' || Array.isArray(variables)) {
        throw new Error('Enter variables as a JSON object')
    }
    return variables as Record<string, any>
}

export function testVariablesError(value: string = '{}'): string | undefined {
    try {
        parseTestVariables(value)
    } catch {
        return 'Enter variables as a JSON object, for example {"name": "Alex"}'
    }
}

export function testGlobalsError(value: string): string | undefined {
    try {
        const globals: unknown = JSON.parse(value)
        if (!globals || typeof globals !== 'object' || Array.isArray(globals)) {
            return 'Enter globals as a JSON object'
        }
    } catch {
        return 'Invalid JSON'
    }
}

export function withoutUnchangedOverrides<T extends { variables?: Record<string, any> }>(
    result: T,
    overrides: Record<string, any>
): T {
    if (!result.variables) {
        return result
    }
    const variables = Object.fromEntries(
        Object.entries(result.variables).filter(([key, value]) => !(key in overrides) || !equal(value, overrides[key]))
    )
    return { ...result, variables }
}
