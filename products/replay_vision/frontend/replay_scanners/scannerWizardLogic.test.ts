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

import { ScannerModelEnumApi } from '../generated/api.schemas'
import { newScanner } from './newScanner'
import { setUpNewScannerTest } from './newScannerTestUtils'
import { replayScannerLogic } from './replayScannerLogic'
import { readScannerDraft, writeScannerDraft } from './scannerDraft'
import { scannerEditorSceneLogic } from './scannerEditorSceneLogic'
import { scannerEstimateLogic } from './scannerEstimateLogic'
import { scannerWizardLogic } from './scannerWizardLogic'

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
