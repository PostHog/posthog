import { readFileSync } from 'fs'
import { join } from 'path'

import { parseJSON } from '~/common/utils/json-parse'

import { compileHog } from '../templates/compiler'
import {
    HogBytecodeSignatureError,
    HogBytecodeSignatureMode,
    canonicalJson,
    hogBytecodeSignatureChecks,
    parseHogBytecodeSignatureMode,
    setHogBytecodeSignatureConfig,
    signBytecode,
    verifyBytecode,
} from './hog-bytecode-signature'
import { execHog } from './hog-exec'

// Django's tests check the same file, so both sides sign byte for byte alike.
const VECTORS = parseJSON(
    readFileSync(join(__dirname, '../../../../posthog/hogql/compiler/test/bytecode_signing_vectors.json'), 'utf8')
)

const KEY = 'current-key'
const OLD_KEY = 'previous-key'

async function checkCount(result: string, mode: HogBytecodeSignatureMode): Promise<number> {
    const metric = await hogBytecodeSignatureChecks.get()
    return metric.values.find((v) => v.labels.result === result && v.labels.mode === mode)?.value ?? 0
}

describe('hog bytecode signatures', () => {
    let bytecode: any[]

    beforeAll(async () => {
        bytecode = await compileHog(`return event.event == '$pageview'`)
    })

    beforeEach(() => {
        hogBytecodeSignatureChecks.reset()
        setHogBytecodeSignatureConfig({ mode: 'enforce', keys: [KEY] })
    })

    afterAll(() => {
        setHogBytecodeSignatureConfig({ mode: 'off', keys: [] })
    })

    it.each([
        [undefined, 'metric'],
        ['', 'metric'],
        ['metric', 'metric'],
        ['off', 'off'],
        [' Enforce ', 'enforce'],
    ])('reads the mode %p as %s', (raw, mode) => {
        expect(parseHogBytecodeSignatureMode(raw)).toBe(mode)
    })

    it.each(['enforced', 'on', 'true', '"enforce"'])('refuses the unknown mode %s', (raw) => {
        expect(() => parseHogBytecodeSignatureMode(raw)).toThrow('Invalid CDP_HOG_BYTECODE_SIGNATURE_MODE')
    })

    it.each<[string, any]>(VECTORS.cases.map((c: any) => [c.name, c]))('matches the Django signer: %s', (_name, c) => {
        expect(canonicalJson(c.bytecode)).toBe(c.canonical)
        expect(signBytecode(c.scope, c.bytecode, VECTORS.key)).toBe(c.signature)
    })

    it.each([
        ['valid', () => signBytecode(1, bytecode, KEY), 1, undefined],
        ['missing', () => undefined, 1, 'missing'],
        ['signed for another team', () => signBytecode(2, bytecode, KEY), 1, 'invalid'],
        ['signed with an unknown key', () => signBytecode(1, bytecode, 'other-key'), 1, 'invalid'],
        ['not a signature', () => 'forged', 1, 'malformed'],
        ['template signature used by a team', () => signBytecode('template', bytecode, KEY), 1, 'invalid'],
    ])('enforce refuses bytecode that is %s', (_name, signature, scope, refused) => {
        const error = verifyBytecode({ scope, bytecode, signature: signature(), source: 'hog_function' })

        expect(error?.result).toBe(refused)
    })

    it('refuses bytecode edited after signing', () => {
        const signature = signBytecode(1, bytecode, KEY)
        const edited = [...bytecode.slice(0, -1), 99]

        expect(verifyBytecode({ scope: 1, bytecode: edited, signature, source: 'hog_function' })?.result).toBe(
            'invalid'
        )
    })

    it('accepts a signature from a previous key during rotation, and not after', () => {
        const signature = signBytecode(1, bytecode, OLD_KEY)

        setHogBytecodeSignatureConfig({ mode: 'enforce', keys: `${KEY},${OLD_KEY}` })
        expect(verifyBytecode({ scope: 1, bytecode, signature, source: 'hog_function' })).toBeUndefined()

        setHogBytecodeSignatureConfig({ mode: 'enforce', keys: [KEY] })
        expect(verifyBytecode({ scope: 1, bytecode, signature, source: 'hog_function' })?.result).toBe('invalid')
    })

    it('accepts one program of a signed input tree only when the tree holds it', () => {
        const signed = { url: bytecode, headers: { auth: bytecode } }
        const signature = signBytecode(1, signed, KEY)
        const input = { scope: 1, signed, signature, source: 'hog_function_inputs' } as const

        expect(verifyBytecode({ ...input, bytecode: signed.headers.auth })).toBeUndefined()
        expect(verifyBytecode({ ...input, bytecode: [...bytecode] })?.result).toBe('invalid')
    })

    it('checks a program inside a list input too long to spread onto the stack', () => {
        const signed = { rows: [...new Array(300_000).fill(0), bytecode] }

        expect(
            verifyBytecode({
                scope: 1,
                signed,
                bytecode,
                signature: signBytecode(1, signed, KEY),
                source: 'hog_function_inputs',
            })
        ).toBeUndefined()
    })

    it('metric mode counts a failure and still runs the code', async () => {
        setHogBytecodeSignatureConfig({ mode: 'metric', keys: [KEY] })

        const result = await execHog(
            { scope: 1, bytecode, signature: undefined, source: 'hog_function' },
            {
                globals: { event: { event: '$pageview' } },
            }
        )

        expect(result.execResult?.result).toBe(true)
        expect(await checkCount('missing', 'metric')).toBe(1)
    })

    it('enforce mode refuses to run, without executing anything', async () => {
        const result = await execHog(
            { scope: 1, bytecode, signature: signBytecode(2, bytecode, KEY), source: 'hog_function' },
            { globals: { event: { event: '$pageview' } } }
        )

        expect(result.execResult).toBeUndefined()
        expect(result.error).toBeInstanceOf(HogBytecodeSignatureError)
        expect(await checkCount('invalid', 'enforce')).toBe(1)
    })

    it.each([
        [1, 'Saving it again recompiles it and signs it.'],
        ['template' as const, 'Refused to run template code without a valid signature (missing).'],
    ])('tells the user what fixes a refusal of scope %s', async (scope, message) => {
        const result = await execHog(
            { scope, bytecode, signature: undefined, source: 'hog_function' },
            { globals: { event: { event: '$pageview' } } }
        )

        expect(result.error?.message).toContain(message)
    })

    it.each<[HogBytecodeSignatureMode, string | undefined]>([
        ['metric', undefined],
        ['enforce', 'no_key'],
    ])('%s mode without a key counts every check as no_key', async (mode, refused) => {
        setHogBytecodeSignatureConfig({ mode, keys: '' })

        const error = verifyBytecode({
            scope: 1,
            bytecode,
            signature: signBytecode(1, bytecode, KEY),
            source: 'hog_function',
        })

        expect(error?.result).toBe(refused)
        expect(await checkCount('no_key', mode)).toBe(1)
    })
})
