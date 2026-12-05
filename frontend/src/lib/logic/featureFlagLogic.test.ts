import posthog from 'posthog-js'

import { FEATURE_FLAGS, FeatureFlagKey } from 'lib/constants'

import { initKeaTests } from '~/test/init'
import type { AppContext } from '~/types'

import { areClientFeatureFlagsHonored, featureFlagLogic, getPersistedFeatureFlags } from './featureFlagLogic'

describe('featureFlagLogic', () => {
    describe('areClientFeatureFlagsHonored', () => {
        afterEach(() => {
            delete window.JS_POSTHOG_SELF_CAPTURE
        })

        it.each([
            [null, false, false],
            [{ cloud: false, is_debug: false }, false, false],
            [{ cloud: true, is_debug: false }, false, true],
            [{ cloud: false, is_debug: true }, false, true],
            [{ cloud: true, is_debug: true }, false, true],
            [{ cloud: false, is_debug: false }, true, true],
            [null, true, true],
        ])('preflight %s with self-capture %s returns %s', (preflight, selfCapture, expected) => {
            window.JS_POSTHOG_SELF_CAPTURE = selfCapture
            expect(areClientFeatureFlagsHonored(preflight)).toBe(expected)
        })
    })

    describe('getPersistedFeatureFlags', () => {
        it('maps server-persisted flags to the enabled frontend baseline', () => {
            const appContext = {
                persisted_feature_flags: [FEATURE_FLAGS.WAREHOUSE_PERSON_PROPERTIES],
            } as AppContext

            expect(getPersistedFeatureFlags(appContext)).toEqual({
                [FEATURE_FLAGS.WAREHOUSE_PERSON_PROPERTIES]: true,
            })
        })
    })

    describe('scene menu bar', () => {
        it.each([
            ['on with today-rail-nav', { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true }, true],
            ['on by its own flag', { [FEATURE_FLAGS.SCENE_MENU_BAR]: true }, true],
            ['off without either flag', { [FEATURE_FLAGS.TODAY_RAIL_NAV]: false }, undefined],
        ])('is %s', (_name, variants, expected) => {
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()

            logic.actions.setFeatureFlags(Object.keys(variants), variants)

            expect(logic.values.featureFlags[FEATURE_FLAGS.SCENE_MENU_BAR]).toBe(expected)
        })
    })

    describe('$feature_flag_called', () => {
        afterEach(() => {
            delete window.POSTHOG_APP_CONTEXT
            jest.mocked(posthog.getFeatureFlagResult).mockReset()
            jest.mocked(posthog.featureFlags.getFeatureFlagDetails).mockReset()
            jest.mocked(posthog.capture).mockClear()
        })

        it('leaves a flag the app reads unchanged to posthog-js', () => {
            const flag = 'flag-called-unchanged' as FeatureFlagKey
            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue({
                key: flag,
                enabled: true,
                variant: 'test',
                payload: undefined,
            })
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()
            logic.actions.setFeatureFlags([flag], { [flag]: 'test' })

            expect(logic.values.featureFlags[flag]).toBe('test')
            expect(logic.values.featureFlags[flag]).toBe('test')
            // A second flag load can carry experiment metadata for the same value.
            logic.actions.setFeatureFlags([flag], { [flag]: 'test' })
            expect(logic.values.featureFlags[flag]).toBe('test')

            const reportingReads = jest
                .mocked(posthog.getFeatureFlagResult)
                .mock.calls.filter(([, options]) => options === undefined)
            expect(reportingReads).toEqual([[flag], [flag]])
            expect(posthog.capture).not.toHaveBeenCalledWith('$feature_flag_called', expect.anything())
        })

        it('leaves a flag that posthog-js evaluates as false to posthog-js', () => {
            const flag = 'flag-called-disabled' as FeatureFlagKey
            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue({
                key: flag,
                enabled: false,
                variant: undefined,
                payload: undefined,
            })
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()
            // posthog-js leaves false flags out of the variants it passes to onFeatureFlags.
            logic.actions.setFeatureFlags([], {})

            expect(logic.values.featureFlags[flag]).toBeUndefined()

            expect(posthog.getFeatureFlagResult).toHaveBeenLastCalledWith(flag)
            expect(posthog.capture).not.toHaveBeenCalledWith('$feature_flag_called', expect.anything())
        })

        it('reports an app value of false for a flag posthog-js does not know', () => {
            const flag = 'flag-called-unknown-to-posthog-js' as FeatureFlagKey
            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue(undefined)
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()
            logic.actions.setFeatureFlags([flag], { [flag]: false })

            expect(logic.values.featureFlags[flag]).toBe(false)

            expect(posthog.getFeatureFlagResult).not.toHaveBeenCalledWith(flag)
            expect(posthog.capture).toHaveBeenCalledWith(
                '$feature_flag_called',
                expect.objectContaining({ $feature_flag: flag, $feature_flag_response: false })
            )
        })

        it('leaves an overridden flag to posthog-js once a flag load makes their values match', () => {
            const flag = 'flag-called-persisted' as FeatureFlagKey
            window.POSTHOG_APP_CONTEXT = { persisted_feature_flags: [flag] } as unknown as AppContext
            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue({
                key: flag,
                enabled: false,
                variant: undefined,
                payload: undefined,
            })
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()
            logic.actions.setFeatureFlags([], {})
            expect(logic.values.featureFlags[flag]).toBe(true)
            expect(posthog.capture).toHaveBeenCalledWith(
                '$feature_flag_called',
                expect.objectContaining({ $feature_flag: flag, $feature_flag_response: true })
            )

            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue({
                key: flag,
                enabled: true,
                variant: undefined,
                payload: undefined,
            })
            logic.actions.setFeatureFlags([flag], { [flag]: true })
            expect(logic.values.featureFlags[flag]).toBe(true)

            expect(posthog.getFeatureFlagResult).toHaveBeenLastCalledWith(flag)
        })

        it('reports the value of a flag the app overrides, with the flag details', () => {
            const flag = FEATURE_FLAGS.PHAI_SANDBOX_MODE
            window.POSTHOG_APP_CONTEXT = { posthog_ai_access: false } as AppContext
            jest.mocked(posthog.getFeatureFlagResult).mockReturnValue({
                key: flag,
                enabled: true,
                variant: undefined,
                payload: undefined,
            })
            jest.mocked(posthog.featureFlags.getFeatureFlagDetails).mockReturnValue({
                key: flag,
                enabled: true,
                variant: undefined,
                reason: undefined,
                metadata: { id: 7, version: 2, description: undefined, payload: undefined, has_experiment: false },
            })
            initKeaTests()
            const logic = featureFlagLogic()
            logic.mount()
            logic.actions.setFeatureFlags([flag], { [flag]: true })

            expect(logic.values.featureFlags[flag]).toBe(false)
            expect(logic.values.featureFlags[flag]).toBe(false)

            expect(posthog.getFeatureFlagResult).not.toHaveBeenCalledWith(flag)
            expect(
                jest.mocked(posthog.capture).mock.calls.filter(([event]) => event === '$feature_flag_called')
            ).toHaveLength(1)
            expect(posthog.capture).toHaveBeenCalledWith('$feature_flag_called', {
                $feature_flag: flag,
                $feature_flag_response: false,
                $feature_flag_id: 7,
                $feature_flag_version: 2,
                $feature_flag_has_experiment: false,
            })
        })
    })

    describe('receivedFeatureFlags', () => {
        afterEach(() => {
            delete (posthog as any).config
        })

        // The mocked onFeatureFlags never calls back, as posthog-js does not when flags are off.
        it.each([
            ['flags disabled', { advanced_disable_flags: true }, true],
            ['flags enabled', { advanced_disable_flags: false }, false],
        ])('with %s is %s before any flags arrive', (_name, config, expected) => {
            ;(posthog as any).config = config
            initKeaTests()

            const logic = featureFlagLogic()
            logic.mount()

            expect(logic.values.receivedFeatureFlags).toBe(expected)
        })
    })
})
