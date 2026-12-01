import { describe, expect, it } from 'vitest'

import {
    getServedSkillFeatureFlags,
    isHeaderServedToCli,
    isSkillServed,
    parseServedSkills,
    servedSkillsFromHeaders,
} from '@/skills/served-skills'

describe('served skills', () => {
    const served = new Map([
        ...parseServedSkills({
            skills: {
                'open-skill': {},
                'gated-skill': { feature_flag: 'gate' },
                'slack-skill': { consumers: ['slack'] },
                'gated-slack-skill': { feature_flag: 'gate', consumers: ['slack'] },
                'scout-skill': { audience: 'scout' },
            },
        }),
        ...servedSkillsFromHeaders([
            { name: 'overlay-skill', audience: 'customer' },
            { name: 'gated-overlay-skill', audience: 'customer', featureFlag: 'gate' },
            { name: 'internal-overlay-skill', audience: 'internal' },
            { name: 'unlabeled-overlay-skill' },
        ]),
    ])

    it.each([
        { name: 'open-skill', caller: {}, expected: true },
        { name: 'open-skill', caller: { featureFlags: { gate: false }, consumer: 'slack' }, expected: true },
        { name: 'gated-skill', caller: { featureFlags: { gate: true } }, expected: true },
        { name: 'overlay-skill', caller: {}, expected: true },
        { name: 'gated-overlay-skill', caller: { featureFlags: { gate: true } }, expected: true },
        { name: 'gated-overlay-skill', caller: {}, expected: false },
        { name: 'internal-overlay-skill', caller: {}, expected: false },
        { name: 'unlabeled-overlay-skill', caller: {}, expected: false },
        { name: 'gated-skill', caller: {}, expected: false },
        { name: 'gated-skill', caller: { featureFlags: { gate: false } }, expected: false },
        { name: 'gated-skill', caller: { featureFlags: { gate: 'some-variant' } }, expected: false },
        { name: 'gated-skill', caller: { featureFlags: { other: true } }, expected: false },
        { name: 'slack-skill', caller: { consumer: 'slack' }, expected: true },
        { name: 'slack-skill', caller: {}, expected: false },
        { name: 'slack-skill', caller: { consumer: 'posthog_ai' }, expected: false },
        { name: 'gated-slack-skill', caller: { featureFlags: { gate: true }, consumer: 'slack' }, expected: true },
        { name: 'gated-slack-skill', caller: { featureFlags: { gate: true } }, expected: false },
        { name: 'gated-slack-skill', caller: { consumer: 'slack' }, expected: false },
        { name: 'scout-skill', caller: {}, expected: false },
        { name: 'scout-skill', caller: { scopePreset: 'user' as const }, expected: false },
        { name: 'scout-skill', caller: { scopePreset: 'scout' as const }, expected: true },
        { name: 'scout-skill', caller: { scopePreset: 'sandbox' as const }, expected: true },
        { name: 'unlisted-skill', caller: { featureFlags: { gate: true }, consumer: 'slack' }, expected: false },
        { name: 'constructor', caller: {}, expected: false },
    ])('serves $name to $caller: $expected', ({ name, caller, expected }) => {
        expect(isSkillServed(name, caller, served)).toBe(expected)
    })

    it('collects each flag once for the flag evaluation', () => {
        expect(getServedSkillFeatureFlags(served)).toEqual(['gate'])
    })

    it.each([
        { label: 'a misspelled flag key', entry: { feature_flags: 'gate' } },
        { label: 'an empty flag', entry: { feature_flag: '' } },
        { label: 'a flag that is not a string', entry: { feature_flag: true } },
        { label: 'a consumer the server does not know', entry: { consumers: ['slak'] } },
        { label: 'an audience the server does not serve', entry: { audience: 'internal' } },
        { label: 'an empty consumer list', entry: { consumers: [] } },
    ])('rejects $label, so a typo cannot change who gets a skill', ({ entry }) => {
        expect(() => parseServedSkills({ skills: { 'some-skill': entry } })).toThrow()
    })

    it.each([
        { label: 'a customer skill', header: { audience: 'customer' }, expected: true },
        { label: 'a scout skill', header: { audience: 'scout' }, expected: true },
        { label: 'a flagged customer skill', header: { audience: 'customer', featureFlag: 'gate' }, expected: false },
        {
            label: 'a skill limited to one consumer',
            header: { audience: 'customer', consumers: ['slack'] },
            expected: false,
        },
        { label: 'an internal skill', header: { audience: 'internal' }, expected: false },
        { label: 'a skill with no audience', header: {}, expected: false },
    ])('the CLI serves $label from its header: $expected', ({ header, expected }) => {
        expect(isHeaderServedToCli({ name: 'some-skill', ...header }, ['customer', 'scout'])).toBe(expected)
    })

    it('does not serve a context-mill skill that names a consumer, because context-mill cannot name one', () => {
        const fromHeaders = servedSkillsFromHeaders([{ name: 'odd-skill', audience: 'customer', consumers: ['slack'] }])

        expect(fromHeaders.has('odd-skill')).toBe(false)
    })
})
