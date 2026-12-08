import { MOCK_TEAM_ID } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { NodeKind, type RecordingsQuery } from '~/queries/schema/schema-general'

import { ScannerModelEnumApi } from '../generated/api.schemas'
import { visionQuotaLogic } from '../logics/visionQuotaLogic'
import { makeQuota } from '../utils/quotaTestUtils'
import { newScanner } from './newScanner'
import { setUpNewScannerTest } from './newScannerTestUtils'
import { replayFiltersScannerLogic } from './replayFiltersScannerLogic'
import { replayScannerLogic } from './replayScannerLogic'
import { readScannerDraft, writeScannerDraft } from './scannerDraft'
import { scannerEditorSceneLogic } from './scannerEditorSceneLogic'
import { scannerEstimateLogic } from './scannerEstimateLogic'
import type { ScannerHandoffFromFilters } from './scannerHandoffFromFilters'
import {
    consumeScannerHandoffIntent,
    markScannerGoalDraftIntent,
    markScannerHandoffIntent,
} from './scannerHandoffIntent'
import { goalSpendChoice, scannerWizardLogic } from './scannerWizardLogic'

jest.mock('lib/forms/scrollToFormError', () => ({
    scrollToFormError: jest.fn(),
}))

describe('scannerWizardLogic', () => {
    let logic: ReturnType<typeof scannerWizardLogic.build>
    let createSpy: jest.Mock
    let draftSpy: jest.Mock

    beforeEach(() => {
        ;({ createSpy, draftSpy } = setUpNewScannerTest())
        logic = scannerWizardLogic({ id: 'new' })
        logic.mount()
        // The submit handler reads the wizard step from scannerEditorSceneLogic, so mount it too.
        scannerEditorSceneLogic.mount()
    })

    afterEach(() => {
        logic?.unmount()
        scannerEditorSceneLogic.unmount()
    })

    describe('form defaults', () => {
        it('new scanner starts as monitor with empty prompt and default sampling', () => {
            expect(logic.values.scanner).toMatchObject({
                id: 'new',
                name: 'MockHog App + Marketing monitor',
                enabled: true,
                scanner_type: 'monitor',
                scanner_config: { prompt: '' },
                sampling_rate: 0.2,
            })
        })

        it('new scanner seeds its query from a ?filters= deep link', async () => {
            const query = {
                kind: 'RecordingsQuery',
                events: [{ id: '$pageview', name: '$pageview', type: 'events' }],
            }
            router.actions.push(urls.replayVisionScannerConfigure('new'), { filters: JSON.stringify(query) })
            await expectLogic(logic, () => logic.actions.loadScanner()).toMatchValues({
                scanner: expect.objectContaining({ query: expect.objectContaining({ events: query.events }) }),
            })
        })

        it('a ?filters= deep link outranks a saved draft', async () => {
            const query = { kind: 'RecordingsQuery', events: [{ id: '$autocapture', type: 'events' }] }
            writeScannerDraft(teamLogic.values.currentTeamId!, { ...newScanner(), name: 'stale draft' })
            router.actions.push(urls.replayVisionScannerConfigure('new'), { filters: JSON.stringify(query) })
            await expectLogic(logic, () => logic.actions.loadScanner()).toMatchValues({
                scanner: expect.objectContaining({
                    name: newScanner(teamLogic.values.currentTeam?.name).name,
                    query: expect.objectContaining({ events: query.events }),
                }),
            })
        })

        // A crafted or truncated param must not reach the filter UI, which spreads what it gets:
        // a list field holding a string renders one filter per character.
        it.each([
            ['unparseable JSON', 'not-json{'],
            ['a JSON array', '[]'],
            ['a list field that is not a list', '{"kind":"RecordingsQuery","events":"x"}'],
        ])('a ?filters= param carrying %s falls back to the blank wizard', async (_label, filters) => {
            router.actions.push(urls.replayVisionScannerConfigure('new'), { filters })
            await expectLogic(logic, () => logic.actions.loadScanner()).toMatchValues({
                scanner: expect.objectContaining({
                    scanner_type: 'monitor',
                    query: { kind: 'RecordingsQuery' },
                }),
            })
        })

        it('strips the consumed ?filters= param, so a reload does not re-seed over the user edits', async () => {
            const query = { kind: 'RecordingsQuery', events: [{ id: '$pageview', type: 'events' }] }
            router.actions.push(urls.replayVisionScannerConfigure('new'), { filters: JSON.stringify(query) })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            expect(router.values.searchParams.filters).toBeUndefined()
        })

        // The replay filters entry point sends both when the filters scope to an experiment, since
        // exposure can't ride inside the query. Keeping only the experiment would silently widen the
        // scanner to every session; keeping only the filters would drop the experiment entirely.
        it('combines an experiment deep link with a ?filters= query rather than dropping either', async () => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: true })
            useMocks({
                get: { '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }] },
            })
            const query = { kind: 'RecordingsQuery', events: [{ id: '$pageview', type: 'events' }] }
            router.actions.push(urls.replayVisionScannerConfigure('new'), {
                experiment: '7',
                filters: JSON.stringify(query),
            })

            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()

            expect(logic.values.scanner).toMatchObject({
                scanner_type: 'experiment',
                scanner_config: { experiment_id: 7, variants: null },
                experiment_targeting: null,
            })
            expect(logic.values.scanner?.query).toMatchObject({ events: query.events })
            expect(logic.values.scanner?.name).toMatch(/experiment: Checkout redesign$/)
            // The experiment fixes the type, so the wizard offers no other type and no goal step.
            expect(replayScannerLogic({ id: 'new' }).values.lockedToExperimentScanner).toBe(true)
        })
    })

    describe('draftScannerFromGoal', () => {
        it('seeds the form from the AI draft and shows it on the overview', async () => {
            const draft = {
                name: 'User intent',
                description: 'Tags each session by intent.',
                scanner_type: 'classifier',
                scanner_config: { prompt: 'Classify the session by intent.', tags: ['browsing'], multi_label: false },
                rationale: 'A classifier fits because you want the mix of visit intents.',
                query: {
                    kind: 'RecordingsQuery',
                    events: [{ id: 'signed_up', name: 'signed_up', type: 'events', order: 0 }],
                },
            }
            draftSpy.mockReturnValue([200, draft])
            router.actions.push(urls.replayVisionScannerGoal('new'))
            logic.actions.setGoalDraftInput('understand what users come here to do')

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'understand what users come here to do',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(draftSpy).toHaveBeenCalled()
            expect(logic.values.goalDraftInput).toEqual('understand what users come here to do')
            expect(logic.values.scanner).toMatchObject({
                goal: 'understand what users come here to do',
                name: draft.name,
                description: draft.description,
                scanner_type: draft.scanner_type,
                scanner_config: draft.scanner_config,
                query: draft.query,
            })
            // The test router prefixes paths with /project/:id, so match on the suffix.
            expect(router.values.location.pathname).toContain(urls.replayVisionScannerOverview('new'))

            // The rationale stays available for the configure step, until starting from scratch replaces the draft.
            expect(logic.values.goalDraft?.rationale).toEqual(draft.rationale)
            logic.actions.startFromScratch()
            expect(logic.values.goalDraft).toBeNull()
        })

        it('drops the prefilled experiment when the draft scopes another one', async () => {
            // The prefill's name and query would otherwise ride along on a scanner watching the
            // experiment the draft chose, costed against different participants.
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true })
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Signup drop-off',
                    description: 'Watches the signup experiment.',
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Did the user give up signing up?' },
                    rationale: '',
                    scope: {
                        kind: 'experiment',
                        experiment_id: 11,
                        variants: ['control', 'test'],
                        variants_source: 'all_at_creation',
                    },
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'), { experiment: '7' })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            expect(logic.values.linkedExperimentContext).toMatchObject({ experiment: { id: 7 } })

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'how does the signup experiment do',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner?.scope).toMatchObject({ experiment_id: 11 })
            // Named after the draft, not the experiment the wizard was opened from.
            expect(logic.values.scanner?.name).toBe('Signup drop-off')
        })

        it('keeps the experiment the draft scoped, so the budget and the sweep agree', async () => {
            // The drafter sizes sampling and budget against the scoped experiment. Dropping the
            // scope here would sweep every session the filters match at that smaller rate.
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true })
            const scope = {
                kind: 'experiment',
                experiment_id: 11,
                variants: ['control', 'test'],
                variants_source: 'all_at_creation',
            }
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Checkout drop-off',
                    description: 'Watches the checkout experiment.',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Did the user give up in checkout?', length: 'medium' },
                    rationale: 'A summarizer fits the question.',
                    scope,
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'how does the checkout experiment do',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner?.scope).toEqual(scope)
            expect(logic.values.scanner?.experiment_targeting).toBeNull()
        })

        it('holds an experiment draft that names no experiment, rather than scoping it to everything', async () => {
            // A draft that asked for an experiment but carries no id used to fall back to a null
            // scope, which the API stores as "watch every session the filters match". The stub
            // keeps the intent so the editor's validator blocks the save and asks for the experiment.
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true })
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Checkout drop-off',
                    description: 'Watches the checkout experiment.',
                    scanner_type: 'experiment',
                    scanner_config: { prompt: 'Did the user give up in checkout?', length: 'medium' },
                    rationale: 'A summarizer fits the question.',
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'how does the checkout experiment do',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner?.scope).toMatchObject({ kind: 'experiment', experiment_id: null })
        })

        it.each([
            {
                flow: 'free',
                solved: true,
                freeOnly: true,
                sent: { free_only: true },
                expectFree: true,
                creditLimit: null,
            },
            {
                flow: 'budget',
                solved: true,
                freeOnly: false,
                sent: { monthly_credit_budget: 4000 },
                expectFree: false,
                creditLimit: 4000,
            },
            {
                flow: 'free, costing failed',
                solved: false,
                freeOnly: true,
                sent: { free_only: true },
                expectFree: true,
                creditLimit: null,
            },
        ])('sends and applies the spend choice: $flow', async ({ solved, freeOnly, sent, expectFree, creditLimit }) => {
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Overview',
                    description: 'Summarizes sessions.',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Summarize the session.' },
                    rationale: '',
                    query: null,
                    free_only: freeOnly,
                    credit_limit: freeOnly ? null : 4000,
                    ...(solved ? { sampling_rate: 0.5 } : {}),
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'what are users doing?',
                    spend: freeOnly ? { freeOnly: true } : { monthlyCreditBudget: 4000 },
                })
            ).toFinishAllListeners()

            const { request } = (draftSpy.mock.calls as unknown as [{ request: Request }][])[0][0]
            const body = await request.json()
            expect(body).toMatchObject(sent)
            expect('monthly_credit_budget' in body).toBe(!freeOnly)
            expect(!!logic.values.scanner?.free_only).toEqual(expectFree)
            expect(logic.values.scanner?.credit_limit ?? null).toEqual(creditLimit)
        })

        it.each([
            {
                case: 'free credits left',
                mode: 'free' as const,
                left: 800,
                expected: { mode: 'free', spend: { freeOnly: true } },
            },
            {
                case: 'free credits used up',
                mode: 'free' as const,
                left: 0,
                expected: { mode: 'budget', spend: { monthlyCreditBudget: 3000 } },
            },
            {
                case: 'budget chosen',
                mode: 'budget' as const,
                left: 800,
                expected: { mode: 'budget', spend: { monthlyCreditBudget: 3000 } },
            },
            {
                case: 'every credit free',
                mode: 'free' as const,
                left: null,
                expected: { mode: 'budget', spend: { monthlyCreditBudget: 3000 } },
            },
        ])('picks the spend for a goal draft: $case', ({ mode, left, expected }) => {
            const quota = makeQuota({ credit_limit: null, free_monthly_credits: left, credits_used: 0 })
            expect(goalSpendChoice(mode, 3000, quota)).toMatchObject(expected)
        })

        it('keeps the default query (every session) when the draft has no session filter', async () => {
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Overview',
                    description: 'Summarizes sessions.',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Summarize the session.' },
                    rationale: '',
                    query: null,
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'what are users doing?',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner?.query).toEqual({ kind: 'RecordingsQuery' })
        })

        // The experiment is not part of the query, so the form is its only carrier: dropped here, the
        // saved scanner watches every visitor of the drafted pages instead of the participants.
        it.each([
            {
                experimentScanners: true,
                expected: {
                    scanner_type: 'experiment',
                    scanner_config: { prompt: 'Describe the friction.', experiment_id: 11, variants: ['test'] },
                    experiment_targeting: null,
                },
            },
            {
                experimentScanners: false,
                expected: {
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Describe the friction.', length: 'medium' },
                    experiment_targeting: { experiment_id: 11, variant: 'test' },
                },
            },
        ])(
            'carries a drafted experiment scanner onto the form, experiment scanners $experimentScanners',
            async ({ experimentScanners, expected }) => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: experimentScanners,
                })
                draftSpy.mockReturnValue([
                    200,
                    {
                        name: 'New entrypoint friction',
                        description: 'Describes friction in the new entrypoint.',
                        rationale: '',
                        query: null,
                        scanner_type: 'experiment',
                        scanner_config: {
                            prompt: 'Describe the friction.',
                            length: 'medium',
                            experiment_id: 11,
                            variants: ['test'],
                            balance_variants: true,
                        },
                    },
                ])
                router.actions.push(urls.replayVisionScannerGoal('new'))

                await expectLogic(logic, () =>
                    logic.actions.draftScannerFromGoal({
                        goal: 'friction in the new AI entrypoint',
                        spend: { monthlyCreditBudget: 2500 },
                    })
                ).toFinishAllListeners()

                expect(logic.values.scanner).toMatchObject(expected)
            }
        )

        it('lets a drafted scope replace the prefill type, so the save is not refused', async () => {
            // The write guard refuses a scanner holding both a scope and the retired type, on a
            // field the wizard gives the person no way to change.
            featureFlagLogic.actions.setFeatureFlags([], {
                [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: true,
                [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true,
            })
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            const scope = {
                kind: 'experiment',
                experiment_id: 7,
                variants: ['control', 'test'],
                variants_source: 'all_at_creation',
            }
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Billing drop-off',
                    description: 'Watches where people give up.',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Watch for drop-off.', length: 'medium' },
                    rationale: '',
                    query: { kind: 'RecordingsQuery' },
                    scope,
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'), { experiment: '7' })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'where do people give up in billing',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner?.scanner_type).toEqual('summarizer')
            expect(logic.values.scanner?.scope).toEqual(scope)
            expect(logic.values.scanner?.experiment_targeting).toBeNull()
        })

        it('sends the experiment the person picked with a goal-flow draft', async () => {
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'Track the checkout test',
                    spend: { monthlyCreditBudget: 500 },
                    experimentId: 11,
                })
            ).toFinishAllListeners()

            const { request } = (draftSpy.mock.calls as unknown as [{ request: Request }][])[0][0]
            expect(await request.json()).toMatchObject({ monthly_credit_budget: 500, experiment_id: 11 })
        })

        // Until the flag is on for a team, the prefill stays legacy targeting on the drafted type.
        it.each([
            {
                experimentScanners: true,
                expected: {
                    scanner_type: 'experiment',
                    scanner_config: { prompt: 'Watch for drop-off.', experiment_id: 7, variants: null },
                    experiment_targeting: null,
                },
            },
            {
                experimentScanners: false,
                expected: {
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Watch for drop-off.' },
                    experiment_targeting: { experiment_id: 7, variant: null },
                },
            },
        ])(
            'keeps an experiment prefill the AI draft did not name, experiment scanners $experimentScanners',
            async ({ experimentScanners, expected }) => {
                // The experiment cross-sell deep-links an experiment the goal text never mentions. Dropping it
                // here would save a scanner watching every visitor of the drafted pages, not the participants.
                featureFlagLogic.actions.setFeatureFlags([], {
                    [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: experimentScanners,
                })
                useMocks({
                    get: {
                        '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                    },
                })
                draftSpy.mockReturnValue([
                    200,
                    {
                        name: 'Billing drop-off',
                        description: 'Watches where people give up.',
                        scanner_type: 'monitor',
                        scanner_config: { prompt: 'Watch for drop-off.' },
                        rationale: '',
                        query: { kind: 'RecordingsQuery' },
                    },
                ])
                router.actions.push(urls.replayVisionScannerGoal('new'), { experiment: '7' })
                await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
                expect(logic.values.linkedExperimentContext).toMatchObject({ experiment: { id: 7 }, variantKey: null })

                await expectLogic(logic, () =>
                    logic.actions.draftScannerFromGoal({
                        goal: 'where do people give up in billing',
                        spend: { monthlyCreditBudget: 2500 },
                    })
                ).toFinishAllListeners()

                // The mocked experiment stores no test-account setting, which its results read as on.
                expect(logic.values.scanner).toMatchObject({
                    name: 'Billing drop-off: Checkout redesign',
                    query: { kind: 'RecordingsQuery', filter_test_accounts: true },
                    ...expected,
                })
            }
        )

        it('does not carry an experiment picked in the editor into a later starting point', async () => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: true })
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [
                        200,
                        { id: 7, name: 'Checkout redesign', start_date: '2026-09-20T00:00:00Z' },
                    ],
                },
            })
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'Dead ends',
                    description: '',
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Watch for dead ends.' },
                    rationale: '',
                    query: { kind: 'RecordingsQuery' },
                },
            ])
            logic.actions.setScannerType('experiment')
            await expectLogic(logic, () =>
                replayScannerLogic({ id: 'new' }).actions.setScannerExperiment(7)
            ).toFinishAllListeners()
            expect(logic.values.experimentContext).toMatchObject({ experiment: { id: 7 } })
            // The goal step promises to keep watching only a linked experiment.
            expect(logic.values.linkedExperimentContext).toBeNull()
            expect(replayScannerLogic({ id: 'new' }).values.lockedToExperimentScanner).toBe(false)
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'where do people get stuck',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner).toMatchObject({ name: 'Dead ends', scanner_type: 'monitor' })
            expect(logic.values.experimentContext).toBeNull()
        })

        it('drops a stale draft when the user has left the overview mid-request', async () => {
            draftSpy.mockImplementation(() => {
                // Simulate building by hand while the model call is still in flight.
                logic.actions.setScannerValue('name', 'My own scanner')
                router.actions.push(urls.replayVisionScannerConfigure('new'))
                return [
                    200,
                    { name: 'Stale', description: '', scanner_type: 'classifier', scanner_config: { prompt: 'x' } },
                ]
            })
            router.actions.push(urls.replayVisionScannerGoal('new'))

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'understand what users come here to do',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()

            expect(logic.values.scanner).toMatchObject({ name: 'My own scanner', scanner_type: 'monitor' })
            expect(router.values.location.pathname).toContain(urls.replayVisionScannerConfigure('new'))
        })

        it('keeps the form untouched when drafting fails', async () => {
            draftSpy.mockReturnValue([503, { detail: 'model down' }])

            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({ goal: 'find rage clicks', spend: { monthlyCreditBudget: 2500 } })
            )
                .toDispatchActions(['draftScannerFromGoalFailure'])
                .toFinishAllListeners()

            expect(logic.values.goalDraft).toBeNull()
            expect(logic.values.scanner).toMatchObject({
                name: 'MockHog App + Marketing monitor',
                scanner_type: 'monitor',
            })
        })

        // Documented precedence with the ?filters= deep link (a fully built query): filters win,
        // the free-text goal is dropped, regardless of which entry point built the URL.
        it('an explicit ?filters= param outranks the goal prefill and drops it', async () => {
            router.actions.push(urls.replayVisionScannerGoal('new'), {
                filters: JSON.stringify({ kind: 'RecordingsQuery' }),
                goal: 'find rage clicks in checkout',
            })

            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()

            expect(logic.values.goalDraftInput).toEqual('')
            expect(draftSpy).not.toHaveBeenCalled()
        })

        // A ?goal= link (e.g. crafted or shared) must not spend the user's AI allowance on its own;
        // it only prefills the box for an explicit click.
        it('an in-session draft intent starts the draft once, while a ?draft= link never does', async () => {
            router.actions.push(urls.replayVisionScannerGoal('new'), { goal: 'crafted', draft: true })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            expect(draftSpy).not.toHaveBeenCalled()

            markScannerGoalDraftIntent({ goal: 'tell me what to watch' })
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            expect(logic.values.goalDraftInput).toEqual('tell me what to watch')
            expect(draftSpy).toHaveBeenCalledTimes(1)

            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            expect(draftSpy).toHaveBeenCalledTimes(1)
        })

        it('a draft intent from the replay filters drafts against its query and spend, and a retry keeps the query', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture')
            const query: RecordingsQuery = {
                kind: NodeKind.RecordingsQuery,
                filter_test_accounts: true,
                experiment_exposure: { experiment_id: 11, variant: 'test' },
            }
            markScannerGoalDraftIntent({
                goal: 'find rage clicks',
                query,
                spend: { monthlyCreditBudget: 900 },
                source: 'replay_filters',
            })
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({ goal: 'find rage clicks', spend: { monthlyCreditBudget: 900 } })
            ).toFinishAllListeners()

            const bodies = await Promise.all(
                (draftSpy.mock.calls as unknown as [{ request: Request }][]).map(([{ request }]) => request.json())
            )
            expect(bodies).toEqual([
                expect.objectContaining({ query, monthly_credit_budget: 900 }),
                expect.objectContaining({ query }),
            ])
            expect(captureSpy).toHaveBeenCalledWith(
                'replay_vision_scanner_creation_started',
                expect.objectContaining({ creation_method: 'ai', entry_point: 'replay_filters' })
            )
        })

        it('prefills both goal budget inputs at the org free credits until the person edits them', () => {
            const popover = replayFiltersScannerLogic()
            popover.mount()
            visionQuotaLogic.actions.loadQuotaSuccess(makeQuota({ free_monthly_credits: 1000 }))

            const prefilled = [logic.values.goalBudgetInput, popover.values.budget]
            logic.actions.setGoalBudgetInput(4000)
            popover.actions.setBudget(null)

            expect([...prefilled, logic.values.goalBudgetInput, popover.values.budget]).toEqual([
                1000,
                1000,
                4000,
                null,
            ])
            popover.unmount()
        })

        // A click in the consent dialog closes both popovers before the confirm button's own click.
        it.each([
            ['once the person confirms, even after the dialog closes the popovers', true, 1],
            ['never, when the person dismisses before confirming', false, 0],
        ])('a filters draft that waits on AI consent starts %s', async (_, confirmed, drafts) => {
            const popover = replayFiltersScannerLogic()
            popover.mount()
            const handoff = { chosenQuery: { kind: NodeKind.RecordingsQuery } } as ScannerHandoffFromFilters
            popover.actions.setGoal('find rage clicks')
            popover.actions.requestConsent({ freeOnly: true })
            popover.actions.setPopoverOpen(false)
            popover.actions.cancelConsent()
            if (confirmed) {
                popover.actions.confirmConsent(handoff, { freeOnly: true })
            }
            // Past the plain intent's lifetime, as after an SSO reauthentication round trip.
            const clock = jest.spyOn(Date, 'now').mockReturnValue(Date.now() + 5 * 60 * 1000)
            try {
                router.actions.push(urls.replayVisionScannerGoal('new'))
                await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            } finally {
                clock.mockRestore()
            }

            expect(draftSpy).toHaveBeenCalledTimes(drafts)
            popover.unmount()
        })

        // A value the create API rejects would block the save, so it is dropped rather than sent.
        it.each([
            ['a valid slug', 'replay_upsell_player', 'replay_upsell_player'],
            ['an invalid value', 'Replay-Upsell', null],
        ])('an ?entry_point= param with %s reaches the creation-started event', async (_, param, expected) => {
            const captureSpy = jest.spyOn(posthog, 'capture')
            router.actions.push(urls.replayVisionScannerGoal('new'), { entry_point: param })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            logic.actions.startFromScratch()

            expect(captureSpy).toHaveBeenCalledWith(
                'replay_vision_scanner_creation_started',
                expect.objectContaining({ creation_method: 'scratch', entry_point: expected })
            )
            expect(router.values.searchParams.entry_point).toBeUndefined()
        })

        it('a draft intent older than a minute is dropped', async () => {
            const now = Date.now()
            const nowSpy = jest.spyOn(Date, 'now').mockReturnValue(now)
            markScannerGoalDraftIntent({ goal: 'tell me what to watch' })
            nowSpy.mockReturnValue(now + 61_000)
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            nowSpy.mockRestore()

            expect(logic.values.goalDraftInput).toBeFalsy()
            expect(draftSpy).not.toHaveBeenCalled()
        })

        it('a bare ?goal= param prefills the input without auto-starting the draft', async () => {
            router.actions.push(urls.replayVisionScannerGoal('new'), { goal: 'find rage clicks in checkout' })

            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()

            expect(logic.values.goalDraftInput).toEqual('find rage clicks in checkout')
            expect(draftSpy).not.toHaveBeenCalled()
            expect(router.values.searchParams.goal).toBeUndefined()
        })

        // A cross-product entry point (e.g. "scan this error's recordings" in error tracking)
        // hands over a whole prefilled scanner via one-shot sessionStorage, so customer text in
        // the name and prompt never enters the URL. It expresses fresh intent like the experiment
        // deep link, so it outranks a saved draft, but must not delete that draft.
        it('consumes a scanner hand-off: seeds the wizard over a saved draft, one-shot, draft intact', async () => {
            writeScannerDraft(MOCK_TEAM_ID, { ...logic.values.scanner!, name: 'My saved work' })
            markScannerHandoffIntent({
                source: 'error_tracking',
                scanner: {
                    name: 'Error tracking: TypeError',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Watch each recording around the error.', length: 'medium' },
                    query: {
                        kind: NodeKind.RecordingsQuery,
                        events: [{ id: '$exception', name: '$exception', type: 'events' }],
                    },
                    sampling_rate: 1.0,
                    credit_limit: 5000,
                    credit_limit_enabled: true,
                },
            })
            router.actions.push(urls.replayVisionScannerOverview('new'))

            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()

            expect(logic.values.scanner).toMatchObject({
                name: 'Error tracking: TypeError',
                scanner_type: 'summarizer',
                scanner_config: { prompt: 'Watch each recording around the error.', length: 'medium' },
                query: expect.objectContaining({ events: [expect.objectContaining({ id: '$exception' })] }),
                sampling_rate: 1.0,
                credit_limit: 5000,
                credit_limit_enabled: true,
            })
            expect(consumeScannerHandoffIntent()).toBeNull()
            expect(readScannerDraft(MOCK_TEAM_ID)?.scanner.name).toEqual('My saved work')
        })
    })

    describe('new scanner draft', () => {
        beforeEach(() => {
            teamLogic.mount()
        })

        it('restores drafted values when the wizard remounts, still diverging from the saved scanner', async () => {
            logic.actions.setScannerValues({ name: 'Half done', scanner_config: { prompt: 'Find rage clicks' } })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.scanner?.name).toBe('Half done')
            expect(replayScannerLogic({ id: 'new' }).values.hasUnsavedChanges).toBe(true)
        })

        it('restores a draft saved under the storage key the wizard used before it had its own logic', async () => {
            localStorage.setItem(
                'replay-vision.new-scanner-draft',
                JSON.stringify({
                    version: 1,
                    teamId: MOCK_TEAM_ID,
                    savedAt: Date.now(),
                    scanner: { ...newScanner(), name: 'Saved before the split' },
                    provenance: { creationMethod: 'ai', goalDraftBaseline: null },
                })
            )
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.scanner?.name).toBe('Saved before the split')
            expect(logic.values.scannerDraftSavedAt).not.toBeNull()
            expect(logic.values.creationMethod).toBe('ai')
        })

        it('restores an on-but-empty credit limit across a remount, so the save stays blocked', async () => {
            logic.actions.setScannerValues({ credit_limit_enabled: true, credit_limit: null })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            const estimateLogic = scannerEstimateLogic({ id: 'new' })
            estimateLogic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(estimateLogic.values.creditLimitState).toMatchObject({ limit: null, isOn: true })
            expect(replayScannerLogic({ id: 'new' }).values.scannerValidationErrors).toMatchObject({
                credit_limit: 'Enter a limit, or turn the limit off',
            })
        })

        it.each([
            ['scannerSaved', () => logic.actions.scannerSaved(logic.values.scanner!)],
            ['startFromScratch', () => logic.actions.startFromScratch()],
            ['discardScannerDraft', () => logic.actions.discardScannerDraft()],
        ])('clears the draft on %s', async (_label, act) => {
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Drafted' })
            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
            act()
            expect(readScannerDraft(teamId)).toBeNull()
        })

        it('persists a type switch, so a reload does not restore the old type', async () => {
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.actions.setScannerType('summarizer')
            expect(readScannerDraft(teamId)?.scanner.scanner_type).toBe('summarizer')
        })

        it('keeps the draft on resetScanner, so leaving the editor stays resumable', async () => {
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.actions.resetScanner()
            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
        })

        it('preserves an existing draft when the wizard is entered from an experiment deep link', async () => {
            // A deep link prefills a fresh scanner but must not wipe the draft the user already has;
            // the prefill runs under restoringDraft so persistDraft can't clear it.
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Drafted' })
            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
            logic.unmount()

            router.actions.push(urls.replayVisionScannerConfigure('new'), { experiment: '7' })
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
        })

        it('keeps an experiment entry locked when its draft is resumed', async () => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: true })
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id/': () => [200, { id: 7, name: 'Checkout redesign' }],
                },
            })
            router.actions.push(urls.replayVisionScannerDetails('new'), { experiment: '7' })
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            logic.actions.setScannerValues({ name: 'Checkout scan' })
            expect(replayScannerLogic({ id: 'new' }).values.lockedToExperimentScanner).toBe(true)
            logic.unmount()

            // A plain entry resumes the draft, so only the stored link can restore the lock.
            router.actions.push(urls.replayVisionScannerDetails('new'))
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.scanner).toMatchObject({ name: 'Checkout scan', scanner_type: 'experiment' })
            expect(replayScannerLogic({ id: 'new' }).values.lockedToExperimentScanner).toBe(true)
        })

        it('preserves an existing draft when the wizard is entered from a ?filters= deep link', async () => {
            // The prefill outranks the draft for this entry but must not delete it; without the
            // restoringDraft guard, persistDraft sees scanner === originalScanner and clears it.
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Drafted' })
            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
            logic.unmount()

            const query = { kind: 'RecordingsQuery', events: [{ id: '$pageview', type: 'events' }] }
            router.actions.push(urls.replayVisionScannerConfigure('new'), { filters: JSON.stringify(query) })
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(readScannerDraft(teamId)?.scanner.name).toBe('Drafted')
        })

        it('discards back to the loaded baseline, so the leave guard stays disarmed', async () => {
            router.actions.push(urls.replayVisionScannerGoal('new'), { template: 'dead_end' })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            const baseline = logic.values.scanner!.name

            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.actions.discardScannerDraft()
            expect(logic.values.scanner!.name).toBe(baseline)
            expect(replayScannerLogic({ id: 'new' }).values.hasUnsavedChanges).toBe(false)
        })

        it('does not restamp the draft when restoring it, so it still ages out', async () => {
            const teamId = teamLogic.values.currentTeamId!
            logic.actions.setScannerValues({ name: 'Half done' })
            const savedAt = readScannerDraft(teamId)!.savedAt
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(readScannerDraft(teamId)!.savedAt).toBe(savedAt)
        })

        it('announces the draft on the way out, once an edit has been saved', async () => {
            const info = jest.spyOn(lemonToast, 'info')
            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.unmount()
            expect(info).toHaveBeenCalledWith(
                'Draft saved',
                expect.objectContaining({ button: expect.objectContaining({ label: 'Resume' }) })
            )
            info.mockRestore()
        })

        // Leaving mid-wizard is routine (the recordings step links out to settings), so resuming has to
        // land where the work was. Always returning to the first step reads as having lost the later ones.
        it('resumes on the step the last edit was made on', async () => {
            const info = jest.spyOn(lemonToast, 'info')
            const editorLogic = scannerEditorSceneLogic()
            editorLogic.mount()
            try {
                editorLogic.actions.setStep('budget')
                logic.actions.setScannerValues({ name: 'Drafted' })
                logic.unmount()

                info.mock.calls[0][1]?.button?.action?.()
                expect(router.values.location.pathname).toContain(urls.replayVisionScannerBudget('new'))
            } finally {
                info.mockRestore()
                editorLogic.unmount()
                router.actions.push(urls.replayVision())
            }
        })

        it('stays quiet on the way out when the draft was only restored', async () => {
            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            const info = jest.spyOn(lemonToast, 'info')
            logic.unmount()
            expect(info).not.toHaveBeenCalled()
            info.mockRestore()
        })

        it('clears a resumed draft when its edits are undone back to the starting point', async () => {
            const teamId = teamLogic.values.currentTeamId!
            const original = logic.values.scanner!.name
            logic.actions.setScannerValues({ name: 'Drafted' })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setScannerValues({ name: original })
            expect(readScannerDraft(teamId)).toBeNull()
        })
    })

    describe('creation path telemetry', () => {
        // Both paths end on the same created event, so these captures are the only path marker.
        it('starting from scratch reports the scratch path', () => {
            const captureSpy = jest.spyOn(posthog, 'capture')
            logic.actions.startFromScratch()
            expect(captureSpy).toHaveBeenCalledWith('replay_vision_scanner_creation_started', {
                creation_method: 'scratch',
                template_key: null,
                entry_point: null,
            })
        })

        it.each([
            ['a typed goal with free credits', undefined, null, true, 'free'],
            ['a goal starter with a budget', 'dead_end', 'dead_end', false, 'budget'],
        ])(
            'drafting from %s reports the AI path without the goal text',
            async (_, templateKey, reportedKey, freeOnly, spendMode) => {
                const captureSpy = jest.spyOn(posthog, 'capture')
                await expectLogic(logic, () => {
                    logic.actions.draftScannerFromGoal({
                        goal: '  find users who get stuck  ',
                        spend: freeOnly ? { freeOnly: true } : { monthlyCreditBudget: 2500 },
                        templateKey,
                    })
                }).toFinishAllListeners()
                expect(captureSpy).toHaveBeenCalledWith('replay_vision_scanner_creation_started', {
                    creation_method: 'ai',
                    template_key: reportedKey,
                    entry_point: null,
                    query_pinned: false,
                    spend_mode: spendMode,
                    goal_length: 'find users who get stuck'.length,
                })
            }
        )

        it('the last path taken is what the save reports', async () => {
            // Each of these replaces the form, so someone who drafts with AI and then starts from
            // scratch saved a hand-built scanner. Reporting the first path would credit the AI flow
            // with a scanner it did not produce.
            await expectLogic(logic, () => {
                logic.actions.draftScannerFromGoal({
                    goal: 'find users who get stuck',
                    spend: { monthlyCreditBudget: 2500 },
                })
            }).toFinishAllListeners()
            expect(logic.values.creationMethod).toEqual('ai')

            logic.actions.startFromScratch()
            expect(logic.values.creationMethod).toEqual('scratch')
        })

        it.each([
            ['saved as drafted', {}, false, []],
            [
                'saved with an edited prompt and model',
                {
                    scanner_config: {
                        prompt: 'Did the visitor browse or buy?',
                        tags: ['browsing'],
                        multi_label: false,
                    },
                    model: ScannerModelEnumApi.Gemini38Flash,
                },
                true,
                ['prompt', 'model'],
            ],
            [
                'saved with a changed experiment variant',
                { experiment_targeting: { experiment_id: 7, variant: 'test' } },
                true,
                ['query'],
            ],
        ])('an AI draft %s reports what the person changed before create', async (_, edits, edited, changes) => {
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'User intent',
                    description: 'Tags each session by intent.',
                    scanner_type: 'classifier',
                    scanner_config: {
                        prompt: 'Classify the session by intent.',
                        tags: ['browsing'],
                        multi_label: false,
                    },
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'why do people visit',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()
            logic.actions.setScannerValues(edits)
            scannerEditorSceneLogic.actions.setStep('overview')
            const captureSpy = jest.spyOn(posthog, 'capture')

            await expectLogic(logic, () =>
                replayScannerLogic({ id: 'new' }).actions.submitScanner()
            ).toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledTimes(1)
            expect(captureSpy).toHaveBeenCalledWith('replay_vision_scanner_draft_saved', {
                scanner_id: 'created-scanner',
                draft_edited: edited,
                draft_changes: changes,
                drafted_scanner_type: 'classifier',
                scanner_type: 'classifier',
                entry_point: null,
            })
        })

        it('an AI draft resumed after a reload still reports its changes', async () => {
            draftSpy.mockReturnValue([
                200,
                {
                    name: 'User intent',
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Did the visitor buy?' },
                },
            ])
            router.actions.push(urls.replayVisionScannerGoal('new'))
            await expectLogic(logic, () =>
                logic.actions.draftScannerFromGoal({
                    goal: 'why do people visit',
                    spend: { monthlyCreditBudget: 2500 },
                })
            ).toFinishAllListeners()
            logic.actions.setScannerValues({ scanner_config: { prompt: 'Did the visitor buy twice?' } })
            logic.unmount()
            logic = scannerWizardLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic, () => logic.actions.loadScanner()).toFinishAllListeners()
            scannerEditorSceneLogic.actions.setStep('overview')
            const captureSpy = jest.spyOn(posthog, 'capture')

            await expectLogic(logic, () =>
                replayScannerLogic({ id: 'new' }).actions.submitScanner()
            ).toFinishAllListeners()

            expect(captureSpy).toHaveBeenCalledWith(
                'replay_vision_scanner_draft_saved',
                expect.objectContaining({ draft_edited: true, draft_changes: ['prompt'] })
            )
        })
    })
})
