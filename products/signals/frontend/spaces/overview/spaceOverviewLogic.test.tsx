import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSignalReportListListApi,
    type PaginatedSpaceSpecListApi,
    type PatchedSpaceGoalUpdateApi,
    type SignalReportListApi,
    SignalReportStatusEnumApi,
    SignalReportWorkStateEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceApi,
    type SpaceGoalApi,
    type SpaceGoalCreateApi,
    type SpaceSpecApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { SPACE_GOALS_WRITE_KEY, spaceLogic } from '../spaceLogic'
import { inboxSpaceUrl } from '../spaceUrls'
import { GoalInsightPicker } from './GoalInsightPicker'
import { SPACE_OVERVIEW_EVENTS } from './overviewAnalytics'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewTab } from './SpaceOverviewTab'

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'
const COLLECTION_UUID = '22222222-2222-4222-8222-222222222222'
const GOAL_1_ID = '33333333-3333-4333-8333-333333333333'
const GOAL_2_ID = '44444444-4444-4444-8444-444444444444'
const REPORT_1_ID = '55555555-5555-4555-8555-555555555555'
const REPORT_2_ID = '66666666-6666-4666-8666-666666666666'
const SPEC_1_ID = '77777777-7777-4777-8777-777777777777'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeGoal(overrides: Partial<SpaceGoalApi> = {}): SpaceGoalApi {
    return {
        id: GOAL_1_ID,
        text: 'Keep checkout completion above 65%.',
        position: 0,
        insight: {
            short_id: 'ins-chk1',
            name: 'Checkout completion rate',
            url: '/insights/ins-chk1',
        },
        ...overrides,
    }
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID,
        name: 'Checkout',
        description: 'Cart, payments, and receipts.',
        collection_id: COLLECTION_UUID,
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-1',
        goals: [
            makeGoal(),
            makeGoal({
                id: GOAL_2_ID,
                text: 'Zero payment retry loops on Safari.',
                position: 1,
                insight: null,
            }),
        ],
        counts: { open_reports: 4, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
        ...overrides,
    }
}

function makeReport(overrides: Partial<SignalReportListApi> = {}): SignalReportListApi {
    return {
        id: REPORT_1_ID,
        title: 'Card retry button stalls after 3DS challenge',
        summary: 'Users get stuck after completing 3DS verification.',
        summary_lead: 'Users get stuck after completing 3DS verification.',
        reviewer_assignment: null,
        status: SignalReportStatusEnumApi.PendingInput,
        total_weight: 10,
        signal_count: 4,
        signals_at_run: 4,
        collapsed_note_count: 0,
        startup_failure: null,
        created_at: '2026-12-04T11:00:00Z',
        updated_at: '2026-12-05T09:00:00Z',
        artefact_count: 2,
        charts: [],
        metrics: [],
        suggested_prompts: [],
        tags: ['checkout'],
        source_suggestion: null,
        priority: 'P1',
        actionability: 'requires_human_input',
        already_addressed: false,
        decisions: null,
        dismissal_reason: null,
        dismissal_note: null,
        suppression_source: null,
        suppression_explanation: null,
        repo_slug: 'example/shop',
        is_self_improvement_report: false,
        research_context: null,
        is_suggested_reviewer: true,
        source_products: [],
        scout_name: null,
        implementation_pr_url: null,
        pull_requests: [],
        implementation_pr_state: null,
        implementation_pr_merged: false,
        tracker_issue_url: null,
        tracker_issue_reference: null,
        tracker_issue_error: null,
        source_issues: [],
        work_state: SignalReportWorkStateEnumApi.Unclaimed,
        assignee: null,
        implementation_in_flight: false,
        refund: null,
        refund_ineligibility_reason: null,
        billing_exempt_reason: null,
        channel_id: null,
        space_ids: [SPACE_UUID],
        ranking: { status: 'unscored' } as SignalReportListApi['ranking'],
        plan: null,
        inbox_merge_key: null,
        personal_tier: null,
        personal_reason: null,
        suggested_reviewer_count: 1,
        monitoring_summary: null,
        monitoring_outcome: null,
        link_summary: null,
        ...overrides,
    }
}

function makeSpec(overrides: Partial<SpaceSpecApi> = {}): SpaceSpecApi {
    return {
        id: SPEC_1_ID,
        title: 'Consolidate payment retry timeouts',
        state: SignalSpaceSpecStateEnumApi.Proposed,
        owner: null,
        proposed_by: {
            kind: SpaceSpecProposerKindEnumApi.Scout,
            name: 'checkout-reliability',
        },
        evidence: [
            {
                report_id: REPORT_1_ID,
                title: 'Card retry button stalls after 3DS challenge',
                status: SignalReportStatusEnumApi.PendingInput,
            },
        ],
        evidence_count: 2,
        notebook_short_id: 'nb-spec-1',
        body_version: 1,
        created_at: '2026-12-04T08:00:00Z',
        updated_at: '2026-12-05T08:30:00Z',
        ...overrides,
    }
}

function paginatedReports(
    results: SignalReportListApi[],
    count = results.length,
    next: string | null = null
): PaginatedSignalReportListListApi {
    return {
        count,
        next,
        previous: null,
        results,
    }
}

function paginatedSpecs(
    results: SpaceSpecApi[],
    count = results.length,
    next: string | null = null
): PaginatedSpaceSpecListApi {
    return {
        count,
        next,
        previous: null,
        results,
    }
}

function createDeferred<T = void>(): {
    promise: Promise<T>
    resolve: (value: T | PromiseLike<T>) => void
    reject: (reason?: unknown) => void
} {
    let resolve!: (value: T | PromiseLike<T>) => void
    let reject!: (reason?: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

function renderOverviewTab(spaceId = SPACE_UUID): ReturnType<typeof render> {
    return render(
        <TooltipProvider>
            <SpaceOverviewTab spaceId={spaceId} />
        </TooltipProvider>
    )
}

describe('spaceOverviewLogic', () => {
    let parentLogic: ReturnType<typeof spaceLogic.build> | null = null
    let logic: ReturnType<typeof spaceOverviewLogic.build> | null = null

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        jest.useRealTimers()
        cleanup()
        logic?.unmount()
        parentLogic?.unmount()
        logic = null
        parentLogic = null
    })

    it.each([
        [
            'self-driving-spaces is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui is control',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
        ['feature flags have not arrived yet', null],
    ])('sends no requests and renders nothing when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    requests += 1
                    return [200, paginatedReports([makeReport()])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    requests += 1
                    return [200, paginatedSpecs([makeSpec()])]
                },
                '/api/projects/:team_id/insights/': () => {
                    requests += 1
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
            },
        })
        if (flags !== null) {
            featureFlagLogic.actions.setFeatureFlags([], flags)
        }

        const { container } = render(<SpaceOverviewTab spaceId={SPACE_UUID} />)
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(container.firstChild).toBeNull()
        expect(requests).toBe(0)
        expect(logic.values.needsYouReports).toEqual([])
        expect(logic.values.proposedSpecs).toEqual([])
        expect(logic.values.recentReports).toEqual([])
    })

    it.each([
        [
            'self-driving-spaces turns off',
            {
                ...BOTH_FLAGS_ON,
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui turns to control',
            {
                ...BOTH_FLAGS_ON,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
            },
        ],
    ])('hides populated overview content without new requests when %s', async (_label, disabledFlags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] })]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    requests += 1
                    return [200, paginatedReports([makeReport()])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    requests += 1
                    return [200, paginatedSpecs([makeSpec()])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = renderOverviewTab()
        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-overview"]')).not.toBeNull()
        })
        expect(parentLogic.values.space).not.toBeNull()
        const requestsBeforeDisable = requests

        featureFlagLogic.actions.setFeatureFlags([], disabledFlags)
        await expectLogic(logic).toFinishAllListeners()

        expect(parentLogic.values.space).not.toBeNull()
        expect(container.querySelector('[data-attr="inbox-space-overview"]')).toBeNull()
        expect(requests).toBe(requestsBeforeDisable)
    })

    it('stays in loading state until team id arrives, then loads needs-you reports, proposed specs, and recent reports', async () => {
        const seenReportQueries: string[] = []
        const seenSpecQueries: string[] = []
        const needsYouReport = makeReport()
        const recentReport = makeReport({
            id: REPORT_2_ID,
            title: 'Promo code field clears on currency switch',
            status: SignalReportStatusEnumApi.Ready,
            priority: 'P2',
        })
        const proposedSpec = makeSpec()

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    seenReportQueries.push(search.toString())
                    if (search.get('needs_you') === 'true') {
                        return [200, paginatedReports([needsYouReport])]
                    }
                    return [200, paginatedReports([recentReport, needsYouReport])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    seenSpecQueries.push(search.toString())
                    return [200, paginatedSpecs([proposedSpec])]
                },
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(seenReportQueries).toEqual([])
        expect(seenSpecQueries).toEqual([])
        expect(logic.values.needsYouLoading).toBe(true)
        expect(logic.values.recentReportsLoading).toBe(true)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic)
            .toDispatchActionsInAnyOrder([
                'loadNeedsYouReportsSuccess',
                'loadProposedSpecsSuccess',
                'loadRecentReportsSuccess',
            ])
            .toFinishAllListeners()

        expect(logic.values.needsYouLoading).toBe(false)
        expect(logic.values.recentReportsLoading).toBe(false)
        expect(logic.values.needsYouReports).toEqual([needsYouReport])
        expect(logic.values.proposedSpecs).toEqual([proposedSpec])
        expect(logic.values.recentReports).toEqual([recentReport, needsYouReport])
        expect(seenReportQueries).toContain('needs_you=true&limit=10&include_source_metadata=false')
        expect(seenReportQueries).toContain('sort=newest&limit=5&include_source_metadata=false')
        expect(seenSpecQueries).toEqual(['state=proposed&limit=10'])
    })

    it('keeps loaded needs-you reports when proposed specs fail and retries only the failed endpoint', async () => {
        let specsAttempts = 0
        let needsYouAttempts = 0
        const report = makeReport()
        const spec = makeSpec()

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        needsYouAttempts += 1
                        return [200, paginatedReports([report])]
                    }
                    return [200, paginatedReports([report])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    specsAttempts += 1
                    if (specsAttempts === 1) {
                        return [500, { detail: 'Temporary error' }]
                    }
                    return [200, paginatedSpecs([spec])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic)
            .toDispatchActionsInAnyOrder([
                'loadNeedsYouReportsSuccess',
                'loadProposedSpecsFailure',
                'loadRecentReportsSuccess',
            ])
            .toFinishAllListeners()

        expect(logic.values.needsYouLoading).toBe(false)
        expect(logic.values.needsYouReports).toEqual([report])
        expect(logic.values.proposedSpecsUnavailable).toBe(true)

        logic.actions.retryNeedsYou()
        await expectLogic(logic).toDispatchActions(['loadProposedSpecsSuccess']).toFinishAllListeners()

        expect(needsYouAttempts).toBe(1)
        expect(specsAttempts).toBe(2)
        expect(logic.values.proposedSpecsUnavailable).toBe(false)
        expect(logic.values.proposedSpecs).toEqual([spec])
    })

    it('adds a goal with an insight, refreshes the parent space, and surfaces the eleventh-goal API message', async () => {
        const createdGoal = makeGoal({
            id: '88888888-8888-4888-8888-888888888888',
            text: 'Keep payment latency under 1s.',
            position: 2,
            insight: { short_id: 'ins-lat1', name: 'Payment p95 latency', url: '/insights/ins-lat1' },
        })
        let spaceFetchCount = 0
        let postCalls = 0
        let lastPostBody: SpaceGoalCreateApi | null = null

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCount += 1
                    const goals = spaceFetchCount === 1 ? makeSpace().goals : [...makeSpace().goals, createdGoal]
                    return [200, makeSpace({ goals })]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                '/api/projects/:team_id/insights/': () => [
                    200,
                    {
                        count: 1,
                        next: null,
                        previous: null,
                        results: [{ id: 101, short_id: 'ins-lat1', name: 'Payment p95 latency' }],
                    },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/goals/': async ({ request }) => {
                    postCalls += 1
                    lastPostBody = (await request.json()) as SpaceGoalCreateApi
                    if (postCalls === 1) {
                        return [201, createdGoal]
                    }
                    return [
                        400,
                        {
                            type: 'validation_error',
                            code: 'invalid_input',
                            detail: 'A space holds at most 10 goals. Remove one first.',
                            attr: null,
                        },
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openAddGoal()
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess'])
        expect(logic.values.insightOptions).toEqual([{ shortId: 'ins-lat1', name: 'Payment p95 latency' }])

        logic.actions.setGoalText('   ')
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions(['saveGoalFailed'])
        expect(postCalls).toBe(0)
        expect(logic.values.goalEditorTextError).toBe('Describe what this space is trying to achieve.')

        logic.actions.setGoalText('  Keep payment latency under 1s.  ')
        logic.actions.setGoalInsight('ins-lat1', 'Payment p95 latency')
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions([
            'saveGoalSucceeded',
            'goalWriteCommitted',
            'loadSpaceSuccess',
            'markWriteSettled',
        ])
        await expectLogic(logic).toFinishAllListeners()

        expect(lastPostBody).toEqual({ text: 'Keep payment latency under 1s.', insight_short_id: 'ins-lat1' })
        expect(logic.values.goalEditorOpen).toBe(false)
        expect(logic.values.goals).toHaveLength(3)

        logic.actions.openAddGoal()
        logic.actions.setGoalText('Eleventh goal')
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions(['saveGoalFailed']).toFinishAllListeners()

        expect(logic.values.goalEditorOpen).toBe(true)
        expect(logic.values.goalEditorError).toBe('A space holds at most 10 goals. Remove one first.')
    })

    it('edits a goal by sending only changed fields and closes without a request when nothing changed', async () => {
        const patchBodies: Array<{ goalId: string; body: PatchedSpaceGoalUpdateApi }> = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                '/api/projects/:team_id/insights/': () => [200, { count: 0, next: null, previous: null, results: [] }],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ request, params }) => {
                    const body = (await request.json()) as PatchedSpaceGoalUpdateApi
                    patchBodies.push({ goalId: String(params.goal_id), body })
                    return [200, makeGoal({ id: String(params.goal_id), text: body.text ?? 'Updated', insight: null })]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
        await expectLogic(logic).toFinishAllListeners()

        // Goal 2 arrived with insight: null (could be none or hidden); editing only text omits insight_short_id.
        const textOnlyGoal = logic.values.goals[1]
        logic.actions.openEditGoal(textOnlyGoal)
        logic.actions.setGoalText('Zero payment retry loops on Safari and Firefox.')
        logic.actions.saveGoal()
        await expectLogic(logic)
            .toDispatchActions(['saveGoalSucceeded', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(patchBodies[0]).toEqual({
            goalId: GOAL_2_ID,
            body: { text: 'Zero payment retry loops on Safari and Firefox.' },
        })

        // Seed an editor with old text, change only the insight, and verify the PATCH holds no text.
        const goalWithInsight = logic.values.goals[0]
        logic.actions.openEditGoal(goalWithInsight)
        logic.actions.setGoalInsight('ins-new2', 'Checkout funnel')
        logic.actions.saveGoal()
        await expectLogic(logic)
            .toDispatchActions(['saveGoalSucceeded', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(patchBodies[1]).toEqual({
            goalId: GOAL_1_ID,
            body: { insight_short_id: 'ins-new2' },
        })
        expect('text' in patchBodies[1].body).toBe(false)

        // Clearing a visible insight without editing text sends only insight_short_id: null.
        logic.actions.openEditGoal(goalWithInsight)
        logic.actions.setGoalInsight(null, null)
        logic.actions.saveGoal()
        await expectLogic(logic)
            .toDispatchActions(['saveGoalSucceeded', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(patchBodies[2]).toEqual({
            goalId: GOAL_1_ID,
            body: { insight_short_id: null },
        })
        expect('text' in patchBodies[2].body).toBe(false)

        // Saving with no changed fields sends no request and closes the editor.
        logic.actions.openEditGoal(goalWithInsight)
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions(['closeGoalEditor']).toFinishAllListeners()

        expect(logic.values.goalEditorOpen).toBe(false)
        expect(patchBodies).toHaveLength(3)

        // An API-created goal with 499 ASCII chars + 1 emoji (500 code points, 501 UTF-16 units) or >500 chars:
        // no-op edit closes and insight-only edit sends PATCH without triggering text validation.
        const emoji500CodePoints = `${'a'.repeat(499)}🚀`
        const over500CodePoints = `${'a'.repeat(500)}🚀`
        const longGoal = makeGoal({ id: GOAL_2_ID, text: over500CodePoints, insight: null })
        logic.actions.openEditGoal(longGoal)
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions(['closeGoalEditor']).toFinishAllListeners()
        expect(logic.values.goalEditorOpen).toBe(false)
        expect(logic.values.goalEditorTextError).toBeNull()
        expect(patchBodies).toHaveLength(3)

        logic.actions.openEditGoal(longGoal)
        logic.actions.setGoalInsight('ins-new3', 'Funnel insight')
        logic.actions.saveGoal()
        await expectLogic(logic)
            .toDispatchActions(['saveGoalSucceeded', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()
        expect(patchBodies[3]).toEqual({
            goalId: GOAL_2_ID,
            body: { insight_short_id: 'ins-new3' },
        })
        expect('text' in patchBodies[3].body).toBe(false)

        // Editing text validates code points: 500 code points (501 UTF-16 units) passes, 501 code points fails.
        logic.actions.openEditGoal(goalWithInsight)
        logic.actions.setGoalText(over500CodePoints)
        logic.actions.saveGoal()
        await expectLogic(logic).toDispatchActions(['saveGoalFailed']).toFinishAllListeners()
        expect(logic.values.goalEditorTextError).toBe('Use 500 characters or fewer.')
        expect(patchBodies).toHaveLength(4)

        logic.actions.setGoalText(emoji500CodePoints)
        logic.actions.saveGoal()
        await expectLogic(logic)
            .toDispatchActions(['saveGoalSucceeded', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()
        expect(patchBodies[4]).toEqual({
            goalId: GOAL_1_ID,
            body: { text: emoji500CodePoints },
        })
    })

    it('reorders and removes goals via the API and refreshes the parent space', async () => {
        let patchPayload: { goalId: string; body: PatchedSpaceGoalUpdateApi } | null = null
        let deletedGoalId: string | null = null
        let spaceReloads = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceReloads += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ request, params }) => {
                    patchPayload = {
                        goalId: String(params.goal_id),
                        body: (await request.json()) as PatchedSpaceGoalUpdateApi,
                    }
                    return [200, makeGoal({ id: String(params.goal_id), position: patchPayload.body.position ?? 0 })]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': ({ params }) => {
                    deletedGoalId = String(params.goal_id)
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
        await expectLogic(logic).toFinishAllListeners()
        expect(spaceReloads).toBe(1)

        logic.actions.moveGoal(GOAL_2_ID, 0)
        await expectLogic(logic)
            .toDispatchActions(['goalWriteCommitted', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(patchPayload).toEqual({ goalId: GOAL_2_ID, body: { position: 0 } })
        expect(spaceReloads).toBe(2)

        logic.actions.requestRemoveGoal(logic.values.goals[0])
        logic.actions.confirmRemoveGoal()
        await expectLogic(logic)
            .toDispatchActions(['removeGoalSucceeded', 'goalWriteCommitted', 'loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(deletedGoalId).toBe(GOAL_1_ID)
        expect(logic.values.goalPendingRemoval).toBeNull()
        expect(spaceReloads).toBe(3)
    })

    it('surfaces reorder and remove API errors without dropping the dialog or failing silently', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': () => [
                    400,
                    { detail: 'Position out of range.' },
                ],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': () => [
                    403,
                    { detail: 'You do not have permission to remove this goal.' },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.moveGoal(GOAL_1_ID, 1)
        await expectLogic(logic).toDispatchActions(['moveGoalFailed']).toFinishAllListeners()
        expect(logic.values.reorderError).toBe('Position out of range.')

        logic.actions.requestRemoveGoal(logic.values.goals[0])
        logic.actions.confirmRemoveGoal()
        await expectLogic(logic).toDispatchActions(['removeGoalFailed']).toFinishAllListeners()
        expect(logic.values.goalPendingRemoval?.id).toBe(GOAL_1_ID)
        expect(logic.values.removeGoalError).toBe('You do not have permission to remove this goal.')
    })

    it('searches saved insights with the typed query when picking a goal insight', async () => {
        const seenInsightQueries: Record<string, string>[] = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                '/api/projects/:team_id/insights/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    seenInsightQueries.push(Object.fromEntries(search.entries()))
                    const term = search.get('search') ?? ''
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: term
                                ? [{ id: 102, short_id: 'ins-ret1', name: 'Checkout retry rate' }]
                                : [{ id: 101, short_id: 'ins-chk1', name: 'Checkout completion rate' }],
                        },
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openAddGoal()
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()
        expect(logic.values.insightOptions).toEqual([{ shortId: 'ins-chk1', name: 'Checkout completion rate' }])

        logic.actions.setInsightSearch('retry')
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()
        expect(logic.values.insightOptions).toEqual([{ shortId: 'ins-ret1', name: 'Checkout retry rate' }])
        expect(seenInsightQueries).toEqual([
            { saved: 'true', basic: 'true', limit: '50' },
            { saved: 'true', basic: 'true', limit: '50', search: 'retry' },
        ])
    })

    it('clears earlier insight options while a new search is pending or failed', async () => {
        const pendingSearch = createDeferred<void>()

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                '/api/projects/:team_id/insights/': async ({ request }) => {
                    const term = new URL(request.url).searchParams.get('search') ?? ''
                    if (term === 'slow') {
                        await pendingSearch.promise
                        return [
                            200,
                            {
                                count: 1,
                                next: null,
                                previous: null,
                                results: [{ id: 103, short_id: 'ins-slow', name: 'Slow search result' }],
                            },
                        ]
                    }
                    if (term === 'fail') {
                        return [500, { detail: 'Search failed' }]
                    }
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [{ id: 101, short_id: 'ins-chk1', name: 'Checkout completion rate' }],
                        },
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openAddGoal()
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()
        expect(logic.values.resolvedInsightOptions).toEqual([{ shortId: 'ins-chk1', name: 'Checkout completion rate' }])

        logic.actions.setInsightSearch('slow')
        expect(logic.values.insightOptionsLoading).toBe(true)
        expect(logic.values.insightOptions).toEqual([])
        expect(logic.values.resolvedInsightOptions).toEqual([])

        pendingSearch.resolve()
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()
        expect(logic.values.resolvedInsightOptions).toEqual([{ shortId: 'ins-slow', name: 'Slow search result' }])

        logic.actions.setInsightSearch('fail')
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsFailure']).toFinishAllListeners()
        expect(logic.values.insightOptionsUnavailable).toBe(true)
        expect(logic.values.insightOptions).toEqual([])
        expect(logic.values.resolvedInsightOptions).toEqual([])

        // GoalInsightPicker itself also hides stale options if loading or unavailable is true.
        const onSelect = jest.fn()
        const { container } = render(
            <TooltipProvider>
                <GoalInsightPicker
                    id="picker-test"
                    selectedShortId={null}
                    selectedName={null}
                    options={[{ shortId: 'ins-stale', name: 'Stale insight' }]}
                    loading={true}
                    unavailable={false}
                    search="slow"
                    onSearchChange={jest.fn()}
                    onSelect={onSelect}
                />
            </TooltipProvider>
        )
        const trigger = container.querySelector('[data-attr="inbox-space-goal-insight-trigger"]') as HTMLButtonElement
        fireEvent.click(trigger)
        expect(document.querySelector('[data-attr="inbox-space-goal-insight-option"]')).toBeNull()
    })

    it('disables Add goal and other goal writes from reorder start until the reload settles', async () => {
        const reorderGate = createDeferred<void>()
        const reloadGate = createDeferred<void>()
        let spaceFetchCount = 0
        let postCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': async () => {
                    spaceFetchCount += 1
                    if (spaceFetchCount === 2) {
                        await reloadGate.promise
                    }
                    return [
                        200,
                        makeSpace({
                            goals: [
                                makeGoal({ id: GOAL_1_ID, insight: null, position: 0 }),
                                makeGoal({ id: GOAL_2_ID, text: 'Second goal', insight: null, position: 1 }),
                            ],
                        }),
                    ]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ params }) => {
                    await reorderGate.promise
                    return [200, makeGoal({ id: String(params.goal_id), insight: null, position: 0 })]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/goals/': () => {
                    postCalls += 1
                    return [201, makeGoal({ id: '99999999-9999-4999-8999-999999999999', insight: null, position: 2 })]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = renderOverviewTab()
        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-goals-add"]')).not.toBeNull()
        })

        const getAddButton = (): HTMLButtonElement =>
            container.querySelector('[data-attr="inbox-space-goals-add"]') as HTMLButtonElement
        const isDisabled = (button: HTMLButtonElement): boolean =>
            button.disabled || button.getAttribute('aria-disabled') === 'true'

        expect(isDisabled(getAddButton())).toBe(false)

        logic.actions.moveGoal(GOAL_2_ID, 0)
        await expectLogic(logic).toDispatchActions(['moveGoalStarted'])
        expect(logic.values.goalWriteInFlight).toBe(true)
        await waitFor(() => {
            expect(isDisabled(getAddButton())).toBe(true)
        })

        // Overlapping write attempts are dropped while a write is in flight.
        logic.actions.setGoalText('Should not submit during reorder')
        logic.actions.saveGoal()
        expect(postCalls).toBe(0)

        reorderGate.resolve()
        await expectLogic(logic).toDispatchActions(['goalWriteCommitted'])
        expect(logic.values.goalWriteInFlight).toBe(true)
        expect(isDisabled(getAddButton())).toBe(true)

        reloadGate.resolve()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess', 'markWriteSettled']).toFinishAllListeners()
        expect(logic.values.goalWriteInFlight).toBe(false)
        expect(postCalls).toBe(0)
        await waitFor(() => {
            expect(isDisabled(getAddButton())).toBe(false)
        })
    })

    it('keeps the goal-write lock across an Overview tab switch until both write and readback settle', async () => {
        const firstMoveGate = createDeferred<void>()
        const reloadGate = createDeferred<void>()
        let spaceFetchCount = 0
        let patchCalls = 0
        const goal3Id = '33333333-3333-4333-8333-333333333339'

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': async () => {
                    spaceFetchCount += 1
                    if (spaceFetchCount === 2) {
                        await reloadGate.promise
                    }
                    return [
                        200,
                        makeSpace({
                            goals: [
                                makeGoal({ id: GOAL_1_ID, position: 0, insight: null }),
                                makeGoal({ id: GOAL_2_ID, text: 'Middle goal', position: 1, insight: null }),
                                makeGoal({ id: goal3Id, text: 'Third goal', position: 2, insight: null }),
                            ],
                        }),
                    ]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ params }) => {
                    patchCalls += 1
                    if (patchCalls === 1) {
                        await firstMoveGate.promise
                    }
                    return [200, makeGoal({ id: String(params.goal_id), position: 0, insight: null })]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
        await expectLogic(logic).toFinishAllListeners()

        // Start a move, then unmount and remount Overview (tab switch) while the PATCH is still in flight.
        logic.actions.moveGoal(GOAL_2_ID, 0)
        await expectLogic(logic).toDispatchActions(['moveGoalStarted'])
        expect(logic.values.goalWriteInFlight).toBe(true)

        logic.unmount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActionsInAnyOrder([
            'loadNeedsYouReportsSuccess',
            'loadProposedSpecsSuccess',
            'loadRecentReportsSuccess',
        ])

        expect(logic.values.goalWriteInFlight).toBe(true)
        expect(logic.values.goalsSyncing).toBe(true)

        // A second move on the new mount is refused while the first PATCH is pending.
        logic.actions.moveGoal(GOAL_2_ID, 2)
        expect(patchCalls).toBe(1)

        // Release the PATCH; lock stays held through the space readback, even if Overview unmounts again.
        logic.unmount()
        firstMoveGate.resolve()
        await waitFor(() => {
            expect(spaceFetchCount).toBe(2)
        })
        expect(parentLogic.values.inFlightWrites.goals).toBe(true)

        reloadGate.resolve()
        await expectLogic(parentLogic)
            .toDispatchActions(['loadSpaceSuccess', 'markWriteSettled'])
            .toFinishAllListeners()

        expect(parentLogic.values.inFlightWrites.goals).toBeUndefined()
        expect(patchCalls).toBe(1)
    })

    it.each([
        [
            'the current team becomes unknown',
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            },
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
            },
        ],
        [
            'self-driving-spaces turns off',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            },
            () => {
                featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            },
        ],
        [
            'self-driving-quill-ui turns to control',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                })
            },
            () => {
                featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            },
        ],
    ])(
        'leaves a skipped insight search unresolved when %s and runs it when restored',
        async (_label, invalidateDuringDebounce, restore) => {
            const seenSearches: Array<string | null> = []
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                    '/api/projects/:team_id/insights/': ({ request }) => {
                        const search = new URL(request.url).searchParams.get('search')
                        seenSearches.push(search)
                        return [
                            200,
                            {
                                count: 1,
                                next: null,
                                previous: null,
                                results: [
                                    { short_id: 'ins-chk1', name: 'Checkout completion rate', derived_name: null },
                                ],
                            },
                        ]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            logic.actions.openAddGoal()
            await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()
            seenSearches.length = 0

            jest.useFakeTimers()
            try {
                logic.actions.setInsightSearch('checkout')
                jest.advanceTimersByTime(100)
                invalidateDuringDebounce()
                jest.advanceTimersByTime(250)
            } finally {
                jest.useRealTimers()
            }
            await expectLogic(logic).toFinishAllListeners()

            expect(seenSearches).toEqual([])
            expect(logic.values.insightOptionsResolvedQuery).toBeNull()
            expect(logic.values.insightOptionsUnavailable).toBe(false)
            expect(logic.values.insightOptionsError).toBeNull()

            jest.useFakeTimers()
            try {
                restore()
                jest.advanceTimersByTime(250)
            } finally {
                jest.useRealTimers()
            }
            await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess']).toFinishAllListeners()

            expect(seenSearches).toEqual(['checkout'])
            expect(logic.values.insightOptionsResolvedQuery).toBe('checkout')
            expect(logic.values.resolvedInsightOptions).toEqual([
                { shortId: 'ins-chk1', name: 'Checkout completion rate' },
            ])
        }
    )

    it('drops a rejected insight search and rejected list reads from superseded requests or earlier mounts', async () => {
        const staleSearch = createDeferred<void>()
        const staleReports = createDeferred<void>()
        const staleSpecs = createDeferred<void>()
        const staleRecent = createDeferred<void>()
        let reportsCalls = 0
        let specsCalls = 0
        let recentCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': async ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        reportsCalls += 1
                        if (reportsCalls === 1) {
                            await staleReports.promise
                            return [500, { detail: 'Stale needs-you failure' }]
                        }
                        return [200, paginatedReports([makeReport()])]
                    }
                    recentCalls += 1
                    if (recentCalls === 1) {
                        await staleRecent.promise
                        return [500, { detail: 'Stale recent failure' }]
                    }
                    return [200, paginatedReports([makeReport({ id: REPORT_2_ID })])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': async () => {
                    specsCalls += 1
                    if (specsCalls === 1) {
                        await staleSpecs.promise
                        return [500, { detail: 'Stale specs failure' }]
                    }
                    return [200, paginatedSpecs([makeSpec()])]
                },
                '/api/projects/:team_id/insights/': async ({ request }) => {
                    const term = new URL(request.url).searchParams.get('search') ?? ''
                    if (term === 'alpha') {
                        await staleSearch.promise
                        return [500, { detail: 'Stale search failure' }]
                    }
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [{ id: 202, short_id: 'ins-beta', name: 'Beta insight' }],
                        },
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        // Mount 1 issues slow failing reads, then unmounts before they reject.
        const firstMount = spaceOverviewLogic({ spaceId: SPACE_UUID })
        firstMount.mount()
        firstMount.unmount()

        // Mount 2 loads fresh data for the same space.
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActionsInAnyOrder([
            'loadNeedsYouReportsSuccess',
            'loadProposedSpecsSuccess',
            'loadRecentReportsSuccess',
        ])

        // Release mount 1's 500s; mount 2's fresh lists must stay available.
        staleReports.resolve()
        staleSpecs.resolve()
        staleRecent.resolve()
        await expectLogic(logic).toFinishAllListeners()

        expect(reportsCalls).toBe(2)
        expect(specsCalls).toBe(2)
        expect(recentCalls).toBe(2)
        expect(logic.values.needsYouReportsUnavailable).toBe(false)
        expect(logic.values.needsYouReports).toHaveLength(1)
        expect(logic.values.proposedSpecsUnavailable).toBe(false)
        expect(logic.values.proposedSpecs).toHaveLength(1)
        expect(logic.values.recentReportsUnavailable).toBe(false)
        expect(logic.values.recentReports).toHaveLength(1)

        // Search A starts its request, then search B supersedes it and succeeds; A's late 500 must be dropped.
        const alphaRequestStarted = createDeferred<void>()
        useMocks({
            get: {
                '/api/projects/:team_id/insights/': async ({ request }) => {
                    const term = new URL(request.url).searchParams.get('search') ?? ''
                    if (term === 'alpha') {
                        alphaRequestStarted.resolve()
                        await staleSearch.promise
                        return [500, { detail: 'Stale search failure' }]
                    }
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [{ id: 202, short_id: 'ins-beta', name: 'Beta insight' }],
                        },
                    ]
                },
            },
        })

        logic.actions.setInsightSearch('alpha')
        await alphaRequestStarted.promise
        logic.actions.setInsightSearch('beta')
        await expectLogic(logic).toDispatchActions(['loadInsightOptionsSuccess'])

        expect(logic.values.resolvedInsightOptions).toEqual([{ shortId: 'ins-beta', name: 'Beta insight' }])
        expect(logic.values.insightOptionsUnavailable).toBe(false)

        staleSearch.resolve()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.resolvedInsightOptions).toEqual([{ shortId: 'ins-beta', name: 'Beta insight' }])
        expect(logic.values.insightOptionsUnavailable).toBe(false)
    })

    it.each([
        ['succeeds', 200],
        ['fails with 500', 500],
    ])(
        'keeps a new goal editor open when an earlier save finishes after remounting and the reload %s',
        async (_label, reloadStatus) => {
            const firstWrite = createDeferred<void>()
            let firstGoalText = 'Keep checkout completion above 65%.'
            let spaceFetchCount = 0

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => {
                        spaceFetchCount += 1
                        if (spaceFetchCount === 2 && reloadStatus !== 200) {
                            return [reloadStatus, { detail: 'Reload error' }]
                        }
                        return [
                            200,
                            makeSpace({
                                goals: [
                                    makeGoal({ text: firstGoalText }),
                                    makeGoal({
                                        id: GOAL_2_ID,
                                        text: 'Zero payment retry loops on Safari.',
                                        position: 1,
                                        insight: null,
                                    }),
                                ],
                            }),
                        ]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                    '/api/projects/:team_id/insights/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ request, params }) => {
                        const body = (await request.json()) as PatchedSpaceGoalUpdateApi
                        await firstWrite.promise
                        if (String(params.goal_id) === GOAL_1_ID && body.text) {
                            firstGoalText = body.text
                        }
                        return [200, makeGoal({ id: String(params.goal_id), text: body.text ?? firstGoalText })]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            parentLogic = spaceLogic({ spaceId: SPACE_UUID })
            parentLogic.mount()
            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
            await expectLogic(logic).toFinishAllListeners()
            expect(spaceFetchCount).toBe(1)

            logic.actions.openEditGoal(logic.values.goals[0])
            logic.actions.setGoalText('Keep checkout completion above 70%.')
            logic.actions.saveGoal()

            // Leave the Overview tab while the first save is still in flight, then return and open a different goal.
            logic.unmount()
            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(logic).toDispatchActionsInAnyOrder([
                'loadNeedsYouReportsSuccess',
                'loadProposedSpecsSuccess',
                'loadRecentReportsSuccess',
            ])

            logic.actions.openEditGoal(logic.values.goals[1])
            logic.actions.setGoalText('Unsaved draft for goal 2')

            firstWrite.resolve()
            await expectLogic(parentLogic)
                .toDispatchActions([reloadStatus === 200 ? 'loadSpaceSuccess' : 'loadSpaceFailure'])
                .toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()

            expect(spaceFetchCount).toBe(2)
            if (reloadStatus === 200) {
                expect(parentLogic.values.space?.goals[0].text).toBe('Keep checkout completion above 70%.')
            }
            expect(logic.values.goalEditorOpen).toBe(true)
            expect(logic.values.goalEditorGoalId).toBe(GOAL_2_ID)
            expect(logic.values.goalEditorText).toBe('Unsaved draft for goal 2')
            expect(logic.values.goalWriteInFlight).toBe(false)
            expect(logic.values.goalsSyncing).toBe(false)
        }
    )

    it.each([
        ['succeeds on retry', 200],
        ['returns 403 on retry and switches to the access message without retry', 403],
    ])(
        'keeps goal controls disabled during post-write reload, retries only the read, and handles when retry %s',
        async (_label, retryStatus) => {
            const reloadGate = createDeferred<void>()
            let spaceFetchCount = 0
            let patchCount = 0
            let savedText = 'Zero payment retry loops on Safari.'

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': async () => {
                        spaceFetchCount += 1
                        if (spaceFetchCount === 2) {
                            await reloadGate.promise
                            return [500, { detail: 'Temporary reload error' }]
                        }
                        if (spaceFetchCount === 3 && retryStatus !== 200) {
                            return [retryStatus, { detail: 'Forbidden' }]
                        }
                        return [
                            200,
                            makeSpace({
                                goals: [
                                    makeGoal({
                                        id: GOAL_2_ID,
                                        text: savedText,
                                        position: 0,
                                        insight: null,
                                    }),
                                ],
                            }),
                        ]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                    '/api/projects/:team_id/insights/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({ request, params }) => {
                        patchCount += 1
                        const body = (await request.json()) as PatchedSpaceGoalUpdateApi
                        if (body.text) {
                            savedText = body.text
                        }
                        return [200, makeGoal({ id: String(params.goal_id), text: savedText, insight: null })]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = renderOverviewTab()
            parentLogic = spaceLogic({ spaceId: SPACE_UUID })
            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-goals-list"]')).not.toBeNull()
            })

            logic.actions.openEditGoal(logic.values.goals[0])
            logic.actions.setGoalText('Zero payment retry loops on Safari and Chrome.')
            logic.actions.saveGoal()

            await expectLogic(logic).toDispatchActions(['saveGoalSucceeded', 'goalWriteCommitted'])
            expect(patchCount).toBe(1)
            expect(logic.values.goalEditorOpen).toBe(false)
            expect(logic.values.goalWriteInFlight).toBe(true)
            expect(logic.values.goalsSyncing).toBe(true)

            reloadGate.resolve()
            await expectLogic(logic).toDispatchActions(['loadSpaceFailure', 'markWriteSettled']).toFinishAllListeners()

            expect(logic.values.goalWriteInFlight).toBe(false)
            expect(logic.values.goalsRefreshFailure).toEqual({ status: 500 })
            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')).not.toBeNull()
            })
            expect(container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')?.textContent).toContain(
                'Your goal change was saved, but the updated goals didn’t load.'
            )
            const addButton = container.querySelector('[data-attr="inbox-space-goals-add"]') as HTMLButtonElement
            expect(addButton.disabled || addButton.getAttribute('aria-disabled') === 'true').toBe(true)

            const retryButton = container.querySelector(
                '[data-attr="inbox-space-goals-refresh-retry"]'
            ) as HTMLButtonElement
            fireEvent.click(retryButton)
            await expectLogic(parentLogic)
                .toDispatchActions([retryStatus === 200 ? 'loadSpaceSuccess' : 'loadSpaceFailure'])
                .toFinishAllListeners()

            expect(patchCount).toBe(1)
            expect(spaceFetchCount).toBe(3)
            if (retryStatus === 200) {
                expect(logic.values.goalsRefreshFailure).toBeNull()
                expect(logic.values.goals[0].text).toBe('Zero payment retry loops on Safari and Chrome.')
                await waitFor(() => {
                    expect(container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')).toBeNull()
                })
            } else {
                expect(logic.values.goalsRefreshFailure).toEqual({ status: 403 })
                await waitFor(() => {
                    expect(
                        container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')?.textContent
                    ).toContain('You don’t have access to reload this space’s goals.')
                })
                expect(container.querySelector('[data-attr="inbox-space-goals-refresh-retry"]')).toBeNull()
                logic.actions.retryGoalsRefresh()
                await expectLogic(logic).toFinishAllListeners()
                expect(spaceFetchCount).toBe(3)
            }
        }
    )

    it('pages both Needs you lists inside the section so items beyond the first ten are reachable', async () => {
        const allReports = Array.from({ length: 12 }, (_, index) =>
            makeReport({
                id: `55555555-5555-4555-8555-${String(index + 1).padStart(12, '0')}`,
                title: `Needs you report ${index + 1}`,
            })
        )
        const allSpecs = Array.from({ length: 11 }, (_, index) =>
            makeSpec({
                id: `77777777-7777-4777-8777-${String(index + 1).padStart(12, '0')}`,
                title: `Proposed spec ${index + 1}`,
            })
        )
        const seenNeedsYouOffsets: string[] = []
        const seenSpecOffsets: string[] = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [
                    200,
                    makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }),
                ],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        const offset = Number(search.get('offset') ?? '0')
                        seenNeedsYouOffsets.push(String(offset))
                        const page = allReports.slice(offset, offset + 10)
                        const next =
                            offset + 10 < allReports.length
                                ? `/api/projects/1/signals/spaces/${SPACE_UUID}/reports/?needs_you=true&limit=10&offset=${offset + 10}`
                                : null
                        return [200, paginatedReports(page, allReports.length, next)]
                    }
                    return [200, paginatedReports(allReports.slice(0, 5), allReports.length)]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    const offset = Number(search.get('offset') ?? '0')
                    seenSpecOffsets.push(String(offset))
                    const page = allSpecs.slice(offset, offset + 10)
                    const next =
                        offset + 10 < allSpecs.length
                            ? `/api/projects/1/signals/spaces/${SPACE_UUID}/specs/?state=proposed&limit=10&offset=${offset + 10}`
                            : null
                    return [200, paginatedSpecs(page, allSpecs.length, next)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container, getByText } = renderOverviewTab()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]')).not.toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]')).not.toBeNull()
        })
        expect(logic.values.proposedSpecs).toHaveLength(10)
        expect(logic.values.needsYouReports).toHaveLength(10)
        expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]')?.tagName).toBe('BUTTON')
        expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]')?.tagName).toBe('BUTTON')

        fireEvent.click(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]') as HTMLButtonElement)
        await waitFor(() => {
            expect(getByText('Proposed spec 11')).toBeTruthy()
        })
        const needsYouList = container.querySelector('[data-attr="inbox-space-needs-you-list"]') as HTMLElement
        expect(within(needsYouList).getByText('Proposed spec 1')).toBeTruthy()
        expect(within(needsYouList).getByText('Proposed spec 11')).toBeTruthy()
        expect(logic.values.proposedSpecs).toHaveLength(11)
        expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]')).toBeNull()

        fireEvent.click(
            container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]') as HTMLButtonElement
        )
        await waitFor(() => {
            expect(within(needsYouList).getByText('Needs you report 12')).toBeTruthy()
        })
        expect(within(needsYouList).getByText('Needs you report 1')).toBeTruthy()
        expect(within(needsYouList).getByText('Needs you report 12')).toBeTruthy()
        expect(logic.values.needsYouReports).toHaveLength(12)
        expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]')).toBeNull()
        expect(seenSpecOffsets).toEqual(['0', '10'])
        expect(seenNeedsYouOffsets).toEqual(['0', '10'])
    })

    it('preserves a 403 refresh status across an Overview remount without reverting to a retryable error', async () => {
        let spaceFetchCount = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCount += 1
                    if (spaceFetchCount === 1) {
                        return [200, makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] })]
                    }
                    return [403, { detail: 'Forbidden' }]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': ({ params }) => [
                    200,
                    makeGoal({ id: String(params.goal_id), text: 'Updated goal', insight: null }),
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        const firstRender = renderOverviewTab()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(firstRender.container.querySelector('[data-attr="inbox-space-goals-list"]')).not.toBeNull()
        })

        logic.actions.openEditGoal(logic.values.goals[0])
        logic.actions.setGoalText('Updated goal')
        logic.actions.saveGoal()
        await expectLogic(parentLogic)
            .toDispatchActions(['loadSpaceFailure', 'markWriteSettled'])
            .toFinishAllListeners()
        firstRender.unmount()

        // Remount Overview while parentLogic stays mounted: the 403 status must survive with no retry button.
        const secondRender = renderOverviewTab()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        await waitFor(() => {
            expect(secondRender.container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')).not.toBeNull()
        })

        expect(logic.values.goalsRefreshFailure).toEqual({ status: 403 })
        expect(
            secondRender.container.querySelector('[data-attr="inbox-space-goals-refresh-error"]')?.textContent
        ).toContain('You don’t have access to reload this space’s goals.')
        expect(secondRender.container.querySelector('[data-attr="inbox-space-goals-refresh-retry"]')).toBeNull()
    })

    it.each<[string, number, boolean, 'specs' | 'reports']>([
        ['403 forbidden, specs fail first', 403, false, 'specs'],
        ['500 server error, specs fail first', 500, true, 'specs'],
        ['500 server error, reports fail first', 500, true, 'reports'],
    ])(
        'hides only the failed list Show more button while keeping the healthy list Show more after %s',
        async (_label, status, expectRetry, firstToFail) => {
            const firstSpecs = Array.from({ length: 10 }, (_, index) =>
                makeSpec({
                    id: `77777777-7777-4777-8777-${String(index + 1).padStart(12, '0')}`,
                    title: `Proposed spec ${index + 1}`,
                })
            )
            const firstReports = Array.from({ length: 10 }, (_, index) =>
                makeReport({
                    id: `55555555-5555-4555-8555-${String(index + 1).padStart(12, '0')}`,
                    title: `Needs you report ${index + 1}`,
                })
            )

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [
                        200,
                        makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }),
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                        const search = new URL(request.url).searchParams
                        if (search.get('needs_you') === 'true') {
                            const offset = Number(search.get('offset') ?? '0')
                            if (offset > 0) {
                                return [status, { detail: 'Load more failed' }]
                            }
                            return [
                                200,
                                paginatedReports(
                                    firstReports,
                                    12,
                                    `/api/projects/1/signals/spaces/${SPACE_UUID}/reports/?needs_you=true&limit=10&offset=10`
                                ),
                            ]
                        }
                        return [200, paginatedReports([])]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                        const offset = Number(new URL(request.url).searchParams.get('offset') ?? '0')
                        if (offset > 0) {
                            return [status, { detail: 'Load more failed' }]
                        }
                        return [
                            200,
                            paginatedSpecs(
                                firstSpecs,
                                11,
                                `/api/projects/1/signals/spaces/${SPACE_UUID}/specs/?state=proposed&limit=10&offset=10`
                            ),
                        ]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = renderOverviewTab()
            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]')).not.toBeNull()
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]')).not.toBeNull()
            })

            const firstButtonAttr =
                firstToFail === 'specs' ? 'inbox-space-needs-you-more-specs' : 'inbox-space-needs-you-more-reports'
            const firstErrorAttr =
                firstToFail === 'specs'
                    ? 'inbox-space-needs-you-more-specs-error'
                    : 'inbox-space-needs-you-more-reports-error'
            const secondButtonAttr =
                firstToFail === 'specs' ? 'inbox-space-needs-you-more-reports' : 'inbox-space-needs-you-more-specs'
            const secondErrorAttr =
                firstToFail === 'specs'
                    ? 'inbox-space-needs-you-more-reports-error'
                    : 'inbox-space-needs-you-more-specs-error'

            fireEvent.click(container.querySelector(`[data-attr="${firstButtonAttr}"]`) as HTMLButtonElement)
            await waitFor(() => {
                expect(container.querySelector(`[data-attr="${firstErrorAttr}"]`)).not.toBeNull()
            })

            expect(container.querySelector(`[data-attr="${firstButtonAttr}"]`)).toBeNull()
            expect(container.querySelector(`[data-attr="${secondButtonAttr}"]`)).not.toBeNull()

            fireEvent.click(container.querySelector(`[data-attr="${secondButtonAttr}"]`) as HTMLButtonElement)
            await waitFor(() => {
                expect(container.querySelector(`[data-attr="${secondErrorAttr}"]`)).not.toBeNull()
            })

            expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs"]')).toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports"]')).toBeNull()
            if (expectRetry) {
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs-retry"]')).not.toBeNull()
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports-retry"]')).not.toBeNull()
            } else {
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-specs-retry"]')).toBeNull()
                expect(container.querySelector('[data-attr="inbox-space-needs-you-more-reports-retry"]')).toBeNull()
            }
        }
    )

    it('renders the recent reports error inline on a failed refresh while rows remain on screen without a global toast', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error').mockReturnValue('')
        let recentCalls = 0
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [
                        200,
                        makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }),
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                        const search = new URL(request.url).searchParams
                        if (search.get('needs_you') === 'true') {
                            return [200, paginatedReports([])]
                        }
                        recentCalls += 1
                        if (recentCalls === 1) {
                            return [200, paginatedReports([makeReport({ title: 'Existing recent report' })])]
                        }
                        return [500, { detail: 'Refresh failed' }]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = renderOverviewTab()
            logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-recent-reports-list"]')).not.toBeNull()
            })

            logic.actions.loadRecentReports()
            await expectLogic(logic).toDispatchActions(['loadRecentReportsFailure']).toFinishAllListeners()

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-recent-reports-error"]')).not.toBeNull()
            })
            expect(container.querySelector('[data-attr="inbox-space-recent-reports-list"]')).not.toBeNull()
            expect(toastSpy).not.toHaveBeenCalled()
        } finally {
            toastSpy.mockRestore()
        }
    })

    it.each([
        [
            'specs fail with 500 while reports succeed empty',
            {
                reportsStatus: 200,
                reports: [] as SignalReportListApi[],
                specsStatus: 500,
                specs: [] as SpaceSpecApi[],
                recentStatus: 200,
                expectedEmptySelector: '[data-attr="inbox-space-needs-you-reports-empty"]',
                expectedErrorSelector: '[data-attr="inbox-space-needs-you-specs-error"]',
                expectedRetrySelector: '[data-attr="inbox-space-needs-you-specs-retry"]',
                expectRetryPresent: true,
                expectedText: 'Proposed specs didn’t load. Check your connection and try again.',
            },
        ],
        [
            'reports fail with 403 while specs succeed empty',
            {
                reportsStatus: 403,
                reports: [] as SignalReportListApi[],
                specsStatus: 200,
                specs: [] as SpaceSpecApi[],
                recentStatus: 403,
                expectedEmptySelector: '[data-attr="inbox-space-needs-you-specs-empty"]',
                expectedErrorSelector: '[data-attr="inbox-space-needs-you-reports-error"]',
                expectedRetrySelector: '[data-attr="inbox-space-needs-you-reports-retry"]',
                expectRetryPresent: false,
                expectedText: 'You don’t have access to view reports in this space.',
            },
        ],
    ])('keeps the other list visible and distinguishes 403 from retryable errors when %s', async (_label, scenario) => {
        let needsYouReportCalls = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [
                    200,
                    makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }),
                ],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        needsYouReportCalls += 1
                        return scenario.reportsStatus === 200
                            ? [200, paginatedReports(scenario.reports)]
                            : [scenario.reportsStatus, { detail: 'Error' }]
                    }
                    return scenario.recentStatus === 200
                        ? [200, paginatedReports([])]
                        : [scenario.recentStatus, { detail: 'Forbidden' }]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () =>
                    scenario.specsStatus === 200
                        ? [200, paginatedSpecs(scenario.specs)]
                        : [scenario.specsStatus, { detail: 'Error' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = renderOverviewTab()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(container.querySelector(scenario.expectedErrorSelector)).not.toBeNull()
        })

        expect(container.querySelector(scenario.expectedEmptySelector)).not.toBeNull()
        expect(container.querySelector(scenario.expectedErrorSelector)?.textContent).toContain(scenario.expectedText)
        if (scenario.expectRetryPresent) {
            expect(container.querySelector(scenario.expectedRetrySelector)).not.toBeNull()
        } else {
            expect(container.querySelector(scenario.expectedRetrySelector)).toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-recent-reports-retry"]')).toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-recent-reports-error"]')?.textContent).toContain(
                'You don’t have access to view reports in this space.'
            )
            const callsBeforeRetry = needsYouReportCalls
            logic.actions.retryNeedsYou()
            await expectLogic(logic).toFinishAllListeners()
            expect(needsYouReportCalls).toBe(callsBeforeRetry)
        }
    })

    it('preserves the space URL as the back origin on Needs you and Recent report links', async () => {
        const spacePath = inboxSpaceUrl(SPACE_UUID)
        router.actions.push(spacePath)

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [
                    200,
                    makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }),
                ],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        return [200, paginatedReports([makeReport({ id: REPORT_1_ID })])]
                    }
                    return [200, paginatedReports([makeReport({ id: REPORT_2_ID })])]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = renderOverviewTab()

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-overview-needs_you_report"]')).not.toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-overview-recent_report"]')).not.toBeNull()
        })

        const expectedBack = encodeURIComponent(spacePath)
        const needsYouLink = container.querySelector(
            '[data-attr="inbox-space-overview-needs_you_report"]'
        ) as HTMLAnchorElement
        const recentLink = container.querySelector(
            '[data-attr="inbox-space-overview-recent_report"]'
        ) as HTMLAnchorElement

        expect(needsYouLink.getAttribute('href')).toContain(`/inbox/reports/${REPORT_1_ID}?back=${expectedBack}`)
        expect(recentLink.getAttribute('href')).toContain(`/inbox/reports/${REPORT_2_ID}?back=${expectedBack}`)
    })

    it('shows one Add goal button when empty, pads goal cards, and truncates long spec proposer names', async () => {
        const longScoutName = 'unbroken_scout_identifier_without_any_breakpoints_1234567890'
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace({ goals: [] })],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    paginatedSpecs([
                        makeSpec({
                            proposed_by: {
                                kind: SpaceSpecProposerKindEnumApi.Scout,
                                name: longScoutName,
                            },
                        }),
                    ]),
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = renderOverviewTab()
        parentLogic = spaceLogic({ spaceId: SPACE_UUID })

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-goals-empty"]')).not.toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-overview-spec-proposer"]')).not.toBeNull()
        })
        expect(container.querySelector('[data-attr="inbox-space-goals-add"]')).toBeNull()
        expect(container.querySelector('[data-attr="inbox-space-goals-add-empty"]')).not.toBeNull()

        const proposer = container.querySelector('[data-attr="inbox-space-overview-spec-proposer"]')
        expect(proposer?.textContent).toBe(`Proposed by ${longScoutName}`)
        expect(proposer?.className).toContain('truncate')
        expect(proposer?.className).toContain('min-w-0')
        expect(proposer?.className).toContain('max-w-full')

        parentLogic.actions.setSpace(makeSpace({ goals: [makeGoal({ id: GOAL_2_ID, insight: null })] }))
        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-goal-card"]')).not.toBeNull()
        })
        expect(container.querySelector('[data-attr="inbox-space-goals-add"]')).not.toBeNull()
        expect(container.querySelector('[data-attr="inbox-space-goals-add-empty"]')).toBeNull()
        expect(container.querySelector('[data-attr="inbox-space-goal-card"]')?.className).toContain('px-4')
    })

    it.each(['save', 'remove', 'reorder'] as const)(
        'reloads a remounted spaceLogic after a pending goal %s completes without settling another mount’s lock',
        async (writeKind) => {
            const writeGate = createDeferred<void>()
            let spaceFetchCount = 0
            const goal1 = makeGoal({ id: GOAL_1_ID, position: 0, insight: null })
            const goal2 = makeGoal({ id: GOAL_2_ID, text: 'Second goal', position: 1, insight: null })

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => {
                        spaceFetchCount += 1
                        return [200, makeSpace({ goals: [goal1, goal2] })]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/goals/': async () => {
                        await writeGate.promise
                        return [
                            201,
                            makeGoal({ id: '99999999-9999-4999-8999-999999999999', text: 'New goal', position: 2 }),
                        ]
                    },
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async () => {
                        await writeGate.promise
                        return [200, { ...goal2, position: 0 }]
                    },
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async () => {
                        await writeGate.promise
                        return [204, null]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const firstParent = spaceLogic({ spaceId: SPACE_UUID })
            firstParent.mount()
            const firstOverview = spaceOverviewLogic({ spaceId: SPACE_UUID })
            firstOverview.mount()
            await expectLogic(firstParent).toDispatchActions(['loadSpaceSuccess'])
            await expectLogic(firstOverview).toFinishAllListeners()

            if (writeKind === 'save') {
                firstOverview.actions.openAddGoal()
                firstOverview.actions.setGoalText('New goal')
                firstOverview.actions.saveGoal()
            } else if (writeKind === 'remove') {
                firstOverview.actions.requestRemoveGoal(goal1)
                firstOverview.actions.confirmRemoveGoal()
            } else {
                firstOverview.actions.moveGoal(GOAL_2_ID, 0)
            }

            // Close and reopen the whole space page while the write is still pending.
            firstOverview.unmount()
            firstParent.unmount()

            parentLogic = spaceLogic({ spaceId: SPACE_UUID })
            parentLogic.mount()
            await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])

            // Mark an independent write lock on the new mount to ensure the older write does not settle it.
            parentLogic.actions.markWriteStarted(SPACE_GOALS_WRITE_KEY)
            const fetchesBeforeResolve = spaceFetchCount

            writeGate.resolve()
            await waitFor(() => {
                expect(spaceFetchCount).toBeGreaterThan(fetchesBeforeResolve)
            })
            await expectLogic(parentLogic).toFinishAllListeners()

            expect(parentLogic.values.inFlightWrites[SPACE_GOALS_WRITE_KEY]).toBe(true)
        }
    )

    it.each<[string, 'create' | 'edit' | 'remove' | 'reorder', 'gateOff' | 'teamChanged']>([
        ['create when gate turns off', 'create', 'gateOff'],
        ['edit when gate turns off', 'edit', 'gateOff'],
        ['remove when gate turns off', 'remove', 'gateOff'],
        ['reorder when gate turns off', 'reorder', 'gateOff'],
        ['create when team changes', 'create', 'teamChanged'],
    ])('does not capture goal telemetry or reload on %s', async (_label, writeKind, transition) => {
        const writeGate = createDeferred<void>()
        const captureSpy = jest.spyOn(posthog, 'capture')
        const goal1 = makeGoal({ id: GOAL_1_ID, position: 0, insight: null })
        const goal2 = makeGoal({ id: GOAL_2_ID, text: 'Second goal', position: 1, insight: null })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace({ goals: [goal1, goal2] })],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/goals/': async () => {
                    await writeGate.promise
                    return [
                        201,
                        makeGoal({ id: '99999999-9999-4999-8999-999999999999', text: 'New goal', position: 2 }),
                    ]
                },
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async () => {
                    await writeGate.promise
                    return [200, { ...goal1, text: 'Edited goal' }]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async () => {
                    await writeGate.promise
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentLogic.mount()
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        logic.mount()
        try {
            await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])
            await expectLogic(logic).toFinishAllListeners()

            if (writeKind === 'create') {
                logic.actions.openAddGoal()
                logic.actions.setGoalText('New goal')
                logic.actions.saveGoal()
            } else if (writeKind === 'edit') {
                logic.actions.openEditGoal(goal1)
                logic.actions.setGoalText('Edited goal')
                logic.actions.saveGoal()
            } else if (writeKind === 'remove') {
                logic.actions.requestRemoveGoal(goal1)
                logic.actions.confirmRemoveGoal()
            } else {
                logic.actions.moveGoal(GOAL_2_ID, 0)
            }

            captureSpy.mockClear()
            if (transition === 'gateOff') {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            } else {
                teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 })
            }

            writeGate.resolve()
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(parentLogic).toFinishAllListeners()

            const goalCaptures = captureSpy.mock.calls.filter(([eventName]) =>
                (Object.values(SPACE_OVERVIEW_EVENTS) as string[]).includes(eventName)
            )
            expect(goalCaptures).toEqual([])
        } finally {
            captureSpy.mockRestore()
        }
    })

    it('accepts 499 ASCII characters plus one emoji in GoalEditorDialog and validates over 500 code points without dropping text', async () => {
        const valid500CodePoints = `${'a'.repeat(499)}🎯`
        const over501CodePoints = `x${valid500CodePoints}`
        expect(valid500CodePoints.length).toBe(501)
        expect(Array.from(valid500CodePoints).length).toBe(500)
        expect(Array.from(over501CodePoints).length).toBe(501)

        let postCalls = 0
        let submittedBody: SpaceGoalCreateApi | null = null
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace({ goals: [] })],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, paginatedReports([])],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, paginatedSpecs([])],
                '/api/projects/:team_id/insights/': () => [200, { count: 0, next: null, previous: null, results: [] }],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/goals/': async ({ request }) => {
                    postCalls += 1
                    submittedBody = (await request.json()) as SpaceGoalCreateApi
                    return [201, makeGoal({ text: submittedBody.text, insight: null })]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        renderOverviewTab()
        parentLogic = spaceLogic({ spaceId: SPACE_UUID })
        logic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        await expectLogic(parentLogic).toDispatchActions(['loadSpaceSuccess'])

        logic.actions.openAddGoal()
        const textarea = await waitFor(() => {
            const el = document.body.querySelector<HTMLTextAreaElement>('[data-attr="inbox-space-goal-text-input"]')
            if (!el) {
                throw new Error('Goal textarea not rendered yet')
            }
            return el
        })
        const submitButton = document.body.querySelector<HTMLButtonElement>(
            '[data-attr="inbox-space-goal-editor-submit"]'
        )!

        expect(textarea.getAttribute('maxlength')).toBeNull()

        // Typing at 501 code points keeps every character, shows validation immediately, and blocks saving.
        fireEvent.change(textarea, { target: { value: over501CodePoints } })
        expect(textarea.value).toBe(over501CodePoints)
        expect(document.body.querySelector('[data-attr="inbox-space-goal-text-error"]')?.textContent).toBe(
            'Use 500 characters or fewer.'
        )

        fireEvent.click(submitButton)
        await expectLogic(logic).toDispatchActions(['saveGoalFailed']).toFinishAllListeners()
        expect(postCalls).toBe(0)
        expect(logic.values.goalEditorOpen).toBe(true)
        expect(textarea.value).toBe(over501CodePoints)

        // Trimming back to 500 code points (501 UTF-16 units) clears the error and saves.
        fireEvent.change(textarea, { target: { value: valid500CodePoints } })
        expect(textarea.value).toBe(valid500CodePoints)
        expect(document.body.querySelector('[data-attr="inbox-space-goal-text-error"]')).toBeNull()

        fireEvent.click(submitButton)
        await expectLogic(logic).toDispatchActions(['saveGoalSucceeded']).toFinishAllListeners()
        expect(postCalls).toBe(1)
        expect(submittedBody).toEqual({ text: valid500CodePoints })
    })
})
