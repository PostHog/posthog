import { propertyFilterSpec } from './propertyFilterSpec'

describe('propertyFilterSpec', () => {
    const { configSchema } = propertyFilterSpec([])

    it.each([
        { config: { key: '12', source: 'cohort' }, valid: true },
        { config: { key: 'abc', source: 'cohort' }, valid: false },
        { config: { key: '9'.repeat(19), source: 'cohort' }, valid: false },
        { config: { key: 'abc', source: 'event' }, valid: true },
    ])('accepts $config.source key $config.key: $valid', ({ config, valid }) => {
        expect(configSchema.safeParse(config).success).toBe(valid)
    })
})
