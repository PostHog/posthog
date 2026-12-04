import { router } from 'kea-router'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import {
    NEW01_CHAPTERS,
    createNew01OnboardingProgress,
    hasStartedNew01Onboarding,
    readNew01OnboardingProgress,
    writeNew01OnboardingProgress,
} from 'lib/utils/new01OnboardingProgress'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { new01OnboardingLogic } from './new01OnboardingLogic'
import { new01OnboardingResumeLogic } from './new01OnboardingResumeLogic'

describe('new01OnboardingLogic', () => {
    const scope = { userId: 1, organizationId: 'organization-one', teamId: 7 }
    let logic: ReturnType<typeof new01OnboardingLogic.build>

    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR], {
            [FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR]: 'new-01',
        })
        router.actions.push(urls.onboarding())
    })

    afterEach(() => logic?.unmount())

    it.each([
        ['release', 'release'],
        ['invalid', 'monitor'],
        [undefined, 'monitor'],
    ])('prefers a valid URL chapter (%s) over the saved checkpoint', (urlChapter, expectedChapter) => {
        const capture = jest.spyOn(posthog, 'capture')
        writeNew01OnboardingProgress(scope, {
            ...createNew01OnboardingProgress(),
            currentChapter: 'monitor',
            chapters: { analytics: 'skipped' },
        })
        router.actions.push(urls.onboarding(), urlChapter ? { chapter: urlChapter } : {})
        logic = new01OnboardingLogic(scope)
        logic.mount()

        expect(logic.values.currentChapter).toBe(expectedChapter)
        expect(logic.values.chapterStatuses).toEqual({ analytics: 'skipped' })
        expect(router.values.searchParams.chapter).toBe(expectedChapter)
        expect(capture.mock.calls.filter(([event]) => event === 'onboarding guided chapter viewed')).toEqual([
            ['onboarding guided chapter viewed', { onboarding_variant: 'new-01', chapter: expectedChapter }],
        ])
    })

    it('keeps navigation separate from chapter decisions and resumes after leaving', () => {
        const capture = jest.spyOn(posthog, 'capture')
        logic = new01OnboardingLogic(scope)
        expect(hasStartedNew01Onboarding(scope)).toBe(false)
        logic.mount()
        expect(hasStartedNew01Onboarding(scope)).toBe(true)
        expect(capture.mock.calls.filter(([event]) => event === 'onboarding guided chapter viewed')).toHaveLength(1)
        expect(capture).toHaveBeenCalledWith('onboarding guided flow started', { onboarding_variant: 'new-01' })

        logic.actions.continueChapter()
        logic.actions.skipChapter()
        logic.actions.setChapter('data')
        logic.actions.goBack()
        logic.actions.leaveOnboarding()

        expect(logic.values.currentChapter).toBe('automate')
        expect(logic.values.chapterStatuses).toEqual({ analytics: 'reviewed', people: 'skipped' })
        expect(router.values.location.pathname).toContain(urls.projectHomepage())

        const resume = new01OnboardingResumeLogic(scope)
        resume.mount()
        expect(resume.values.resumeUrl).toBe(`${urls.onboarding()}?chapter=automate`)
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR], {
            [FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR]: 'control',
        })
        expect(resume.values.resumeUrl).toBeNull()
        expect(hasStartedNew01Onboarding(scope)).toBe(true)
        featureFlagLogic.actions.setFeatureFlags([], {})
        expect(resume.values.resumeUrl).toBeNull()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR], {
            [FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR]: 'new-01',
        })
        expect(resume.values.resumeUrl).toBe(`${urls.onboarding()}?chapter=automate`)
        resume.unmount()
    })

    it('lets every chapter be skipped, preserves app access, and removes the Home resume link', () => {
        logic = new01OnboardingLogic(scope)
        logic.mount()

        for (const chapter of NEW01_CHAPTERS) {
            expect(logic.values.currentChapter).toBe(chapter)
            logic.actions.skipChapter()
        }

        expect(logic.values.pendingChapters).toEqual([])
        expect(readNew01OnboardingProgress(scope)?.chapters).toEqual(
            Object.fromEntries(NEW01_CHAPTERS.map((chapter) => [chapter, 'skipped']))
        )
        expect(hasStartedNew01Onboarding(scope)).toBe(true)
        expect(router.values.location.pathname).toContain(urls.projectHomepage())

        const resume = new01OnboardingResumeLogic(scope)
        resume.mount()
        expect(resume.values.resumeUrl).toBeNull()
        resume.unmount()
    })

    it.each([
        ['/insights?tag=setup', '/insights?tag=setup'],
        ['https://outside.example.com/path', urls.projectHomepage()],
        ['/onboarding?chapter=analytics', urls.projectHomepage()],
    ])('leaves for a validated destination: %s', (next, expected) => {
        router.actions.push(urls.onboarding(), { next })
        logic = new01OnboardingLogic(scope)
        logic.mount()

        expect(logic.values.returnUrl).toBe(expected)
        logic.actions.leaveOnboarding()
        expect(`${router.values.location.pathname}${router.values.location.search}`).toContain(expected)
    })
})
