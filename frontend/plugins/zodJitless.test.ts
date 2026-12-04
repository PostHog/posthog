import { withJitlessZod } from './zodJitless.mjs'

describe('withJitlessZod', () => {
    it.each([
        ['zod 4.3', 'export const globalConfig = {};', 'export const globalConfig = { jitless: true };'],
        [
            'zod 4.6',
            '(_a = globalThis).__zod_globalConfig ?? (_a.__zod_globalConfig = {});\nexport const globalConfig = globalThis.__zod_globalConfig;',
            '(_a = globalThis).__zod_globalConfig ?? (_a.__zod_globalConfig = {});\nexport const globalConfig = Object.assign(globalThis.__zod_globalConfig, { jitless: true });',
        ],
    ])('turns jitless on in the %s config declaration', (_version, source, expected) => {
        expect(withJitlessZod(source, 'core.js')).toBe(expected)
    })

    it('fails the build when zod declares its config another way', () => {
        expect(() => withJitlessZod('export const globalConfig = makeConfig();', 'core.js')).toThrow('zod-jitless')
    })
})
