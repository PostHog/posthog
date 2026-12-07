import { serviceAccountHedgehogConfig } from './serviceAccountHedgehog'

describe('serviceAccountHedgehogConfig', () => {
    test.each([
        ['user-0190a5c2-1b2c-7d3e-8f40-5a6b7c8d9e0f@service.posthog.com', 'purple', ['sunglasses']],
        ['user-0190a5c2-1b2c-7d3e-8f40-000000000000@service.posthog.com', 'red', ['beret']],
    ])('keeps the avatar picked for %s', (seed, color, accessories) => {
        expect(serviceAccountHedgehogConfig(seed)).toEqual({
            use_as_profile: true,
            skin: 'robohog',
            color,
            accessories,
        })
    })
})
