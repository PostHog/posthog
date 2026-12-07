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
        const schemaTypes = HogFlowActionSchema.options.map((option) => option.shape.type.value)
        const fixtureTypes = cases.filter((c) => c.group === 'canonical_action').map((c) => c.action.type)

        expect(new Set(fixtureTypes)).toEqual(new Set(schemaTypes.filter((t) => t !== 'trigger')))
    })

    it('has one canonical trigger case for every trigger type the schema knows', () => {
        const schemaTypes = HogFlowTriggerSchema.options.map((option) => option.shape.type.value)
        const fixtureTypes = cases.filter((c) => c.group === 'canonical_trigger').map((c) => c.action.config.type)

        expect(new Set(fixtureTypes)).toEqual(new Set(schemaTypes))
    })
})
