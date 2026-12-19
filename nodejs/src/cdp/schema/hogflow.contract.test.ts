import { readFileSync } from 'fs'
import path from 'path'
import { z } from 'zod'

import { parseJSON } from '~/common/utils/json-parse'

import { HogFlowActionSchema } from './hogflow'

type Verdict = 'accept' | 'reject'

interface ContractCase {
    name: string
    group: string
    action: Record<string, any>
    expect: { node: Verdict }
    reject_paths?: { node?: string[] }
}

type JsonSchema = Record<string, any>

const FIXTURE = path.resolve(
    __dirname,
    '../../../../products/workflows/backend/test/crosslang/workflow_definitions.json'
)
const cases: ContractCase[] = parseJSON(readFileSync(FIXTURE, 'utf-8')).cases
const root = z.toJSONSchema(HogFlowActionSchema, { unrepresentable: 'any' }) as JsonSchema

const resolve = (node: JsonSchema = {}): JsonSchema =>
    node.$ref ? resolve(root.$defs?.[node.$ref.split('/').pop() as string]) : node

const variants = (node: JsonSchema): JsonSchema[] => {
    const resolved = resolve(node)
    const branches = [...(resolved.anyOf ?? []), ...(resolved.oneOf ?? []), ...(resolved.allOf ?? [])]
    return [...(resolved.properties?.type ? [resolved] : []), ...branches.flatMap(variants)]
}

const stringLiterals = (node: JsonSchema): string[] => {
    const resolved = resolve(node)
    if (resolved.const !== undefined) {
        return [resolved.const]
    }
    if (resolved.enum) {
        return resolved.enum
    }
    return [...(resolved.anyOf ?? []), ...(resolved.oneOf ?? []), ...(resolved.allOf ?? [])].flatMap(stringLiterals)
}

const typeOf = (variant: JsonSchema): string[] => {
    const values = stringLiterals(variant.properties.type)
    if (values.length === 0) {
        throw new Error(`Could not extract literal type discriminator: ${JSON.stringify(variant.properties.type)}`)
    }
    return values
}

const typeLiterals = (node: JsonSchema): Set<string> => new Set(variants(node).flatMap(typeOf))

const canonicalTypes = (group: string, pick: (c: ContractCase) => string): string[] =>
    cases.filter((c) => c.group === group).map(pick)

describe('HogFlowActionSchema, the Node TypeScript type source, against the shared workflow definitions', () => {
    it('gives every case a Node verdict and expects every canonical case to be accepted', () => {
        cases.forEach((c) => expect(['accept', 'reject']).toContain(c.expect.node))
        const canonical = cases.filter((c) => c.group.startsWith('canonical_'))
        expect(canonical.map((c) => [c.name, c.expect.node])).toEqual(canonical.map((c) => [c.name, 'accept']))
    })

    it.each(cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
        const result = HogFlowActionSchema.safeParse(c.action)
        const paths = result.success ? [] : [...new Set(result.error.issues.map((i) => i.path.join('.')))].sort()

        expect({ verdict: result.success ? 'accept' : 'reject', paths }).toEqual({
            verdict: c.expect.node,
            paths: [...(c.reject_paths?.node ?? [])].sort(),
        })
        if (result.success && typeof c.action.output_variable === 'string') {
            expect(result.data.output_variable).toEqual({ key: c.action.output_variable })
        }
    })

    it('has one canonical action case for every step type the type source knows', () => {
        const fixtureTypes = canonicalTypes('canonical_action', (c) => c.action.type)

        expect(fixtureTypes).toHaveLength(new Set(fixtureTypes).size)
        expect(new Set([...fixtureTypes, 'trigger'])).toEqual(typeLiterals(root))
    })

    it('has one canonical trigger case for every trigger type the type source knows', () => {
        const fixtureTypes = canonicalTypes('canonical_trigger', (c) => c.action.config.type)
        const triggers = variants(root).filter((v) => typeOf(v).includes('trigger'))

        expect(triggers).toHaveLength(1)
        expect(fixtureTypes).toHaveLength(new Set(fixtureTypes).size)
        expect(new Set(fixtureTypes)).toEqual(typeLiterals(triggers[0].properties.config))
    })
})
