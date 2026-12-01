import { readFileSync } from 'fs'
import { join } from 'path'

import { parseJSON } from '~/common/utils/json-parse'

import {
    FILTER_GLOBALS_RELATIVE_PATH,
    FilterRuntime,
    describeFilterRuntime,
    renderFilterGlobalsFile,
    runtimeContractHash,
} from './filter-runtime'
import { execHog } from './hog-exec'

describe('filter-runtime', () => {
    const committed = (): string => readFileSync(join(__dirname, '../../../..', FILTER_GLOBALS_RELATIVE_PATH), 'utf8')

    it('matches the committed file Django reads, byte for byte', () => {
        const expected = renderFilterGlobalsFile(describeFilterRuntime())
        const actual = committed()
        if (actual !== expected) {
            throw new Error(
                `${FILTER_GLOBALS_RELATIVE_PATH} differs from the generator's output. Run: pnpm --filter=@posthog/nodejs run build:filter-globals\n` +
                    JSON.stringify({ expected: parseJSON(expected), actual: parseJSON(actual) }, null, 2)
            )
        }
        expect(actual).toBe(expected)
    })

    it('hashes the contract, not the file', () => {
        const runtime = describeFilterRuntime()
        const hash = runtimeContractHash(runtime)
        expect(hash).toMatch(/^[0-9a-f]{16}$/)
        expect(parseJSON(committed()).contract).toBe(hash)

        const reparsed = parseJSON(renderFilterGlobalsFile(runtime)) as FilterRuntime
        expect(runtimeContractHash(reparsed)).toBe(hash)

        const reordered: FilterRuntime = {
            ...runtime,
            functions: Object.fromEntries(Object.entries(runtime.functions).reverse()),
        }
        expect(runtimeContractHash(reordered)).toBe(hash)

        const narrowed: FilterRuntime = { ...runtime, functions: { ...runtime.functions, lower: [1, 0] } }
        expect(runtimeContractHash(narrowed)).not.toBe(hash)
    })

    it('describes what a hog function is actually evaluated with', () => {
        const { roots, callables, functions, template_roots } = describeFilterRuntime()
        expect(roots).toEqual(expect.arrayContaining(['event', 'person', 'properties', 'group_0', '$group_4']))
        expect(roots).not.toContain('cohort_ids')
        expect(callables).toEqual(expect.arrayContaining(['lower', 'toString']))
        expect(callables).not.toContain('sleep')
        expect(callables).not.toContain('arrayMap')
        expect(functions).toEqual(expect.objectContaining({ lower: [1, 1], arrayMap: [2, 2], sortableSemver: [1, 1] }))
        expect(functions).not.toHaveProperty('sleep')
        expect(callables).not.toContain('print')
        expect(functions).not.toHaveProperty('print')
        expect(template_roots).toEqual(expect.arrayContaining(['event', 'person', 'inputs', 'variables', 'request']))
        expect(template_roots).not.toContain('distinct_id')
        expect(template_roots).not.toContain('properties')
    })

    it('agrees with what the VM does when asked', async () => {
        const asCallback = async (name: string): Promise<string> => {
            const bytecode = ['_H', 1, 32, name, 1, 1, 32, 'A', 43, 1, 2, 'arrayMap', 2]
            const { error, execResult } = await execHog(bytecode, { globals: {} })
            return String(error ?? execResult?.error ?? '')
        }
        for (const name of ['lower', 'toString']) {
            expect(await asCallback(name)).toBe('')
        }
        expect(await asCallback('definitelyNotAGlobal')).toContain('Global variable not found')
        expect(await asCallback('arrayMap')).toContain('Unsupported function call')

        const contractErrors = ['Global variable not found', 'Unsupported function call']
        const broken: string[] = []
        for (const name of describeFilterRuntime().callables) {
            const message = await asCallback(name)
            if (contractErrors.some((error) => message.includes(error))) {
                broken.push(`${name}: ${message}`)
            }
        }
        expect(broken).toEqual([])

        const calledDirectly = async (name: string): Promise<string> => {
            const { error, execResult } = await execHog(['_H', 1, 2, name, 0], { globals: {} })
            return String(error ?? execResult?.error ?? '')
        }
        const notCallable: string[] = []
        for (const name of Object.keys(describeFilterRuntime().functions)) {
            const message = await calledDirectly(name)
            if (contractErrors.some((error) => message.includes(error))) {
                notCallable.push(`${name}: ${message}`)
            }
        }
        expect(notCallable).toEqual([])
        expect(await calledDirectly('definitelyNotAFunction')).toContain('Unsupported function call')
    })
})
