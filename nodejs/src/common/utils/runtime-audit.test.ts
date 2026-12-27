import { spawnSync } from 'node:child_process'
import { generateKeyPairSync } from 'node:crypto'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { parseJSON } from './json-parse'
import { callerPackage, codeGenerationFromStringsCounter, wrapFunctionConstructors } from './runtime-audit'

// Runs in a new node process: Node reads the permission flags only at startup.
const PROBE = `
require('./src/common/utils/seal-intrinsics')
const { codeGenerationFromStringsCounter, permissionModelAccessCounter } = require('./src/common/utils/runtime-audit')
const { execFileSync } = require('node:child_process')
const { createPrivateKey } = require('node:crypto')
const { pathToFileURL } = require('node:url')
const built = [() => Function('return 1')(), () => new Function('a', 'return a')(2)].map((build) => {
    try {
        return build()
    } catch (error) {
        return error.name
    }
})
const child = execFileSync(process.execPath, ['-p', '"child ran"'], { encoding: 'utf8' }).trim()
const key = createPrivateKey(pathToFileURL(process.env.PROBE_KEY_FILE)).asymmetricKeyType
Promise.all([codeGenerationFromStringsCounter.get(), permissionModelAccessCounter.get()]).then(([codeGeneration, permission]) => {
    const counted = codeGeneration.values.reduce((sum, { value }) => sum + value, 0)
    const reported = Object.fromEntries(permission.values.map(({ labels, value }) => [labels.permission, value]))
    console.log('PROBE ' + JSON.stringify({ built, counted, child, key, reported }))
})
`

type ProbeResult = { built: unknown[]; counted: number; child: string; key: string; reported: Record<string, number> }

let keyDir: string
let keyFile: string

beforeAll(() => {
    keyDir = mkdtempSync(path.join(tmpdir(), 'runtime-audit-'))
    keyFile = path.join(keyDir, 'key.pem')
    const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' })
    writeFileSync(keyFile, privateKey.export({ type: 'pkcs8', format: 'pem' }))
})

afterAll(() => {
    rmSync(keyDir, { recursive: true, force: true })
})

function runProbe(execArgv: string[], nodeOptions: string): ProbeResult {
    const result = spawnSync(process.execPath, [...execArgv, '--import', 'tsx', '-e', PROBE], {
        cwd: path.resolve(__dirname, '../../..'),
        env: { ...process.env, NODE_ENV: 'production', DEBUG: '', NODE_OPTIONS: nodeOptions, PROBE_KEY_FILE: keyFile },
        encoding: 'utf8',
        timeout: 60_000,
    })
    const line = result.stdout.split('\n').find((output) => output.startsWith('PROBE '))
    if (!line || result.status !== 0) {
        throw new Error(`probe failed (exit ${result.status}, signal ${result.signal}): ${result.stderr}`)
    }
    return parseJSON(line.slice('PROBE '.length))
}

describe('runtime-audit', () => {
    it.each([
        ['at f (/app/node_modules/lodash/template.js:1:1)', 'lodash'],
        ['at f (/app/node_modules/.pnpm/a@1/node_modules/@scope/pkg/index.js:1:1)', '@scope/pkg'],
        ['at f (/app/nodejs/src/cdp/thing.ts:1:1)', 'app'],
    ])('attributes %s to %s', (frame, expected) => {
        expect(callerPackage(`Error\n    at countCodeGeneration (/app/runtime-audit.ts:1:1)\n    ${frame}`)).toBe(
            expected
        )
    })

    it('counts code generation from strings without changing what the constructors build', async () => {
        wrapFunctionConstructors()
        const before = (await codeGenerationFromStringsCounter.get()).values.find((v) => v.labels.source === 'app')

        const AsyncFunction = async function () {}.constructor as FunctionConstructor
        const built = [Function('return 1')(), new Function('a', 'return a')(2), await AsyncFunction('return 3')()]
        const after = (await codeGenerationFromStringsCounter.get()).values.find((v) => v.labels.source === 'app')

        expect(built).toEqual([1, 2, 3])
        expect((() => {}) instanceof Function).toBe(true)
        expect((after?.value ?? 0) - (before?.value ?? 0)).toBe(3)
    })

    describe('in a node process started with', () => {
        it.each([
            ['--permission_audit', ['--permission_audit', '--allow-fs-read=*'], ''],
            ['a quoted --permission-audit in NODE_OPTIONS', [], '"--permission-audit" --allow-fs-read=*'],
        ])('%s, counts code generation and permission reports and still allows both', (_, execArgv, nodeOptions) => {
            expect(runProbe(execArgv, nodeOptions)).toEqual({
                built: [1, 2],
                counted: 2,
                child: 'child ran',
                key: 'ec',
                reported: { ChildProcess: 1, OpenSSLStore: 1 },
            })
        })

        it.each([
            ['--disallow_code_generation_from_strings', ['--disallow_code_generation_from_strings'], ''],
            [
                'a quoted --disallow-code-generation-from-strings in NODE_OPTIONS',
                [],
                '"--disallow-code-generation-from-strings"',
            ],
        ])('%s, counts code generation that Node refuses', (_, execArgv, nodeOptions) => {
            expect(runProbe(execArgv, nodeOptions)).toMatchObject({
                built: ['EvalError', 'EvalError'],
                counted: 2,
                reported: {},
            })
        })

        it('neither flag, leaves the constructors alone', () => {
            expect(runProbe([], '')).toMatchObject({ built: [1, 2], counted: 0, reported: {} })
        })
    })
})
