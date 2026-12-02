import { channel } from 'node:diagnostics_channel'

import {
    callerPackage,
    codeGenerationFromStringsCounter,
    permissionModelAccessCounter,
    wrapFunctionConstructors,
} from './runtime-audit'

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

    it('counts each access the permission model reports', async () => {
        channel('node:permission-model:child').publish({ permission: 'ChildProcess', resource: '/bin/sh' })

        const values = (await permissionModelAccessCounter.get()).values
        expect(values.find((v) => v.labels.permission === 'ChildProcess')?.value).toBe(1)
    })
})
