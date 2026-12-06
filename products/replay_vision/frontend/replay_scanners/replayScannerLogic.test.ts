import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'

import { setUpNewScannerTest } from './newScannerTestUtils'
import { leaveScannerEditor, replayScannerLogic, shouldGuardScannerNavigation } from './replayScannerLogic'
import { scannerEditorSceneLogic } from './scannerEditorSceneLogic'
import { scannerEstimateLogic } from './scannerEstimateLogic'
import { scannerObservationsLogic } from './scannerObservationsLogic'
import { scannerObservationStatsLogic } from './scannerObservationStatsLogic'
import { scannerWizardLogic } from './scannerWizardLogic'
import { ClassifierScanner, ScorerScanner } from './types'

jest.mock('lib/forms/scrollToFormError', () => ({
    scrollToFormError: jest.fn(),
}))

describe('replayScannerLogic', () => {
    let logic: ReturnType<typeof replayScannerLogic.build>
    let wizardLogic: ReturnType<typeof scannerWizardLogic.build>
    let observeSpy: jest.Mock
    let retrySpy: jest.Mock
    let createSpy: jest.Mock

    beforeEach(() => {
        observeSpy = jest.fn(() => [202, { workflow_id: 'wf-test' }])
        retrySpy = jest.fn(() => [202, { workflow_id: 'wf-retry' }])
        ;({ createSpy } = setUpNewScannerTest({
            get: {
                '/api/projects/:team/vision/scanners/:id/observations/': { results: [] },
                '/api/projects/:team/vision/scanners/:id/observations/stats/': {
                    status_counts: { total: 0, succeeded: 0, failed: 0, ineligible: 0, in_flight: 0 },
                    coverage: { recent_sessions: 0, total_sessions: 0, recent_days: 14 },
                    available_tags: [],
                },
            },
            post: {
                '/api/projects/:team/vision/scanners/:id/observe/': observeSpy,
                '/api/projects/:team/vision/observations/:id/retry/': retrySpy,
            },
        }))
        logic = replayScannerLogic({ id: 'new' })
        logic.mount()
        // The new-scanner path always mounts the wizard, which loads the form.
        wizardLogic = scannerWizardLogic({ id: 'new' })
        wizardLogic.mount()
        // The submit handler reads the wizard step from scannerEditorSceneLogic, so mount it too.
        scannerEditorSceneLogic.mount()
    })

    afterEach(() => {
        if (wizardLogic?.isMounted()) {
            wizardLogic.unmount()
        }
        logic?.unmount()
        scannerEditorSceneLogic.unmount()
    })

    describe('setScannerType', () => {
        it.each([
            { type: 'monitor' as const, expectedConfig: { prompt: '' } },
            { type: 'summarizer' as const, expectedConfig: { prompt: '', length: 'medium' } },
            { type: 'classifier' as const, expectedConfig: { prompt: '', tags: [], multi_label: true } },
            { type: 'scorer' as const, expectedConfig: { prompt: '', scale: { min: 0, max: 10 } } },
        ])(
            'switching to $type replaces scanner_config with the default for that type',
            async ({ type, expectedConfig }) => {
                await expectLogic(logic, () => logic.actions.setScannerType(type)).toMatchValues({
                    scanner: expect.objectContaining({ scanner_type: type, scanner_config: expectedConfig }),
                })
            }
        )

        it('does not preserve old prompt across type changes', async () => {
            logic.actions.setScannerValues({ scanner_config: { prompt: 'Was there a refund?' } })
            await expectLogic(logic, () => logic.actions.setScannerType('summarizer')).toMatchValues({
                scanner: expect.objectContaining({
                    scanner_config: { prompt: '', length: 'medium' },
                }),
            })
        })

        it('clears the showScannerErrors flag so stale validation does not bleed into the new type', async () => {
            logic.actions.submitScanner()
            await expectLogic(logic).toMatchValues({ showScannerErrors: true })
            logic.actions.setScannerType('summarizer')
            await expectLogic(logic).toMatchValues({ showScannerErrors: false })
        })
    })

    describe('clearClassifierTags', () => {
        it('empties the categories of a classifier scanner', async () => {
            logic.actions.setScannerType('classifier')
            logic.actions.setScannerValues({
                scanner_config: {
                    prompt: 'Categorize intent',
                    tags: ['checkout', 'pricing'],
                    multi_label: true,
                } as ClassifierScanner['scanner_config'],
            })
            await expectLogic(logic, () => logic.actions.clearClassifierTags()).toMatchValues({
                scanner: expect.objectContaining({
                    scanner_config: expect.objectContaining({ tags: [] }),
                }),
            })
        })

        it('is a no-op for non-classifier scanners', async () => {
            // Default scanner is a monitor, so clearing must not add a tags field to its config.
            await expectLogic(logic, () => logic.actions.clearClassifierTags()).toMatchValues({
                scanner: expect.objectContaining({ scanner_type: 'monitor', scanner_config: { prompt: '' } }),
            })
        })
    })

    describe('submit intent', () => {
        it('advance intent routes to /triggers without calling the API', async () => {
            router.actions.push('/replay-vision/new/configure')
            logic.actions.setScannerValues({
                name: 'Test scanner',
                scanner_config: { prompt: 'Q?' },
            })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain('/replay-vision/new/triggers')
        })

        it('advance does not mark the draft as saved, so the unsaved-changes guard stays armed', async () => {
            router.actions.push('/replay-vision/new/configure')
            logic.actions.setScannerValues({ name: 'Draft scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            // The draft must not be adopted as the saved baseline — no API write happened.
            expect(logic.values.originalScanner?.name).toBe('MockHog App + Marketing monitor')
            expect(logic.values.hasUnsavedChanges).toBe(true)
        })

        it('default-intent submit (Enter) on the new-scanner configure step advances instead of creating', async () => {
            router.actions.push('/replay-vision/new/configure')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(createSpy).not.toHaveBeenCalled()
            expect(router.values.location.pathname).toContain('/replay-vision/new/triggers')
        })

        it('advances from the step the editor scene reports, even when the URL matches no step', async () => {
            router.actions.push('/replay-vision/new/not-a-step')
            scannerEditorSceneLogic.actions.setStep('configure')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain('/replay-vision/new/triggers')
        })

        it('routes a rejected submit to the step that renders the errored fields', async () => {
            // Defaults leave name and prompt empty, both configure-owned.
            router.actions.push('/replay-vision/new/triggers')
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(createSpy).not.toHaveBeenCalled()
            expect(router.values.location.pathname).toContain('/replay-vision/new/configure')
        })

        it('submitting the final step creates the scanner, lands on it, and announces the first scan', async () => {
            const success = jest.spyOn(lemonToast, 'success')
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(createSpy).toHaveBeenCalledTimes(1)
            expect(router.values.location.pathname).toContain('/replay-vision/created-scanner')
            // The toast must tell the same story as the Overview's first-scan pending panel.
            expect(success).toHaveBeenCalledWith(
                'Scanner created. First scan in progress.',
                expect.objectContaining({ button: expect.objectContaining({ label: 'Scan a recording now' }) })
            )
        })

        it.each([
            ['the wizard set', true, { creation_method: 'ai', entry_point: 'replay_filters' }],
            ['no wizard mounted', false, { creation_method: 'scratch', entry_point: null }],
        ])('the create request carries how the form was built, with %s', async (_, wizardMounted, expected) => {
            let body: Record<string, unknown> = {}
            createSpy.mockImplementation(async ({ request }: { request: Request }) => {
                body = await request.json()
                return [201, { id: 'created-scanner' }]
            })
            if (wizardMounted) {
                wizardLogic.actions.setCreationMethod('ai')
                wizardLogic.actions.setEntryPoint('replay_filters')
            } else {
                wizardLogic.unmount()
            }
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(body).toMatchObject(expected)
        })
    })

    describe('the scope the create request carries', () => {
        const captureCreate = (): (() => Record<string, any>) => {
            let body: Record<string, any> = {}
            createSpy.mockImplementation(async ({ request }: { request: Request }) => {
                body = await request.json()
                return [201, { id: 'created-scanner' }]
            })
            return () => body
        }

        const submitFromBudget = async (values: Record<string, any>): Promise<void> => {
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' }, ...values })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
        }

        beforeEach(() => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true })
        })

        afterEach(() => {
            featureFlagLogic.actions.setFeatureFlags([], {})
        })

        it('creates with the scope the editor holds, so a deep-linked scanner watches its experiment', async () => {
            const body = captureCreate()
            await submitFromBudget({ scope: { kind: 'experiment', experiment_id: 42, variants: ['control'] } })
            // Otherwise the scanner saves scope-less and sweeps every session its filters match.
            expect(body().scope).toMatchObject({ kind: 'experiment', experiment_id: 42, variants: ['control'] })
        })

        it('blocks the save when no pick and no loaded experiment can name the variants', async () => {
            const body = captureCreate()
            // An empty picker with no experiment loaded: nothing can expand "all variants", so
            // saving would either 400 or silently drop the experiment.
            await submitFromBudget({ scope: { kind: 'experiment', experiment_id: 42, variants: null } })
            expect(createSpy).not.toHaveBeenCalled()
            expect(body().scope).toBeUndefined()
        })

        it('creates with the scope a prefill loaded, so a scanner started from an experiment watches it', async () => {
            // The experiment entry point prefills the scanner and loads it, so the prefilled scope
            // is also the original. Comparing against it on a create drops the scope, and with the
            // prefill's null experiment_targeting nothing targets the experiment in either store.
            const body = captureCreate()
            const prefilled = {
                ...logic.values.scanner,
                name: 'Test scanner',
                scanner_config: { prompt: 'Q?' },
                scope: { kind: 'experiment', experiment_id: 42, variants: ['control'] },
                experiment_targeting: null,
            }
            logic.actions.loadScannerSuccess(prefilled as any)
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()

            expect(body().scope).toMatchObject({ kind: 'experiment', experiment_id: 42, variants: ['control'] })
        })

        it('blocks the save when a prefilled scope cannot name its variants', async () => {
            // The prefill becomes the original, so the unchanged-scope check has nothing to say.
            const body = captureCreate()
            const prefilled = {
                ...logic.values.scanner,
                name: 'Test scanner',
                scanner_config: { prompt: 'Q?' },
                scope: { kind: 'experiment', experiment_id: 42, variants: null },
                experiment_targeting: null,
            }
            logic.actions.loadScannerSuccess(prefilled as any)
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()

            expect(createSpy).not.toHaveBeenCalled()
            expect(body().scope).toBeUndefined()
        })

        it('blocks the save when the experiment option is chosen but none is picked', async () => {
            // The card shows its picker before an experiment is picked, so without this the scope
            // stays null and the scanner saves watching every session the filters match.
            const body = captureCreate()
            // The choice is the last action before the submit, so it has to invalidate the form on
            // its own. Relying on a later field edit to refresh validation would let this through.
            router.actions.push('/replay-vision/new/budget')
            scannerEditorSceneLogic.actions.setStep('budget')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            logic.actions.setScopeWantsExperiment(true)
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()

            expect(createSpy).not.toHaveBeenCalled()
            expect(body().scope).toBeUndefined()
        })

        it('blocks a save when the experiment option is chosen after the form already validated', async () => {
            // Kea caches validation against the form object, and the choice lives outside it. A
            // user who fills the form, then switches to "An experiment" and saves must not slip
            // past on the earlier valid result.
            const body = captureCreate()
            await submitFromBudget({})
            createSpy.mockClear()

            logic.actions.setScopeWantsExperiment(true)
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()

            expect(createSpy).not.toHaveBeenCalled()
            expect(body().scope).toBeUndefined()
        })

        it('sends no scope with the flag off', async () => {
            featureFlagLogic.actions.setFeatureFlags([], {})
            const body = captureCreate()
            await submitFromBudget({ scope: { kind: 'experiment', experiment_id: 42, variants: ['control'] } })
            expect(body().scope).toBeUndefined()
        })
    })

    describe('submit intent in the recordings-first arm', () => {
        beforeEach(() => {
            featureFlagLogic.actions.setFeatureFlags([], {
                [FEATURE_FLAGS.VISION_SCANNER_WIZARD_RECORDINGS_FIRST]: 'test',
            })
        })

        afterEach(() => {
            // Flags persist across kea resets, so the variant would leak into later tests.
            featureFlagLogic.actions.setFeatureFlags([], {})
        })

        it('moves from the recordings step to the prompt step', async () => {
            router.actions.push('/replay-vision/new/triggers')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain('/replay-vision/new/configure')
        })

        it('does not hold the recordings step back on the prompt the user has not reached', async () => {
            router.actions.push('/replay-vision/new/triggers')
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(createSpy).not.toHaveBeenCalled()
            expect(router.values.location.pathname).toContain('/replay-vision/new/configure')
        })

        it('moves from the prompt step to the budget step', async () => {
            router.actions.push('/replay-vision/new/configure')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain('/replay-vision/new/budget')
        })

        it('creates the scanner from the budget step', async () => {
            router.actions.push('/replay-vision/new/budget')
            logic.actions.setScannerValues({ name: 'Test scanner', scanner_config: { prompt: 'Q?' } })
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(createSpy).toHaveBeenCalledTimes(1)
        })
    })

    describe('validation errors', () => {
        it.each([
            {
                name: 'flags missing prompt',
                setup: () => undefined,
                expectedErrors: { scanner_config: expect.objectContaining({ prompt: 'Prompt is required' }) },
            },
            {
                name: 'flags sampling rate outside (0, 1]',
                setup: () => logic.actions.setScannerValues({ sampling_rate: 0 }),
                expectedErrors: { sampling_rate: expect.any(String) },
            },
            {
                name: 'flags a zero credit limit, which would silently stop the scanner forever',
                setup: () => logic.actions.setScannerValues({ credit_limit: 0 }),
                expectedErrors: { credit_limit: expect.any(String) },
            },
            {
                name: 'flags a negative credit limit',
                setup: () => logic.actions.setScannerValues({ credit_limit: -10 }),
                expectedErrors: { credit_limit: expect.any(String) },
            },
            {
                name: 'flags a credit limit above the API int4 bound, which the server would reject',
                setup: () => logic.actions.setScannerValues({ credit_limit: 2147483648 }),
                expectedErrors: { credit_limit: expect.any(String) },
            },
            {
                name: 'flags the limit toggled on but left empty, so it cannot silently save as unlimited',
                setup: () => logic.actions.setScannerValues({ credit_limit_enabled: true, credit_limit: null }),
                expectedErrors: { credit_limit: expect.any(String) },
            },
            {
                name: 'flags scorer scale when min >= max',
                setup: () => {
                    logic.actions.setScannerType('scorer')
                    logic.actions.setScannerValues({
                        scanner_config: {
                            prompt: 'rate this',
                            scale: { min: 10, max: 5 },
                        } as ScorerScanner['scanner_config'],
                    })
                },
                expectedErrors: {
                    scanner_config: expect.objectContaining({ scale: expect.stringContaining('greater than') }),
                },
            },
            {
                name: 'flags scorer scale when min is not a finite number',
                setup: () => {
                    logic.actions.setScannerType('scorer')
                    logic.actions.setScannerValues({
                        scanner_config: {
                            prompt: 'rate this',
                            scale: { min: Number.NaN, max: 10 },
                        } as ScorerScanner['scanner_config'],
                    })
                },
                expectedErrors: {
                    scanner_config: expect.objectContaining({ scale: expect.stringContaining('numbers') }),
                },
            },
            {
                name: 'flags classifier with empty tag vocabulary',
                setup: () => {
                    logic.actions.setScannerType('classifier')
                    logic.actions.setScannerValues({
                        scanner_config: {
                            prompt: 'tag this',
                            tags: [],
                            multi_label: true,
                        } as ClassifierScanner['scanner_config'],
                    })
                },
                expectedErrors: {
                    scanner_config: expect.objectContaining({ tags: expect.stringContaining('at least one category') }),
                },
            },
            {
                name: 'flags classifier with duplicate tags',
                setup: () => {
                    logic.actions.setScannerType('classifier')
                    logic.actions.setScannerValues({
                        scanner_config: {
                            prompt: 'tag this',
                            tags: ['Bug', 'bug'],
                            multi_label: true,
                        } as ClassifierScanner['scanner_config'],
                    })
                },
                expectedErrors: {
                    scanner_config: expect.objectContaining({ tags: 'Categories must be unique' }),
                },
            },
            {
                name: 'flags classifier with blank/whitespace tags',
                setup: () => {
                    logic.actions.setScannerType('classifier')
                    logic.actions.setScannerValues({
                        scanner_config: {
                            prompt: 'tag this',
                            tags: ['bug', '   '],
                            multi_label: true,
                        } as ClassifierScanner['scanner_config'],
                    })
                },
                expectedErrors: {
                    scanner_config: expect.objectContaining({ tags: "Categories can't be blank" }),
                },
            },
        ])('$name', async ({ setup, expectedErrors }) => {
            setup()
            await expectLogic(logic).toMatchValues({
                scannerValidationErrors: expect.objectContaining(expectedErrors),
            })
        })

        it('passes when all required fields are filled', async () => {
            logic.actions.setScannerType('classifier')
            logic.actions.setScannerValues({
                name: 'My scanner',
                sampling_rate: 0.1,
                scanner_config: {
                    prompt: 'Categorize',
                    tags: ['a'],
                    multi_label: true,
                } as ClassifierScanner['scanner_config'],
            })
            await expectLogic(logic).toMatchValues({
                isScannerValid: true,
            })
        })

        // 2147483647 is the API's int4 bound, the highest value the server accepts.
        it.each([null, 1, 500, 2147483647])(
            'accepts a credit limit of %p, including the unlimited default',
            async (limit) => {
                logic.actions.setScannerValues({ credit_limit: limit })
                await expectLogic(logic).toMatchValues({
                    scannerValidationErrors: expect.objectContaining({ credit_limit: undefined }),
                })
            }
        )
    })

    describe('credit limit on a loaded scanner', () => {
        // API scanners never carry the form-only credit_limit_enabled field.
        const loadedScanner = {
            id: 'limited-1',
            name: 'Limited scanner',
            enabled: true,
            scanner_type: 'monitor',
            scanner_config: { prompt: 'Anything odd?' },
            sampling_rate: 1,
            credit_limit: 500,
        }
        let editLogic: ReturnType<typeof replayScannerLogic.build>

        beforeEach(() => {
            useMocks({
                get: { '/api/projects/:team/vision/scanners/:id/': () => [200, loadedScanner] },
            })
            editLogic = replayScannerLogic({ id: 'limited-1' })
            editLogic.mount()
        })

        afterEach(() => {
            editLogic?.unmount()
        })

        it('blocks the save when the amount is cleared, instead of silently saving as unlimited', async () => {
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            expect(editLogic.values.scanner.credit_limit_enabled).toBe(true)
            // A bare amount clear, without the toggle write the editor card sends alongside it.
            editLogic.actions.setScannerValues({ credit_limit: null })
            const estimateLogic = scannerEstimateLogic({ id: 'limited-1' })
            estimateLogic.mount()
            await expectLogic(estimateLogic).toMatchValues({
                creditLimitState: expect.objectContaining({ limit: null, isOn: true }),
            })
            await expectLogic(editLogic).toMatchValues({
                scannerValidationErrors: expect.objectContaining({
                    credit_limit: 'Enter a limit, or turn the limit off',
                }),
            })
        })

        it('Enter on the details step advances rather than failing validation on unseen fields', async () => {
            // A from-scratch scanner has an empty prompt, which only the configure step can fix.
            router.actions.push(urls.replayVisionScannerDetails('new'))
            scannerEditorSceneLogic.actions.setStep('details')
            await expectLogic(logic, () => logic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain(urls.replayVisionScannerConfigure('new'))
        })

        it('Enter on an intermediate step advances instead of saving and leaving the wizard', async () => {
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            router.actions.push(urls.replayVisionScannerDetails('limited-1'))
            await expectLogic(editLogic, () => editLogic.actions.submitScanner()).toFinishAllListeners()
            expect(router.values.location.pathname).toContain(urls.replayVisionScannerConfigure('limited-1'))
        })

        it('strips the form-only toggle from the update payload', async () => {
            let patchedBody: any
            useMocks({
                patch: {
                    '/api/projects/:team/vision/scanners/:id/': async ({ request }: { request: Request }) => {
                        patchedBody = await request.json()
                        return [200, loadedScanner]
                    },
                },
            })
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            // Only the final step persists; earlier ones advance, so save from where the button lives.
            router.actions.push(urls.replayVisionScannerBudget('sid'))
            editLogic.actions.setScannerValues({ credit_limit_enabled: true, credit_limit: 100 })
            await expectLogic(editLogic, () => editLogic.actions.submitScanner()).toDispatchActions(['scannerSaved'])
            expect(patchedBody.credit_limit).toBe(100)
            expect(patchedBody).not.toHaveProperty('credit_limit_enabled')
        })

        it('turns on self-driving with a patch of that one field and keeps the version the save bumped', async () => {
            let patchedBody: any
            useMocks({
                patch: {
                    '/api/projects/:team/vision/scanners/:id/': async ({ request }: { request: Request }) => {
                        patchedBody = await request.json()
                        return [
                            200,
                            {
                                ...loadedScanner,
                                emits_signals: true,
                                scanner_version: 7,
                                updated_at: '2026-09-24T10:00:00Z',
                            },
                        ]
                    },
                },
            })
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            await expectLogic(editLogic, () => editLogic.actions.turnOnSelfDriving()).toDispatchActions([
                'turnOnSelfDrivingSuccess',
            ])
            expect(patchedBody).toEqual({ emits_signals: true })
            expect(editLogic.values.scanner).toMatchObject({ emits_signals: true, scanner_version: 7 })
            expect(editLogic.values.originalScanner).toMatchObject({
                emits_signals: true,
                scanner_version: 7,
                updated_at: '2026-09-24T10:00:00Z',
            })
        })

        it.each([
            ['while capped, a patch of that one field', true, null, { free_only: false }],
            [
                'after the free credits turned it off, it turns on too',
                false,
                'free_credits_used' as const,
                {
                    free_only: false,
                    enabled: true,
                },
            ],
        ])('turns off free credits only %s', async (_name, enabled, disabled_reason, expectedBody) => {
            let patchedBody: any
            useMocks({
                patch: {
                    '/api/projects/:team/vision/scanners/:id/': async ({ request }: { request: Request }) => {
                        patchedBody = await request.json()
                        return [
                            200,
                            {
                                ...loadedScanner,
                                ...patchedBody,
                                disabled_reason: null,
                                limit_reached: false,
                                limit_from_free_credits: false,
                            },
                        ]
                    },
                },
            })
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            editLogic.actions.setScannerValues({
                enabled,
                disabled_reason,
                free_only: true,
                limit_reached: true,
                limit_from_free_credits: true,
            })
            await expectLogic(editLogic, () => editLogic.actions.turnOffFreeOnly()).toDispatchActions([
                'turnOffFreeOnlySuccess',
            ])
            expect(patchedBody).toEqual(expectedBody)
            const running = {
                enabled: true,
                disabled_reason: null,
                free_only: false,
                limit_reached: false,
                limit_from_free_credits: false,
            }
            expect(editLogic.values.scanner).toMatchObject(running)
            expect(editLogic.values.originalScanner).toMatchObject(running)
            expect(editLogic.values.turningOffFreeOnly).toBe(false)
        })

        it('turning a blocked scanner on takes the saved blocker, creator and free-only, not just the flag', async () => {
            const newCreator = {
                id: 99,
                uuid: 'taker',
                distinct_id: 'taker',
                first_name: 'Taker',
                email: 'taker@example.com',
            }
            useMocks({
                patch: {
                    '/api/projects/:team/vision/scanners/:id/': () => [
                        200,
                        {
                            ...loadedScanner,
                            enabled: true,
                            disabled_reason: null,
                            created_by: newCreator,
                            free_only: false,
                        },
                    ],
                },
            })
            await expectLogic(editLogic, () => editLogic.actions.loadScanner()).toFinishAllListeners()
            editLogic.actions.setScannerValues({
                enabled: false,
                disabled_reason: 'creator_lost_access',
                free_only: true,
            })
            await expectLogic(editLogic, () => editLogic.actions.toggleEnabled()).toDispatchActions([
                'toggleEnabledSuccess',
            ])
            const runnable = { enabled: true, disabled_reason: null, created_by: newCreator, free_only: false }
            expect(editLogic.values.scanner).toMatchObject(runnable)
            expect(editLogic.values.originalScanner).toMatchObject(runnable)
        })
    })

    describe('hasUnsavedChanges', () => {
        it('is false when no original scanner is loaded', () => {
            expect(logic.values.hasUnsavedChanges).toBe(false)
        })

        it('is false when current matches original', async () => {
            logic.actions.loadScannerSuccess({
                ...logic.values.scanner!,
                id: 'abc',
                name: 'Loaded',
            })
            await expectLogic(logic).toMatchValues({ hasUnsavedChanges: false })
        })

        it('is true after a form edit', async () => {
            logic.actions.loadScannerSuccess({
                ...logic.values.scanner!,
                id: 'abc',
                name: 'Loaded',
            })
            await expectLogic(logic, () => logic.actions.setScannerValues({ name: 'Edited' })).toMatchValues({
                hasUnsavedChanges: true,
            })
        })
    })

    describe('scannerWatermarkRefreshed', () => {
        // Guards the background watermark refresh against regressing to the full loadScannerSuccess
        // path, which resets the form from the server and refires the observation loads.
        it('advances the sweep watermark without resetting form edits or reloading observations', async () => {
            const observationsLogic = scannerObservationsLogic({ id: 'new' })
            const statsLogic = scannerObservationStatsLogic({ id: 'new' })
            observationsLogic.mount()
            try {
                logic.actions.loadScannerSuccess({ ...logic.values.scanner!, id: 'abc', name: 'Loaded' })
                logic.actions.setScannerValues({ name: 'Edited' })

                const refreshed = { ...logic.values.scanner!, name: 'Loaded', last_swept_at: '2026-08-13T10:00:00Z' }
                // toDispatchActions moves the history pointer past the setup's own setScannerValues first.
                await expectLogic(logic, () => logic.actions.scannerWatermarkRefreshed(refreshed))
                    .toDispatchActions(['scannerWatermarkRefreshed'])
                    .toNotHaveDispatchedActions([
                        'setScannerValues',
                        observationsLogic.actionTypes.loadObservations,
                        statsLogic.actionTypes.loadObservationStats,
                    ])
                expect(logic.values.scanner?.name).toBe('Edited')
                expect(logic.values.scanner?.last_swept_at).toBe('2026-08-13T10:00:00Z')
            } finally {
                observationsLogic.unmount()
            }
        })
    })

    describe('leaveScannerEditor', () => {
        it.each([
            ['the saved scanner’s editor is open', 'scanner-a', urls.replayVision('scanner-a')],
            ['another scanner’s editor is open', 'scanner-b', urls.replayVisionScannerConfigure('scanner-b')],
        ])('when %s', (_, openScannerId, expectedPathname) => {
            router.actions.push(urls.replayVisionScannerConfigure(openScannerId))
            leaveScannerEditor('scanner-a', urls.replayVision('scanner-a'))
            expect(removeProjectIdIfPresent(router.values.location.pathname)).toEqual(expectedPathname)
        })
    })

    describe('shouldGuardScannerNavigation', () => {
        const scannerId = 'abc-123'
        const configure = urls.replayVisionScannerConfigure(scannerId)
        const triggers = urls.replayVisionScannerTriggers(scannerId)
        const template = urls.replayVisionScannerGoal(scannerId)
        const detail = urls.replayVision(scannerId)
        const base = {
            hasUnsavedChanges: true,
            isSubmitting: false,
            hasSavedDraft: false,
            scannerId,
            currentPathname: configure,
        }

        it.each([
            // Nothing to lose, or the editor is mid-submit (save / step advance redirects itself).
            ['no unsaved changes', { ...base, hasUnsavedChanges: false, nextPathname: '/insights' }, false],
            ['mid-submit redirect to detail', { ...base, isSubmitting: true, nextPathname: detail }, false],
            ['edits already saved as a draft', { ...base, hasSavedDraft: true, nextPathname: '/insights' }, false],
            // Moving between the wizard's own steps keeps the same draft mounted.
            ['forward to triggers step', { ...base, nextPathname: triggers }, false],
            ['back to template step', { ...base, currentPathname: triggers, nextPathname: template }, false],
            // Only guard while actually inside this scanner's editor.
            ['not currently in the editor', { ...base, currentPathname: detail, nextPathname: '/insights' }, false],
            // Genuinely leaving the editor with unsaved edits.
            ['out to the detail page', { ...base, nextPathname: detail }, true],
            ['out to an unrelated scene', { ...base, nextPathname: '/insights' }, true],
            ['closing the tab (no next location)', { ...base, nextPathname: undefined }, true],
            [
                'browser back to the previous step',
                { ...base, currentPathname: triggers, browserPathname: `/project/123${configure}` },
                false,
            ],
            ['browser back out to the detail page', { ...base, browserPathname: detail }, true],
            ['closing the tab while the window still shows the step', { ...base, browserPathname: configure }, true],
            [
                'over to a different scanner’s editor',
                { ...base, nextPathname: urls.replayVisionScannerConfigure('other-id') },
                true,
            ],
            // The router stores pathnames with the `/project/:id` prefix; `urls.*` are unprefixed.
            [
                'out to settings from a project-prefixed URL',
                { ...base, currentPathname: `/project/123${triggers}`, nextPathname: '/settings/environment' },
                true,
            ],
            [
                'between steps with project-prefixed URLs',
                { ...base, currentPathname: `/project/123${configure}`, nextPathname: `/project/123${triggers}` },
                false,
            ],
        ])('%s', (_label, params, expected) => {
            expect(shouldGuardScannerNavigation(params)).toBe(expected)
        })
    })

    describe('rebuildExperimentContext', () => {
        it('installs the targeting card from the form targeting', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            logic.actions.setScannerValues({ experiment_targeting: { experiment_id: 7, variant: 'control' } })

            await expectLogic(logic, () => logic.actions.rebuildExperimentContext()).toFinishAllListeners()

            expect(logic.values.experimentContext).toEqual({
                experiment: { id: 7, name: 'Checkout redesign' },
                variantKey: 'control',
            })
        })

        it('does not restore targeting a fresh start discarded while the request was in flight', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            logic.actions.setScannerValues({ experiment_targeting: { experiment_id: 7, variant: 'control' } })

            await expectLogic(logic, () => {
                logic.actions.rebuildExperimentContext()
                // Fires during the in-flight experiment request; resetScanner drops the form targeting.
                wizardLogic.actions.startFromScratch()
            }).toFinishAllListeners()

            expect(logic.values.scanner?.experiment_targeting).toBeFalsy()
            expect(logic.values.experimentContext).toBeNull()
        })

        it('switching experiments drops the old context when the new one fails to load', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/experiments/7/': () => [200, { id: 7, name: 'Checkout redesign' }],
                    '/api/projects/:team/experiments/8/': () => [500, {}],
                },
            })
            logic.actions.setScannerType('experiment')
            await expectLogic(logic, () => logic.actions.setScannerExperiment(7)).toFinishAllListeners()
            expect(logic.values.experimentContext).toMatchObject({ experiment: { id: 7 } })

            await expectLogic(logic, () => logic.actions.setScannerExperiment(8)).toFinishAllListeners()

            expect(logic.values.experimentContext).toBeNull()
        })
    })

    describe('team refresh on tab visibility', () => {
        const setHidden = (hidden: boolean): void => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
            document.dispatchEvent(new Event('visibilitychange'))
        }
        let teamSpy: jest.Mock

        beforeEach(() => {
            teamSpy = jest.fn(() => [200, MOCK_DEFAULT_TEAM])
            useMocks({ get: { '/api/projects/:id': teamSpy } })
            teamLogic.mount()
        })

        afterEach(() => {
            setHidden(false)
        })

        it('refetches the team when the tab becomes visible again, not on mount', async () => {
            expect(teamSpy).not.toHaveBeenCalled()

            setHidden(true)
            setHidden(false)
            await expectLogic(teamLogic).toDispatchActions(['refreshCurrentTeamSuccess'])

            expect(teamSpy).toHaveBeenCalledTimes(1)
        })
    })
})
