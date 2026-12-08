import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    StaffFlagEvaluationsModeMutationApi,
    StaffOrganizationModeChangeApi,
    StaffTeamConfigMutationApi,
} from '../generated/api.schemas'
import { featureFlagsStaffToolsLogic, parseFlagLimit, StaffTeamResult } from './featureFlagsStaffToolsLogic'

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { success: jest.fn(), warning: jest.fn(), error: jest.fn() },
}))

const TEAM: StaffTeamResult = {
    id: 5,
    name: 'Acme',
    api_token: 'phc_acme',
    organization_id: 'org-uuid',
    organization_name: 'Acme Org',
    project_id: 5,
    // Null marks a project root, which is the team the flag limit can be set on.
    parent_team_id: null,
}

describe('featureFlagsStaffToolsLogic', () => {
    let logic: ReturnType<typeof featureFlagsStaffToolsLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        useMocks({
            get: {
                '/api/feature_flags_staff_teams': { results: [TEAM] },
                '/api/feature_flags_staff_cache': { results: [] },
                '/api/feature_flags_staff_cache/warm_run': { run: null },
            },
        })
        initKeaTests()
        logic = featureFlagsStaffToolsLogic()
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    describe('team-admin deep link', () => {
        it('seeds and resolves a team from the team-admin deep link', async () => {
            router.actions.push('/feature-flags/staff?team_id=5')
            await expectLogic(logic).toDispatchActions(['seedTeamFromDeepLink', 'searchTeams', 'searchTeamsSuccess'])
            await expectLogic(logic).toMatchValues({
                selectedTeamIds: [5],
                selectedTeams: [TEAM],
            })
        })

        it('loads cache status for the deep-linked team without a manual refresh', async () => {
            useMocks({
                get: {
                    '/api/feature_flags_staff_teams': { results: [TEAM] },
                    '/api/feature_flags_staff_cache': {
                        results: [
                            {
                                team_id: 5,
                                evaluation: { source: 'redis', flag_count: 3 },
                                definitions: { source: 'redis', flag_count: 3 },
                            },
                        ],
                    },
                },
            })

            router.actions.push('/feature-flags/staff?team_id=5')
            await expectLogic(logic).toDispatchActions(['seedTeamFromDeepLink', 'loadCacheStatusSuccess'])
            await expectLogic(logic).toMatchValues({
                cacheStatusByTeamId: {
                    5: {
                        team_id: 5,
                        evaluation: { source: 'redis', flag_count: 3 },
                        definitions: { source: 'redis', flag_count: 3 },
                    },
                },
            })
        })

        it('does not re-seed a team after it has been manually deselected', async () => {
            router.actions.push('/feature-flags/staff?team_id=5')
            await expectLogic(logic).toDispatchActions(['seedTeamFromDeepLink', 'searchTeamsSuccess'])

            logic.actions.setSelectedTeamIds([])
            // Simulates urlToAction re-running with the same URL, e.g. browser back/forward.
            router.actions.push('/feature-flags/staff?team_id=5')

            await expectLogic(logic).toMatchValues({ selectedTeamIds: [] })
        })
    })

    describe('cache mutations', () => {
        const MUTATION_CASES = [
            {
                label: 'rebuildCache',
                run: () => logic.actions.rebuildCache({ caches: ['evaluation'] }),
                url: '/api/feature_flags_staff_cache/rebuild',
                successAction: 'rebuildCacheSuccess',
                failureAction: 'rebuildCacheFailure',
            },
            {
                label: 'clearCache',
                run: () => logic.actions.clearCache({ caches: ['evaluation'] }),
                url: '/api/feature_flags_staff_cache/clear',
                successAction: 'clearCacheSuccess',
                failureAction: 'clearCacheFailure',
            },
        ]

        beforeEach(() => {
            logic.actions.setSelectedTeamIds([5])
        })

        it.each(MUTATION_CASES)(
            '$label shows a success toast and reloads status when nothing is missing',
            async ({ run, url, successAction }) => {
                useMocks({ post: { [url]: { not_found_team_ids: [] } } })

                run()
                await expectLogic(logic).toDispatchActions([successAction, 'loadCacheStatus'])
                expect(lemonToast.success).toHaveBeenCalled()
                expect(lemonToast.warning).not.toHaveBeenCalled()
            }
        )

        it.each(MUTATION_CASES)(
            '$label shows a warning toast when some team ids are not found',
            async ({ run, url, successAction }) => {
                useMocks({ post: { [url]: { not_found_team_ids: [999] } } })

                run()
                await expectLogic(logic).toDispatchActions([successAction, 'loadCacheStatus'])
                expect(lemonToast.warning).toHaveBeenCalled()
                expect(lemonToast.success).not.toHaveBeenCalled()
            }
        )

        it.each(MUTATION_CASES)('$label shows an error toast on failure', async ({ run, url, failureAction }) => {
            useMocks({ post: { [url]: () => [500, {}] } })

            run()
            await expectLogic(logic).toDispatchActions([failureAction])
            expect(lemonToast.error).toHaveBeenCalled()
        })
    })

    describe('cache entry viewer', () => {
        it('fetches the entry for the requested team and cache, keyed by team_id and cache', async () => {
            useMocks({
                get: {
                    '/api/feature_flags_staff_cache/entry': ({ request }) => {
                        const params = new URL(request.url).searchParams
                        return [
                            200,
                            {
                                team_id: Number(params.get('team_id')),
                                cache: params.get('cache'),
                                source: 'redis',
                                data: { flags: [] },
                            },
                        ]
                    },
                },
            })

            logic.actions.viewCacheEntry({ teamId: 5, cache: 'definitions' })
            await expectLogic(logic)
                .toDispatchActions(['viewCacheEntrySuccess'])
                .toMatchValues({
                    viewingCacheEntry: { teamId: 5, cache: 'definitions' },
                    cacheEntry: { team_id: 5, cache: 'definitions', source: 'redis', data: { flags: [] } },
                })
        })

        it('clears the viewed entry on close', async () => {
            useMocks({ get: { '/api/feature_flags_staff_cache/entry': { team_id: 5, cache: 'evaluation' } } })

            logic.actions.viewCacheEntry({ teamId: 5, cache: 'evaluation' })
            await expectLogic(logic).toDispatchActions(['viewCacheEntrySuccess'])

            logic.actions.closeCacheEntryModal()
            expectLogic(logic).toMatchValues({ viewingCacheEntry: null })
        })

        it('shows an error toast and closes the modal on failure', async () => {
            useMocks({ get: { '/api/feature_flags_staff_cache/entry': () => [404, {}] } })

            logic.actions.viewCacheEntry({ teamId: 5, cache: 'evaluation' })
            await expectLogic(logic).toDispatchActions(['viewCacheEntryFailure'])
            expect(lemonToast.error).toHaveBeenCalled()
            expectLogic(logic).toMatchValues({ viewingCacheEntry: null })
        })
    })

    describe('warm-all run status', () => {
        const WARM_RUN = {
            run_id: 'run-1',
            state: 'running',
            scope: 'teams_with_flags',
            total: 100,
            processed: 40,
            successful: 39,
            failed: 1,
            last_team_id: 4321,
            started_at: '2026-07-09T00:00:00+00:00',
            updated_at: '2026-07-09T00:10:00+00:00',
            is_stale: false,
            cancel_requested: false,
        }

        it('unwraps the run from the status endpoint response', async () => {
            // Let the mount-time load (mocked as { run: null }) settle first so the
            // assertion below unambiguously matches the reload with the new mock.
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])
            useMocks({ get: { '/api/feature_flags_staff_cache/warm_run': { run: WARM_RUN } } })

            await expectLogic(logic, () => {
                logic.actions.loadWarmRun()
            })
                .toDispatchActions(['loadWarmRun', 'loadWarmRunSuccess'])
                .toMatchValues({ warmRun: WARM_RUN })
        })

        it('reads an absent run as null, not as the wrapper object', async () => {
            logic.actions.loadWarmRun()
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess']).toMatchValues({ warmRun: null })
        })

        it('refetches status after a cancel request so the UI reflects it promptly', async () => {
            useMocks({
                post: {
                    '/api/feature_flags_staff_cache/warm_run/cancel': { run_id: 'run-1', cancel_requested: true },
                },
            })

            logic.actions.cancelWarmRun()
            await expectLogic(logic).toDispatchActions(['cancelWarmRunSuccess', 'loadWarmRun'])
            expect(lemonToast.success).toHaveBeenCalled()
        })

        it('shows an error toast when the cancel request fails', async () => {
            useMocks({ post: { '/api/feature_flags_staff_cache/warm_run/cancel': () => [400, {}] } })

            logic.actions.cancelWarmRun()
            await expectLogic(logic).toDispatchActions(['cancelWarmRunFailure'])
            expect(lemonToast.error).toHaveBeenCalled()
        })

        it('polls at the active cadence while a run is live, and falls back to idle otherwise', async () => {
            // Let the mount-time load (mocked as { run: null }, idle cadence) settle first.
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])

            useMocks({ get: { '/api/feature_flags_staff_cache/warm_run': { run: WARM_RUN } } })
            logic.actions.loadWarmRun()
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])
            expect(logic.cache.warmRunPollMs).toEqual(5000)

            // A stale "running" run is treated as idle, same as a completed/cancelled one.
            useMocks({ get: { '/api/feature_flags_staff_cache/warm_run': { run: { ...WARM_RUN, is_stale: true } } } })
            logic.actions.loadWarmRun()
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])
            expect(logic.cache.warmRunPollMs).toEqual(30000)
        })

        it('falls back to the idle poll cadence when a status fetch fails', async () => {
            // Let the mount-time load (mocked as { run: null }) settle first so it can't race
            // with the loads below.
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])

            // Put the poller into the active cadence first, so a no-op failure handler would be
            // observable (staying at 5000) instead of masked by the idle default from mount.
            useMocks({ get: { '/api/feature_flags_staff_cache/warm_run': { run: WARM_RUN } } })
            logic.actions.loadWarmRun()
            await expectLogic(logic).toDispatchActions(['loadWarmRunSuccess'])
            expect(logic.cache.warmRunPollMs).toEqual(5000)

            useMocks({ get: { '/api/feature_flags_staff_cache/warm_run': () => [500, {}] } })
            logic.actions.loadWarmRun()
            await expectLogic(logic).toDispatchActions(['loadWarmRunFailure'])
            expect(logic.cache.warmRunPollMs).toEqual(30000)
        })
    })

    describe('team search loader', () => {
        it('does not query below the minimum search length', async () => {
            logic.actions.searchTeams({ query: 'a' })
            await expectLogic(logic).toDispatchActions(['searchTeamsSuccess']).toMatchValues({ teamSearchResults: [] })
        })

        it('returns results and records display info for a real query', async () => {
            logic.actions.searchTeams({ query: 'Acme' })
            await expectLogic(logic)
                .toDispatchActions(['searchTeamsSuccess'])
                .toMatchValues({ teamSearchResults: [TEAM], knownTeams: { 5: TEAM } })
        })
    })

    describe('team config', () => {
        const TEAM_CONFIG_URL = '/api/feature_flags_staff_team_config'
        const SET_URL = '/api/feature_flags_staff_team_config/set'

        it('loads team config alongside cache status when the team selection changes', async () => {
            useMocks({
                get: { [TEAM_CONFIG_URL]: { results: [{ team_id: 5, minimal_flag_called_events: true }] } },
            })

            logic.actions.setSelectedTeamIds([5])
            await expectLogic(logic).toDispatchActionsInAnyOrder([
                'loadCacheStatus',
                'loadTeamConfig',
                'loadTeamConfigSuccess',
            ])
            await expectLogic(logic).toMatchValues({
                teamConfigByTeamId: { 5: { team_id: 5, minimal_flag_called_events: true } },
            })
        })

        it('setMinimalFlagCalledEvents updates teamConfigByTeamId and shows a success toast', async () => {
            useMocks({
                get: { [TEAM_CONFIG_URL]: { results: [{ team_id: 5, minimal_flag_called_events: false }] } },
                post: { [SET_URL]: { team_id: 5, minimal_flag_called_events: true } },
            })

            // The switch only renders once its row has loaded, so seed the selection first —
            // the mutation reducer patches an existing row in place, it doesn't add a new one.
            logic.actions.setSelectedTeamIds([5])
            await expectLogic(logic).toDispatchActions(['loadTeamConfigSuccess'])

            logic.actions.setMinimalFlagCalledEvents(5, true)
            // setMinimalFlagCalledEvents is a plain listener (not kea-loaders), since the
            // auto-generated Failure action wouldn't carry the team_id needed to clear the
            // right row's pending state on failure. teamConfigMutationSucceeded/Settled are the
            // actions it dispatches instead of the usual Success/Failure pair.
            await expectLogic(logic).toDispatchActions(['teamConfigMutationSucceeded', 'teamConfigMutationSettled'])

            expect(lemonToast.success).toHaveBeenCalled()
            await expectLogic(logic).toMatchValues({
                pendingTeamConfigTeamIds: [],
                teamConfigByTeamId: { 5: { team_id: 5, minimal_flag_called_events: true } },
            })
        })

        it('shows an error toast and leaves the value unchanged on failure', async () => {
            useMocks({
                get: { [TEAM_CONFIG_URL]: { results: [{ team_id: 5, minimal_flag_called_events: false }] } },
                post: { [SET_URL]: () => [500, {}] },
            })

            // Seed a known-good value first so a no-op failure is verifiably "unchanged", not just
            // absent. loadTeamConfig() alone would no-op: the loader bails out when
            // selectedTeamIds is empty, so the selection must be set first.
            logic.actions.setSelectedTeamIds([5])
            await expectLogic(logic).toDispatchActions(['loadTeamConfigSuccess'])

            logic.actions.setMinimalFlagCalledEvents(5, true)
            // No teamConfigMutationSucceeded on failure — only the settle action fires, clearing
            // the pending row.
            await expectLogic(logic).toDispatchActions(['teamConfigMutationSettled'])

            expect(lemonToast.error).toHaveBeenCalled()
            await expectLogic(logic).toMatchValues({
                pendingTeamConfigTeamIds: [],
                teamConfigByTeamId: { 5: { team_id: 5, minimal_flag_called_events: false } },
            })
        })

        it("surfaces the server's reason when the write is rejected", async () => {
            // The endpoint refuses an override on an environment team, and the dialog's numeric
            // bounds can't catch that. A bare `catch` would replace this with the generic failure
            // message, leaving the operator no way to tell a refusal from a network blip.
            useMocks({
                post: {
                    [SET_URL]: () => [
                        400,
                        { type: 'validation_error', code: 'invalid', detail: 'Team 5 is an environment of project 3.' },
                    ],
                },
            })

            logic.actions.setMaxFeatureFlagsOverride(5, 500)
            await expectLogic(logic).toDispatchActions(['teamConfigMutationSettled'])

            expect(lemonToast.error).toHaveBeenCalledWith('Team 5 is an environment of project 3.')
        })

        it('only sends one mutation request when double-submitted for the same team', async () => {
            const handleSet = jest.fn(() => [200, { team_id: 5, minimal_flag_called_events: true }])
            useMocks({ post: { [SET_URL]: handleSet } })

            // Both dispatches happen before either mocked request resolves, exercising the
            // double-submit guard rather than two sequential, already-settled calls.
            await expectLogic(logic, () => {
                logic.actions.setMinimalFlagCalledEvents(5, true)
                logic.actions.setMinimalFlagCalledEvents(5, true)
            }).toFinishAllListeners()

            expect(handleSet).toHaveBeenCalledTimes(1)
        })

        it.each([
            ['setMaxFeatureFlagsOverride', 'max_feature_flags_override', 500],
            ['setMaxFeatureFlagsOverride', 'max_feature_flags_override', null],
            ['setMaxArchivedFeatureFlagsOverride', 'max_archived_feature_flags_override', 500],
            ['setMaxArchivedFeatureFlagsOverride', 'max_archived_feature_flags_override', null],
        ] as const)('%s sends only %s (%p)', async (action, field, override) => {
            let lastBody: StaffTeamConfigMutationApi | undefined
            useMocks({
                // Seeded with the full row so the response below is a genuinely partial one, and
                // the merge has something to preserve.
                get: {
                    [TEAM_CONFIG_URL]: {
                        results: [
                            {
                                team_id: 5,
                                minimal_flag_called_events: true,
                                max_feature_flags_override: null,
                                effective_max_feature_flags: 2000,
                                feature_flag_count: 7,
                                max_archived_feature_flags_override: null,
                                effective_max_archived_feature_flags: 5000,
                                archived_feature_flag_count: 3,
                            },
                        ],
                    },
                },
                post: {
                    [SET_URL]: async ({ request }: { request: Request }) => {
                        lastBody = await request.json()
                        return [200, { team_id: 5, [field]: override }]
                    },
                },
            })

            logic.actions.setSelectedTeamIds([5])
            await expectLogic(logic).toDispatchActions(['loadTeamConfigSuccess'])

            logic.actions[action](5, override)
            // Drives the pencil button's loading state and disabledReason while the write is in
            // flight; without it staff get no feedback on a click that issues a request.
            expect(logic.values.pendingTeamConfigTeamIds).toEqual([5])
            await expectLogic(logic).toDispatchActions(['teamConfigMutationSucceeded', 'teamConfigMutationSettled'])
            expect(logic.values.pendingTeamConfigTeamIds).toEqual([])

            // Sending a stale minimal_flag_called_events alongside the limit would silently
            // revert a concurrent staff change to that setting, which is why the backend takes
            // partial updates and each mutation sends only the field it owns.
            expect(lastBody).toEqual({ team_id: 5, [field]: override })
            // The fields the response omits keep the values list() fetched. Replacing the row
            // instead of merging would blank the whole Flag limit cell to "Loading…" after a save.
            expect(logic.values.teamConfigByTeamId[5]).toEqual({
                team_id: 5,
                minimal_flag_called_events: true,
                max_feature_flags_override: null,
                effective_max_feature_flags: 2000,
                feature_flag_count: 7,
                max_archived_feature_flags_override: null,
                effective_max_archived_feature_flags: 5000,
                archived_feature_flag_count: 3,
                [field]: override,
            })
        })

        it('only allows one request in flight per team across both mutations', async () => {
            const handleSet = jest.fn(() => [200, { team_id: 5, minimal_flag_called_events: true }])
            useMocks({ post: { [SET_URL]: handleSet } })

            // Two separate in-flight guards, one per mutation, would let a switch toggle and a
            // limit save fly concurrently for one team. Each response carries the whole row, so
            // whichever landed second would clobber the other's field.
            await expectLogic(logic, () => {
                logic.actions.setMinimalFlagCalledEvents(5, true)
                logic.actions.setMaxFeatureFlagsOverride(5, 500)
            }).toFinishAllListeners()

            expect(handleSet).toHaveBeenCalledTimes(1)
        })
    })

    describe('flag evaluations mode', () => {
        const MODE_URL = '/api/feature_flags_staff_team_config/set_flag_evaluations_mode'

        it('previews the request as a dry run, then applies the same request', async () => {
            const bodies: StaffFlagEvaluationsModeMutationApi[] = []
            // Four organizations move, one of them down from mode 2. One stays above the mode on mode 2,
            // and one is already on it. A summary that reads the wrong field, or counts every unchanged
            // organization as left above or lowered, or counts an unchanged organization's experiments, fails.
            const organizations: StaffOrganizationModeChangeApi[] = (
                [
                    [0, true, false, 2],
                    [0, true, false, 0],
                    [0, true, false, 0],
                    [2, true, false, 0],
                    [2, false, true, 3],
                    [1, false, false, 0],
                ] as const
            ).map(([currentMode, changed, leftAboveMode, experimentsNeedingFlagCalls], index) => ({
                organization_id: `org-${index}`,
                organization_name: `Org ${index}`,
                team_count: 2,
                running_experiments_needing_flag_calls_in_events: experimentsNeedingFlagCalls,
                current_mode: currentMode,
                target_mode: 1,
                current_keeps_events_writes: false,
                target_keeps_events_writes: false,
                changed,
                left_above_mode: leftAboveMode,
            }))
            useMocks({
                post: {
                    [MODE_URL]: async ({ request }: { request: Request }) => {
                        const body: StaffFlagEvaluationsModeMutationApi = await request.json()
                        bodies.push(body)
                        return [
                            200,
                            { flag_evaluations_mode: body.flag_evaluations_mode, dry_run: body.dry_run, organizations },
                        ]
                    },
                },
            })
            logic.actions.searchTeams({ query: 'Acme' })
            await expectLogic(logic).toDispatchActions(['searchTeamsSuccess'])
            // Team 99 stands in for a deep-linked team whose search result never arrived. The request
            // must still send it, so the write covers its organization.
            logic.actions.setSelectedTeamIds([5, 99])

            logic.actions.openFlagEvaluationsModeModal()
            await expectLogic(logic).toDispatchActions(['loadFlagEvaluationsModePreviewSuccess'])
            // Only a move to mode 2 stops these experiments, so the mode 1 preview warns about none.
            expect(logic.values.flagEvaluationsModePreviewSummary?.experimentsNeedingFlagCallsInEvents).toBe(0)
            logic.actions.setFlagEvaluationsModeRequest({ mode: 2, keepWritingFlagCallsToEvents: true })
            // A preview of the previous request must not stay on screen next to an Apply button
            // that sends the new one.
            expect(logic.values.flagEvaluationsModePreview).toBeNull()
            await expectLogic(logic).toDispatchActions(['loadFlagEvaluationsModePreviewSuccess'])
            expect(logic.values.flagEvaluationsModePreviewSummary).toMatchObject({
                organizationsChanged: 4,
                organizationsLeftAboveMode: 1,
                organizationsLoweredFromFlagEvaluationsOnly: 1,
                experimentsNeedingFlagCallsInEvents: 2,
            })

            // A selection change after the preview must not widen the write past what the preview showed.
            logic.actions.setSelectedTeamIds([5, 99, 6])
            logic.actions.applyFlagEvaluationsMode()
            await expectLogic(logic).toDispatchActions(['applyFlagEvaluationsModeSuccess', 'loadTeamConfig'])

            // The preview fires on every form change, so a preview without dry_run would write the
            // mode while staff are still choosing it.
            const request = {
                flag_evaluations_mode: 2,
                allow_downgrade: false,
                keep_writing_flag_calls_to_events: true,
                team_ids: [5, 99],
            }
            expect(bodies).toEqual([
                {
                    flag_evaluations_mode: 1,
                    allow_downgrade: false,
                    keep_writing_flag_calls_to_events: false,
                    team_ids: [5, 99],
                    dry_run: true,
                },
                { ...request, dry_run: true },
                { ...request, dry_run: false },
            ])
            expect(logic.values.isFlagEvaluationsModeModalOpen).toBe(false)
            expect(lemonToast.success).toHaveBeenCalled()
        })
    })

    describe('parseFlagLimit', () => {
        // Both "empty" branches are load-bearing and neither is reachable from the other's test.
        // LemonInput type="number" reports a cleared field as NaN via valueAsNumber, while a field
        // the operator never touched still holds the '' the dialog seeded. Drop the NaN branch and
        // clearing an override fails validation; drop the '' branch and an untouched field submits
        // Number('') === 0, which the serializer's min_value rejects.
        it.each([
            ['', null],
            [NaN, null],
            [500, 500],
            [1, 1],
        ])('parseFlagLimit(%p) is %p', (value, expected) => {
            expect(parseFlagLimit(value)).toEqual(expected)
        })
    })
})
