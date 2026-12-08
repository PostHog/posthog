import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { NodeKind } from '~/queries/schema/schema-general'

import { ScannerModelEnumApi } from '../generated/api.schemas'
import { setUpNewScannerTest } from './newScannerTestUtils'
import { replayScannerLogic } from './replayScannerLogic'
import { scannerEditorSceneLogic } from './scannerEditorSceneLogic'
import { scannerEstimateLogic } from './scannerEstimateLogic'
import { scannerWizardLogic } from './scannerWizardLogic'

describe('scannerEstimateLogic', () => {
    let logic: ReturnType<typeof replayScannerLogic.build>
    let estimateLogic: ReturnType<typeof scannerEstimateLogic.build>

    beforeEach(() => {
        setUpNewScannerTest()
        logic = replayScannerLogic({ id: 'new' })
        logic.mount()
        scannerEditorSceneLogic.mount()
        estimateLogic = scannerEstimateLogic({ id: 'new' })
    })

    afterEach(() => {
        logic?.unmount()
        scannerEditorSceneLogic.unmount()
    })

    describe('creditLimitState', () => {
        beforeEach(() => {
            estimateLogic.mount()
        })

        afterEach(() => {
            estimateLogic.unmount()
        })

        const estimate = (perMonth: number | null, perObservation = 15): void => {
            estimateLogic.actions.loadScannerEstimateSuccess({
                estimated_credits_per_month: perMonth,
                credits_per_observation: perObservation,
            } as any)
        }

        it('decodes null as limit off', async () => {
            logic.actions.setScannerValues({ credit_limit: null })
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ limit: null, isOn: false }),
            })
        })

        it('keeps the toggle on while the amount is still empty, which blocks the save', async () => {
            logic.actions.setScannerValues({ credit_limit_enabled: true, credit_limit: null })
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ limit: null, isOn: true }),
            })
        })

        it('derives the toggle for scanners that never carried the form-only field', async () => {
            // API-loaded scanners have no credit_limit_enabled; a set limit must still present as on.
            logic.actions.setScannerValues({ credit_limit_enabled: undefined, credit_limit: 250 })
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ limit: 250, isOn: true }),
            })
        })

        it('seeds the field with double the forecast when one exists', async () => {
            estimate(100)
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ seedValue: 200 }),
            })
        })

        it('seeds at least one scan for a tiny but non-zero forecast', async () => {
            estimate(0.3)
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ seedValue: 15 }),
            })
        })

        it.each([
            ['no estimate', null],
            ['a zero estimate, which must not seed a 1-credit cap', 0],
        ])('leaves the field empty with %s', async (_name, perMonth) => {
            estimate(perMonth as number | null)
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ seedValue: null }),
            })
        })

        it('flags a limit below the forecast and one below a single scan', async () => {
            estimate(100, 15)
            logic.actions.setScannerValues({
                model: ScannerModelEnumApi.Gemini38Flash,
                credit_limit_enabled: true,
                credit_limit: 10,
            })
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({
                    limit: 10,
                    isOn: true,
                    isBelowEstimate: true,
                    cannotAffordOneScan: true,
                }),
            })
        })

        it.each([
            ['the loaded estimate, which is authoritative', false, 7],
            ['the model table while the estimate reloads for a new model', true, 5],
        ])('prices an observation from %s', async (_name, reloading, expectedPrice) => {
            logic.actions.setScannerValues({ model: ScannerModelEnumApi.Gemini3FlashPreview })
            estimate(100, 7)
            if (reloading) {
                estimateLogic.actions.requestScannerEstimate()
            }
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ creditsPerObservation: expectedPrice }),
            })
        })

        it('keeps the credits and recounts the observations when the model changes', async () => {
            logic.actions.setScannerValues({
                model: ScannerModelEnumApi.Gemini3FlashPreview,
                credit_limit_enabled: true,
                credit_limit: 40,
            })
            estimateLogic.actions.setCreditLimitUnit('observations')
            logic.actions.setScannerValue('model', ScannerModelEnumApi.Gemini38Flash)
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ limit: 40, observationLimit: 2 }),
            })
        })
    })

    describe('who requests an estimate', () => {
        const savedScanner = {
            id: 'saved-1',
            name: 'Saved scanner',
            enabled: true,
            scanner_type: 'monitor',
            scanner_config: { prompt: 'Anything odd?' },
            sampling_rate: 1,
            credit_limit: null,
        }
        let estimateSpy: jest.Mock

        beforeEach(() => {
            estimateSpy = jest.fn(() => [200, { estimated_credits_per_month: 30, credits_per_observation: 15 }])
            useMocks({
                get: { '/api/projects/:team/vision/scanners/:id/': () => [200, savedScanner] },
                post: { '/api/projects/:team/vision/scanners/estimate/': estimateSpy },
            })
        })

        it('sends nothing for a scanner page that shows no estimate, and one request once a reader mounts', async () => {
            const pageLogic = replayScannerLogic({ id: 'saved-1' })
            pageLogic.mount()
            await expectLogic(pageLogic).toDispatchActions(['loadScannerSuccess']).toFinishAllListeners()
            pageLogic.actions.setScannerValue('enabled', false)
            await expectLogic(pageLogic).toFinishAllListeners()
            expect(estimateSpy).not.toHaveBeenCalled()

            const reader = scannerEstimateLogic({ id: 'saved-1' })
            reader.mount()
            await expectLogic(reader)
                .toDispatchActions(['loadScannerEstimate', 'loadScannerEstimateSuccess'])
                .toMatchValues({ scannerEstimate: expect.objectContaining({ estimated_credits_per_month: 30 }) })
            expect(estimateSpy).toHaveBeenCalledTimes(1)
            reader.unmount()
            pageLogic.unmount()
        })

        it('prices the drafted form once an AI draft lands on the overview', async () => {
            const draftedQuery = { kind: NodeKind.RecordingsQuery, filter_test_accounts: true }
            useMocks({
                post: {
                    '/api/projects/:team/vision/scanners/draft/': () => [
                        200,
                        {
                            name: 'Drafted',
                            scanner_type: 'monitor',
                            scanner_config: { prompt: 'Anything odd?' },
                            query: draftedQuery,
                            sampling_rate: 0.25,
                        },
                    ],
                },
            })
            const wizardLogic = scannerWizardLogic({ id: 'new' })
            wizardLogic.mount()
            estimateLogic.mount()
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(estimateLogic, () =>
                wizardLogic.actions.draftScannerFromGoal({ goal: 'find rage clicks', spend: { freeOnly: true } })
            ).toDispatchActions(['loadScannerEstimate', 'loadScannerEstimateSuccess'])
            // The first request already prices the draft, because the wizard fills the form before this logic counts it.
            const body = await (estimateSpy.mock.calls[0] as any)[0].request.json()
            expect(body).toMatchObject({ query: draftedQuery, sampling_rate: 0.25 })
            estimateLogic.unmount()
            wizardLogic.unmount()
        })
    })

    describe('experiment scope', () => {
        beforeEach(() => {
            estimateLogic.mount()
        })

        afterEach(() => {
            estimateLogic.unmount()
        })

        it('an experiment scanner loads its experiment from the config and estimates its scope', async () => {
            const estimateSpy = jest.fn(() => [200, {}])
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [
                        200,
                        { id: 7, name: 'Checkout redesign', start_date: '2026-09-20T00:00:00Z' },
                    ],
                },
                post: { '/api/projects/:team/vision/scanners/estimate/': estimateSpy },
            })
            logic.actions.setScannerType('experiment')

            await expectLogic(estimateLogic, () => estimateLogic.actions.loadScannerEstimate()).toFinishAllListeners()
            expect(estimateSpy).not.toHaveBeenCalled()

            await expectLogic(logic, () => logic.actions.setScannerExperiment(7)).toFinishAllListeners()
            expect(logic.values.experimentContext).toMatchObject({ experiment: { id: 7 }, variantKey: null })

            logic.actions.setScannerValue(['scanner_config', 'variants'], ['test'])
            await expectLogic(estimateLogic, () => estimateLogic.actions.loadScannerEstimate()).toFinishAllListeners()
            const body = await (estimateSpy.mock.calls.at(-1) as any)[0].request.json()
            expect(body).toMatchObject({
                experiment: { experiment_id: 7, variants: ['test'] },
                experiment_targeting: null,
            })
        })

        it('still estimates a legacy-targeted scanner when the scope flag is off', async () => {
            const estimateSpy = jest.fn(() => [200, {}])
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
                post: { '/api/projects/:team/vision/scanners/estimate/': estimateSpy },
            })
            // The mirror writes a scope onto a legacy-targeted scanner whatever the flag says, so
            // reading it in the launch guard would blank the estimate this scanner used to get.
            logic.actions.setScannerValue('experiment_targeting', { experiment_id: 7, variant: 'test' })
            logic.actions.setScannerValue('scope', {
                kind: 'experiment',
                experiment_id: 7,
                variants: ['test'],
            })
            // The guard only fires once the experiment is loaded and shows no start date.
            await expectLogic(logic, () => logic.actions.setScannerExperiment(7)).toFinishAllListeners()
            expect(logic.values.experimentContext?.experiment.start_date).toBeFalsy()

            await expectLogic(estimateLogic, () => estimateLogic.actions.loadScannerEstimate()).toFinishAllListeners()

            expect(estimateSpy).toHaveBeenCalled()
        })
    })
})
