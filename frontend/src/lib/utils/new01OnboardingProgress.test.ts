import {
    createNew01OnboardingProgress,
    hasStartedNew01Onboarding,
    new01OnboardingStorageKey,
    pendingNew01Chapters,
    readNew01OnboardingProgress,
    writeNew01OnboardingProgress,
} from './new01OnboardingProgress'

describe('new01OnboardingProgress', () => {
    const scope = { userId: 1, organizationId: 'organization-one', teamId: 7 }

    beforeEach(() => localStorage.clear())

    it.each([
        { ...scope, userId: 2 },
        { ...scope, organizationId: 'organization-two' },
        { ...scope, teamId: 8 },
    ])('does not grant app access to another identity or project: %j', (otherScope) => {
        writeNew01OnboardingProgress(scope, createNew01OnboardingProgress())

        expect(hasStartedNew01Onboarding(scope)).toBe(true)
        expect(hasStartedNew01Onboarding(otherScope)).toBe(false)
    })

    it.each([
        'not json',
        'null',
        JSON.stringify({ ...createNew01OnboardingProgress(), version: 2 }),
        JSON.stringify({ ...createNew01OnboardingProgress(), currentChapter: 'unknown' }),
        JSON.stringify({ ...createNew01OnboardingProgress(), chapters: { analytics: 'completed' } }),
        JSON.stringify({ ...createNew01OnboardingProgress(), chapters: [] }),
    ])('does not treat an invalid checkpoint as entering onboarding: %s', (raw) => {
        localStorage.setItem(new01OnboardingStorageKey(scope), raw)

        expect(readNew01OnboardingProgress(scope)).toBeNull()
        expect(hasStartedNew01Onboarding(scope)).toBe(false)
    })

    it('preserves chapter decisions from another tab when saving a stale checkpoint', () => {
        const stale = createNew01OnboardingProgress()
        writeNew01OnboardingProgress(scope, { ...stale, chapters: { analytics: 'reviewed' } })

        writeNew01OnboardingProgress(scope, { ...stale, currentChapter: 'release', chapters: { people: 'skipped' } })

        expect(readNew01OnboardingProgress(scope)?.chapters).toEqual({ analytics: 'reviewed', people: 'skipped' })
        expect(pendingNew01Chapters(readNew01OnboardingProgress(scope)!)).toEqual([
            'release',
            'monitor',
            'automate',
            'data',
        ])
    })
})
