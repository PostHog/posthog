import { SEALED_PROTOTYPES } from './seal-intrinsics'

describe('seal-intrinsics', () => {
    it.each([
        ['__proto__ of an object', (target: any) => target['__proto__']],
        ['constructor.prototype of an object', (target: any) => target['constructor']['prototype']],
        ['__proto__ of an array', () => ([] as any)['__proto__']],
        ['__proto__ of a function', () => (((): void => {}) as any)['__proto__']],
        ['__proto__ of a string', () => ('' as any)['__proto__']],
        ['__proto__ of a number', () => (0 as any)['__proto__']],
        ['__proto__ of a boolean', () => (true as any)['__proto__']],
        ['__proto__ of a promise', () => (Promise.resolve() as any)['__proto__']],
        ['__proto__ of an error', () => (new Error('x') as any)['__proto__']],
        ['__proto__ of a symbol', () => (Symbol('x') as any)['__proto__']],
    ])('rejects a new key written through %s', (_, reach) => {
        const prototype = reach({})
        expect(() => {
            prototype['pollutedKey'] = 'value'
        }).toThrow(TypeError)
        expect(prototype.pollutedKey).toBeUndefined()
    })

    it('seals every listed prototype', () => {
        expect(SEALED_PROTOTYPES.every((prototype) => Object.isSealed(prototype))).toBe(true)
    })
})
