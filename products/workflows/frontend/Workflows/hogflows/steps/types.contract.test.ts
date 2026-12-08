import { z } from 'zod'

import fixture from '../../../../backend/test/crosslang/workflow_definitions.json'
import { HogFlowActionSchema, HogFlowTriggerSchema } from './types'

type Verdict = 'accept' | 'reject'

interface ContractCase {
    name: string
    group: string
    action: Record<string, any>
    expect: { django: Verdict; node: Verdict; frontend: Verdict }
    reject_paths?: { django?: string[]; node?: string[]; frontend?: string[] }
}

const cases = fixture.cases as ContractCase[]

type JsonSchema = { $ref?: string; anyOf?: JsonSchema[]; oneOf?: JsonSchema[]; allOf?: JsonSchema[] } & Record<
    string,
    any
>

function typeLiterals(schema: z.ZodType): Set<string> {
    const root = z.toJSONSchema(schema, { unrepresentable: 'any' }) as JsonSchema
    const resolve = (node: JsonSchema): JsonSchema =>
        node.$ref ? resolve(root.$defs?.[node.$ref.split('/').pop() as string] ?? {}) : node
    const walk = (node: JsonSchema): string[] => {
        const resolved = resolve(node)
        const branches = [...(resolved.anyOf ?? []), ...(resolved.oneOf ?? []), ...(resolved.allOf ?? [])]
        const type = resolved.properties?.type
        const own = type ? (type.const !== undefined ? [type.const] : (type.enum ?? [])) : []
        return [...own, ...branches.flatMap(walk)]
    }
    return new Set(walk(root))
}

describe('HogFlowActionSchema against the shared workflow definitions', () => {
    it.each(cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
        const result = HogFlowActionSchema.safeParse(c.action)
        const paths = result.success ? [] : [...new Set(result.error.issues.map((i) => i.path.join('.')))].sort()

        expect({ verdict: result.success ? 'accept' : 'reject', paths }).toEqual({
            verdict: c.expect.frontend,
            paths: [...(c.reject_paths?.frontend ?? [])].sort(),
        })
    })

    it('has one canonical action case for every step type the schema knows', () => {
        const schemaTypes = typeLiterals(HogFlowActionSchema)
        schemaTypes.delete('trigger')
        const fixtureTypes = cases.filter((c) => c.group === 'canonical_action').map((c) => c.action.type)

        expect(fixtureTypes).toHaveLength(new Set(fixtureTypes).size)
        expect(new Set(fixtureTypes)).toEqual(schemaTypes)
    })

    it('has one canonical trigger case for every trigger type the schema knows', () => {
        const fixtureTypes = cases.filter((c) => c.group === 'canonical_trigger').map((c) => c.action.config.type)

        expect(fixtureTypes).toHaveLength(new Set(fixtureTypes).size)
        expect(new Set(fixtureTypes)).toEqual(typeLiterals(HogFlowTriggerSchema))
    })
})
