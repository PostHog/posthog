import { MOCK_SECOND_BASIC_USER } from 'lib/api.mock'

import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useActions } from 'kea'
import { HttpResponse } from 'msw'
import { useEffect, useState } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import type { ReportPlanApi } from 'products/signals/frontend/generated/api.schemas'
import type { ReportPageApi } from 'products/today/frontend/generated/api.schemas'

import {
    makeReport,
    mockArtefacts,
    mockBranchDiff,
    mockReviewers,
    mockRunLog,
    mockSignals,
    mockTask,
    mockTaskRun,
    pullRequestReports,
    reportTabReports,
    runReportsMany,
} from '../../__mocks__/inboxMocks'
import { reportMetricQueryHandler, reportMetricsFixture } from '../../__mocks__/reportMetricMocks'
import { inboxReportDetailLogic } from '../../logics/inboxReportDetailLogic'
import { SignalReport, SignalReportArtefact, SignalReportStatus } from '../../types'
import { AgentRunDetail } from './AgentRunDetail'
import { ArtefactLogList } from './ArtefactLogList'
import { ReportDetail } from './ReportDetail'
import { ReportNotesSection } from './ReportNotesSection'
import { ReportStatusSection } from './ReportStatusSection'

const mixedPrChecks = {
    checks: [
        {
            name: 'Frontend CI / TypeScript check',
            status: 'completed',
            conclusion: 'failure',
            url: 'https://github.com/PostHog/posthog/actions/runs/12001/jobs/1',
        },
        {
            name: 'Backend CI / Django tests: Core (persons-on-events off), Python 3.13, ClickHouse 26.3',
            status: 'in_progress',
            conclusion: null,
            url: 'https://github.com/PostHog/posthog/actions/runs/12001/jobs/2',
        },
        {
            name: 'Product analytics / Jest',
            status: 'completed',
            conclusion: 'success',
            url: 'https://github.com/PostHog/posthog/actions/runs/12001/jobs/3',
        },
        {
            name: 'Visual regression',
            status: 'completed',
            conclusion: 'cancelled',
            url: 'https://github.com/PostHog/posthog/actions/runs/12001/jobs/4',
        },
        {
            name: 'Dependency review',
            status: 'completed',
            conclusion: 'stale',
            url: 'https://github.com/PostHog/posthog/actions/runs/12001/jobs/5',
        },
        {
            name: 'Codecov / project',
            status: 'completed',
            conclusion: 'neutral',
            url: 'https://app.codecov.io/gh/PostHog/posthog',
        },
    ],
}

const successfulPrChecks = {
    checks: [
        'CI preflight',
        'Frontend CI / TypeScript check',
        'Frontend CI / Jest',
        'Backend CI / Django tests',
        'Visual regression',
    ].map((name, index) => ({
        name,
        status: 'completed',
        conclusion: 'success',
        url: `https://github.com/PostHog/posthog/actions/runs/12002/jobs/${index + 1}`,
    })),
}

// Detail-body stories. Each detail component mounts the keyed `inboxReportDetailLogic`,
// which fetches artefacts / signals / tasks – mocked here. Polish the two-column detail
// layout (summary, evidence, runs, reviewers) against the desktop detail views.

const detailMocks = mswDecorator({
    get: {
        '/api/projects/:id/signals/reports/:reportId/feedback_state/': { sentiment: null, note: '' },
        '/api/projects/:id/signals/reports/:reportId/artefacts': (req) => {
            const reportId = req.params.reportId as string
            return [200, mockArtefacts(reportId)]
        },
        '/api/projects/:id/signals/reports/:reportId/checks/': (req) => [
            200,
            {
                count: req.params.reportId === reportTabReports[0].id ? 1 : 0,
                results:
                    req.params.reportId === reportTabReports[0].id
                        ? [
                              {
                                  id: 'expected-outcome-check',
                                  title: 'API key validation errors fall to at most 50 in 14 days',
                                  rationale: 'The form should show users why their key could not be created.',
                                  kind: 'metric_threshold',
                                  status: 'pending',
                                  config: {
                                      metric_id: reportMetricsFixture[0].metric_id,
                                      query: reportMetricsFixture[0].query,
                                      metric_kind: reportMetricsFixture[0].kind,
                                      value_format: reportMetricsFixture[0].value_format,
                                      unit: reportMetricsFixture[0].unit,
                                      comparison: { operator: 'lte', value: 50 },
                                      baseline_value: 80,
                                  },
                                  approved_at: null,
                                  next_run_at: '2026-09-12T00:00:00Z',
                                  soak_minutes: 20160,
                                  run_interval_minutes: null,
                                  runs_remaining: 1,
                                  expires_at: '2026-10-12T00:00:00Z',
                                  last_run_at: null,
                                  last_outcome: null,
                                  dispatched_at: null,
                                  consecutive_errors: 0,
                                  created_at: '2026-08-29T00:00:00Z',
                                  updated_at: '2026-08-29T00:00:00Z',
                              },
                          ]
                        : [],
            },
        ],
        '/api/projects/:id/signals/reports/:reportId/artefacts/:artefactId/diff/': () => [200, mockBranchDiff()],
        '/api/projects/:id/signals/reports/:reportId/signals': (req) => [
            200,
            { report: null, signals: mockSignals(req.params.reportId as string, 4) },
        ],
        '/api/projects/:id/signals/reports/:reportId/pr_checks/': (req) => [
            200,
            req.params.reportId === pullRequestReports[1].id ? successfulPrChecks : mixedPrChecks,
        ],
        '/api/projects/:id/signals/reports/:reportId/pr_comments/': () => [200, { comments: [] }],
        '/api/projects/:id/signals/reports/available_reviewers': () => [200, mockReviewers],
        // Terminal run status so the inline run viewer replays its static log instead of opening SSE.
        '/api/projects/:id/tasks/:taskId': (req) => [200, mockTask(req.params.taskId as string, 'completed')],
        '/api/projects/:id/tasks/:taskId/runs/:runId': (req) => [
            200,
            mockTaskRun(req.params.taskId as string, req.params.runId as string),
        ],
        '/api/projects/:id/tasks/:taskId/runs/:runId/log_entries': () => new HttpResponse(mockRunLog()),
    },
    post: {
        '/api/environments/:team_id/query/:kind/': reportMetricQueryHandler,
    },
})

const readyToImplementMocks = mswDecorator({
    get: {
        '/api/projects/:id/signals/reports/:reportId/artefacts': (req) => {
            const artefacts = mockArtefacts(req.params.reportId as string)
            return [
                200,
                {
                    ...artefacts,
                    results: artefacts.results.filter((artefact) => artefact.type !== 'task_run'),
                },
            ]
        },
    },
})

const meta: Meta = {
    title: 'Scenes-App/Inbox/Detail',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-06-11',
        featureFlags: {
            [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: true,
            [FEATURE_FLAGS.SIGNALS_REPORT_MONITORING]: true,
        },
    },
    decorators: [detailMocks],
}
export default meta

type Story = StoryObj

function Frame({ children }: { children: React.ReactNode }): JSX.Element {
    return <div className="bg-primary min-h-screen py-4">{children}</div>
}

export const StatusBlock: Story = {
    render: function RenderStatusBlock() {
        const [priority, setPriority] = useState<NonNullable<SignalReport['priority']>>('P1')
        const [selectedPullRequestUrl, setSelectedPullRequestUrl] = useState(
            'https://github.com/PostHog/posthog/pull/12002'
        )
        const report = makeReport({
            status: SignalReportStatus.READY,
            priority,
            actionability: 'immediately_actionable',
            repo_slug: 'posthog/posthog',
            implementation_pr_url: 'https://github.com/PostHog/posthog/pull/12002',
            implementation_pr_state: 'open',
            pull_requests: [
                {
                    id: '019e64b8-0000-7000-8000-000000000101',
                    url: 'https://github.com/PostHog/posthog/pull/12002',
                    state: 'open',
                    merged: false,
                    review_decision: 'approved',
                    merged_at: null,
                    claim_id: null,
                    attached_at: null,
                    attached_by: null,
                },
                {
                    id: '019e64b8-0000-7000-8000-000000000102',
                    url: 'https://github.com/PostHog/posthog-js/pull/12003',
                    state: 'merged',
                    merged: true,
                    review_decision: 'approved',
                    merged_at: '2026-06-11T10:00:00Z',
                    claim_id: null,
                    attached_at: null,
                    attached_by: null,
                },
            ],
            assignee: {
                claim_id: '019e64b8-0000-7000-8000-000000000099',
                kind: 'agent',
                user: null,
                task_id: null,
                agent: 'Build agent',
                claimed_at: '2026-06-11T10:00:00Z',
                responsible_user: null,
            },
        })
        return (
            <Frame>
                <div className="w-[26rem] border border-primary bg-surface-primary p-5">
                    <ReportStatusSection
                        report={report}
                        onPriorityChange={setPriority}
                        selectedPullRequestUrl={selectedPullRequestUrl}
                        onSelectPullRequest={setSelectedPullRequestUrl}
                    />
                </div>
            </Frame>
        )
    },
}

export const StatusBlockWithEditableDecisions: Story = {
    parameters: {
        featureFlags: { [FEATURE_FLAGS.INBOX_REPORT_EDITABLE_DECISIONS]: true },
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/integrations/': {
                    results: [
                        { id: 1, kind: 'github', display_name: 'example-org', created_at: '2026-01-01T00:00:00Z' },
                    ],
                    next: null,
                },
                '/api/projects/:id/integrations/1/github_repos/': {
                    repositories: [
                        { id: 1, name: 'web-app', full_name: 'example-org/web-app' },
                        { id: 2, name: 'api', full_name: 'example-org/api' },
                        { id: 3, name: 'legacy', full_name: 'example-org/legacy', archived: true },
                    ],
                    has_more: false,
                },
            },
        }),
    ],
    render: function RenderStatusBlockWithEditableDecisions() {
        const [priority, setPriority] = useState<NonNullable<SignalReport['priority']>>('P1')
        const [repository, setRepository] = useState('example-org/web-app')
        const [actionability, setActionability] =
            useState<NonNullable<SignalReport['actionability']>>('immediately_actionable')
        const [alreadyAddressed, setAlreadyAddressed] = useState(false)
        const report = makeReport({
            status: SignalReportStatus.READY,
            priority,
            actionability,
            already_addressed: alreadyAddressed,
            repo_slug: repository,
            pull_requests: [],
        })
        const agentJudgment = {
            person: null,
            agent: null,
            setAt: '2026-06-09T09:00:00Z',
            reason: 'The failing request path and the checkout handler are both named, and no open pull request covers them.',
            previousValue: null,
        }
        return (
            <Frame>
                <div className="w-[26rem] border border-primary bg-surface-primary p-5">
                    <ReportStatusSection
                        report={report}
                        onPriorityChange={setPriority}
                        onRepositoryChange={setRepository}
                        onActionabilityChange={(change) =>
                            'actionability' in change
                                ? setActionability(change.actionability)
                                : setAlreadyAddressed(change.alreadyAddressed)
                        }
                        decisionAttributions={{
                            repository: {
                                person: null,
                                agent: null,
                                setAt: '2026-06-09T09:00:00Z',
                                reason: 'The stack trace points at files under src/checkout/ in this repository.',
                                previousValue: null,
                            },
                            priority: {
                                person: { ...MOCK_SECOND_BASIC_USER, last_name: 'Dawson' },
                                agent: null,
                                setAt: '2026-06-10T08:00:00Z',
                                reason: null,
                                previousValue: 'P3',
                            },
                            actionability: agentJudgment,
                            already_addressed: agentJudgment,
                        }}
                    />
                </div>
            </Frame>
        )
    },
}

export const StatusBlockWithOnePullRequest: Story = {
    parameters: {
        featureFlags: { [FEATURE_FLAGS.INBOX_REPORT_EDITABLE_DECISIONS]: true },
        testOptions: { snapshotBrowsers: [] },
    },
    render: function RenderStatusBlockWithOnePullRequest() {
        const [priority, setPriority] = useState<NonNullable<SignalReport['priority']>>('P2')
        const report = makeReport({
            status: SignalReportStatus.READY,
            priority,
            repo_slug: 'example-org/web-app',
            pull_requests: [
                {
                    id: '019e64b8-0000-7000-8000-000000000201',
                    url: 'https://github.com/example-org/web-app/pull/12004',
                    state: 'draft',
                    merged: false,
                    review_decision: 'review_required',
                    merged_at: null,
                    claim_id: null,
                    attached_at: null,
                    attached_by: null,
                },
            ],
        })
        return (
            <Frame>
                <div className="w-[26rem] border border-primary bg-surface-primary p-5">
                    <ReportStatusSection report={report} onPriorityChange={setPriority} />
                </div>
            </Frame>
        )
    },
}

export const Report: Story = {
    render: () => (
        <Frame>
            <ReportDetail report={reportTabReports[0]} />
        </Frame>
    ),
}

export const ReportReadyToImplement: Story = {
    decorators: [readyToImplementMocks],
    render: () => (
        <Frame>
            <ReportDetail
                report={{
                    ...reportTabReports[0],
                    summary: `${reportTabReports[0].summary}\n\n## Solution\n\nValidate each recipient before the form sends the invitation request. Show a field error for an empty email address.`,
                }}
            />
        </Frame>
    ),
}

export const ReportViewTaskButtonInHeader: Story = {
    ...ReportReadyToImplement,
    decorators: [],
    parameters: {
        testOptions: { snapshotBrowsers: [] },
    },
}

export const ReportWithoutCodeAccess: Story = {
    ...ReportReadyToImplement,
    parameters: {
        featureFlags: { ...meta.parameters?.featureFlags, [FEATURE_FLAGS.SELF_DRIVING_GITHUB_OPTIONAL]: true },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/integrations/': { results: [], next: null, count: 0 },
                '/api/projects/:id/signals/onboarding/': {
                    draft: null,
                    completed_at: null,
                    github_optional_available: true,
                },
                '/api/projects/:id/signals/reports/:reportId/artefacts': (req) => {
                    const results = mockArtefacts(req.params.reportId as string).results.filter(
                        (artefact) => !['commit', 'suggested_reviewers', 'task_run'].includes(artefact.type)
                    )
                    return [200, { results, count: results.length }]
                },
            },
        }),
    ],
    render: () => (
        <Frame>
            <ReportDetail
                report={{
                    ...reportTabReports[0],
                    research_context: { mode: 'data_only', repository_status: 'no_integration' },
                }}
            />
        </Frame>
    ),
}

export const ReportClaimedByTeammate: Story = {
    decorators: [readyToImplementMocks],
    render: () => (
        <Frame>
            <ReportDetail
                report={{
                    ...reportTabReports[0],
                    assignee: {
                        claim_id: '019e64b8-0000-7000-8000-000000000098',
                        kind: 'user',
                        user: { id: 1, uuid: 'u-1', email: 'octo@example.com', first_name: 'Octo', last_name: 'Cat' },
                        task_id: null,
                        agent: null,
                        claimed_at: '2026-06-10T10:00:00Z',
                        responsible_user: {
                            id: 1,
                            uuid: 'u-1',
                            email: 'octo@example.com',
                            first_name: 'Octo',
                            last_name: 'Cat',
                        },
                    },
                }}
            />
        </Frame>
    ),
}

const NOTES_REPORT_ID = reportTabReports[0].id
const NOTES_ROLE_ID = '0190f3a1-7d2e-7c41-9a3b-5e6f7a8b9c0d'

// The active note is still listed; the retired one is gone from the list, so its entry reads inactive.
const reportNotesMocks = mswDecorator({
    get: {
        '/api/projects/:id/signals/scout/notes/': () => [
            200,
            [
                {
                    id: 'note-active',
                    skill_name: 'signals-scout-checkout',
                    content: `Note on inbox report \`${NOTES_REPORT_ID}\`:\n\nThe checkout flow is being rebuilt next month.`,
                    created_at: '2026-06-10T09:00:00Z',
                    expires_at: null,
                    created_by_name: 'Octo Cat',
                    origin: 'human',
                },
            ],
        ],
        '/api/projects/:id/signals/scout/configs/': () => [
            200,
            [{ id: 'config-checkout', skill_name: 'signals-scout-checkout', display_name: 'Checkout watcher' }],
        ],
        '/api/organizations/:organization_id/roles/': () => [
            200,
            { results: [{ id: NOTES_ROLE_ID, name: 'Checkout team', members: [] }], count: 1 },
        ],
    },
})

const NOTE_AUTHOR = {
    type: 'human' as const,
    id: 1,
    uuid: 'u-1',
    distinct_id: 'u-1',
    email: 'octo@example.com',
    first_name: 'Octo',
}

const noteArtefacts: SignalReportArtefact[] = [
    {
        id: 'artefact-scout-note-active',
        type: 'scout_note_left',
        content: {
            note: 'The checkout flow is being rebuilt next month. Focus on the new flow instead.',
            skill_name: 'signals-scout-checkout',
            scout_note_id: 'note-active',
        },
        created_at: '2026-06-10T09:00:00Z',
        created_by: NOTE_AUTHOR,
        actor_kind: 'user',
    },
    {
        id: 'artefact-scout-note-retired',
        type: 'scout_note_left',
        content: { note: 'Anything under /legacy is out of scope.', skill_name: '', scout_note_id: 'note-retired' },
        created_at: '2026-06-09T09:00:00Z',
        created_by: NOTE_AUTHOR,
        actor_kind: 'user',
    },
    {
        id: 'artefact-note',
        type: 'note',
        content: {
            note: `Support confirmed two more customers hit this on Monday. @member:${MOCK_SECOND_BASIC_USER.id} @role:${NOTES_ROLE_ID} can you take a look?`,
        },
        created_at: '2026-06-08T09:00:00Z',
        created_by: NOTE_AUTHOR,
        actor_kind: 'user',
    },
    {
        id: 'artefact-agent-note',
        type: 'note',
        content: { note: 'Confirmed the validation gap reproduces on an empty recipient row.' },
        created_at: '2026-06-07T09:00:00Z',
        task_id: 'task-research',
        actor_kind: 'task',
    },
]

// The notes under the report body. The agent's note stays out of the list, and the retired note reads inactive.
export const ReportNotes: Story = {
    parameters: {
        featureFlags: { ...meta.parameters?.featureFlags, [FEATURE_FLAGS.SIGNALS_REPORT_NOTE_MENTIONS]: true },
    },
    decorators: [
        reportNotesMocks,
        mswDecorator({
            get: {
                '/api/projects/:id/signals/reports/:reportId/artefacts': () => [
                    200,
                    { results: noteArtefacts, count: noteArtefacts.length },
                ],
            },
        }),
    ],
    render: () => (
        <Frame>
            <div className="w-full max-w-[44rem] border border-primary bg-surface-primary p-5">
                <ReportNotesSection report={{ ...reportTabReports[0], scout_name: 'signals-scout-checkout' }} />
            </div>
        </Frame>
    ),
}

// The activity log alone at rail width: in the full detail it sits collapsed below the snapshot's fold.
export const ActivityNotes: Story = {
    decorators: [reportNotesMocks],
    parameters: {
        featureFlags: { ...meta.parameters?.featureFlags, [FEATURE_FLAGS.SIGNALS_REPORT_NOTES]: true },
    },
    render: () => (
        <Frame>
            <div className="w-[26rem] border border-primary bg-surface-primary p-5">
                <ArtefactLogList reportId={NOTES_REPORT_ID} artefacts={noteArtefacts} />
            </div>
        </Frame>
    ),
}

const quillReportPage: ReportPageApi = {
    lead: 'The invite form accepts a recipient row without an email address, so the request fails after submit.',
    proposal: 'Validate each recipient row before submit, and show the error next to the row that fails.',
    impact_sentence: '',
    named_pull_request: null,
    solution_names_pull_request: false,
    evidence: [],
    source_count: 12,
    impact_numbers: [],
    last_seen: null,
}

const quillReport: SignalReport = {
    ...reportTabReports[0],
    title: 'The invite form fails for a recipient row without an email address',
    summary: [
        'The invite form accepts a recipient row without an email address, so the request fails after submit.',
        '## Problem',
        'The handler that validates the recipient list reads the email address of each row. A row without one raises an error, and the person sees a general error message.',
        '## Impact',
        'People who paste a list with an empty line cannot send any invite. Four people tried three times and then left the page.',
        '## Solution',
        'Validate each recipient row before submit, and show the error next to the row that fails.',
        '## Expected impact',
        'After the fix, the invite request should not fail for a row without an email address.',
    ].join('\n\n'),
    metrics: reportMetricsFixture.slice(0, 1),
    source_products: ['error_tracking', 'session_replay'],
    scout_name: 'signals-scout-checkout',
    assignee: {
        claim_id: '019e64b8-0000-7000-8000-000000000098',
        kind: 'user',
        user: { id: 1, uuid: 'u-1', email: 'octo@example.com', first_name: 'Octo', last_name: 'Cat' },
        task_id: null,
        agent: null,
        claimed_at: '2026-06-10T10:00:00Z',
        responsible_user: { id: 1, uuid: 'u-1', email: 'octo@example.com', first_name: 'Octo', last_name: 'Cat' },
    },
}

// The Home report data and the notes that the Quill report top reads.
const quillReportMocksFor = (report: SignalReport): Decorator =>
    mswDecorator({
        get: {
            '/api/projects/:id/signals/reports/': { results: [], count: 0, next: null },
            '/api/projects/:id/signals/reports/available_reviewers/': () => [200, mockReviewers],
            '/api/projects/:id/signals/reports/:reportId/': () => [200, report],
            '/api/projects/:id/today/reports/:reportId/page/': () => [200, quillReportPage],
            '/api/projects/:id/signals/reports/:reportId/artefacts': (req) => {
                const artefacts = mockArtefacts(req.params.reportId as string)
                const results = [
                    ...artefacts.results.filter((artefact) => artefact.type !== 'task_run'),
                    ...noteArtefacts,
                ]
                return [200, { ...artefacts, results, count: results.length }]
            },
            '/api/projects/:id/file_system/frequent/': [],
            '/api/projects/:id/today/highlights/': {
                status: 'ready',
                generated_at: null,
                day: '2026-08-29',
                refresh_at: '2026-08-30T00:00:00Z',
                pulse: [],
                pulse_slots: [],
                items: [],
                pins: [],
            },
            '/api/projects/:id/today/pulse_pins/': { pins: [], hidden: [] },
            '/api/organizations/:organization_id/product_push_campaign/active/': () => [204],
        },
    })

const quillReportMocks = quillReportMocksFor(quillReport)

// The Home report styles break on the `main-content` container, which the app shell declares.
const mainContentContainer: Decorator = (Story) => (
    <div className="@container/main-content">
        <Story />
    </div>
)

const quillReportFlags = {
    ...meta.parameters?.featureFlags,
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SIGNALS_REPORT_NOTES]: true,
    [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: true,
    [FEATURE_FLAGS.SIGNALS_REPORT_MONITORING]: true,
}

// The report behind `today-rail-nav`. A claimed report opens on the Execute stage.
export const QuillReport: Story = {
    decorators: [reportNotesMocks, quillReportMocks, mainContentContainer],
    parameters: {
        mockDate: '2026-08-29',
        featureFlags: quillReportFlags,
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="inbox-report-activity"] li' },
    },
    render: () => <ReportDetail report={quillReport} />,
}

const unclaimedQuillReport: SignalReport = { ...quillReport, assignee: null }

// A report with no work on it opens on the Spec stage.
export const QuillReportUnclaimed: Story = {
    ...QuillReport,
    decorators: [reportNotesMocks, quillReportMocksFor(unclaimedQuillReport), mainContentContainer],
    parameters: {
        ...QuillReport.parameters,
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="inbox-report-evidence-row"]' },
    },
    render: () => <ReportDetail report={unclaimedQuillReport} />,
}

const monitoringQuillReport: SignalReport = {
    ...quillReport,
    status: SignalReportStatus.MONITORING,
    monitoring_started_at: '2026-08-27T09:00:00Z',
}

// A report in monitoring opens on the Measure stage.
export const QuillReportMonitoring: Story = {
    ...QuillReport,
    decorators: [reportNotesMocks, quillReportMocksFor(monitoringQuillReport), mainContentContainer],
    parameters: {
        ...QuillReport.parameters,
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="inbox-report-check"]' },
    },
    render: () => <ReportDetail report={monitoringQuillReport} />,
}

const taggedQuillReport: SignalReport = {
    ...unclaimedQuillReport,
    tags: ['invites', 'forms', 'validation', 'onboarding', 'errors'],
}

// Five tags show three chips and a `+2` chip.
export const QuillReportWithTags: Story = {
    ...QuillReportUnclaimed,
    decorators: [reportNotesMocks, quillReportMocksFor(taggedQuillReport), mainContentContainer],
    parameters: {
        ...QuillReportUnclaimed.parameters,
        featureFlags: { ...quillReportFlags, [FEATURE_FLAGS.INBOX_TAG_FILTER]: true },
    },
    render: () => <ReportDetail report={taggedQuillReport} />,
}

export const QuillReportPhone: Story = {
    ...QuillReportUnclaimed,
    parameters: {
        ...QuillReportUnclaimed.parameters,
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: '[data-attr="inbox-report-evidence-row"]',
            viewport: { width: 390, height: 844 },
        },
    },
}

export const ReportWithMetrics: Story = {
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    ...reportTabReports[0],
                    title: 'Creating an API key does nothing when validation fails',
                    summary: [
                        'The Create key button swallows its own validation error, so people click it repeatedly and leave settings without a key.',
                        '## Problem',
                        'When the new API key form fails validation, the click handler returns early before the error state reaches the form. The button stays enabled and nothing renders.',
                        '## Impact',
                        'People creating keys are usually mid-setup, wiring an SDK or a CI job, so a silent failure here stalls an integration without leaving an error event behind.',
                        '## Solution',
                        'Set the form errors before the early return so the existing error rendering works again, and give the button a disabled reason while the request is in flight.',
                    ].join('\n\n'),
                    metrics: reportMetricsFixture,
                })}
            />
        </Frame>
    ),
}

export const ReportWithFollowUpMetric: Story = {
    parameters: {
        mockDate: '2026-08-29',
        featureFlags: {
            [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: true,
            [FEATURE_FLAGS.SIGNALS_REPORT_MONITORING]: true,
        },
    },
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    ...reportTabReports[0],
                    title: 'Creating an API key does nothing when validation fails',
                    summary: [
                        'People cannot finish setup when the API key form hides validation errors.',
                        '## Problem',
                        'The form does not show the error after the Create key button is clicked.',
                        '## Expected impact',
                        'After the fix, fewer people should click Create key without getting a response.',
                        '## Solution',
                        'Show the validation error in the form.',
                    ].join('\n\n'),
                    metrics: reportMetricsFixture.slice(0, 1),
                })}
            />
        </Frame>
    ),
}

export const ReportWithFollowUpMetricHidden: Story = {
    ...ReportWithFollowUpMetric,
    parameters: {
        mockDate: '2026-08-29',
        featureFlags: {
            [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: true,
            [FEATURE_FLAGS.SIGNALS_REPORT_MONITORING]: false,
        },
    },
}

export const ReportReadyToMonitor: Story = {
    parameters: {
        mockDate: '2026-08-29',
        testOptions: { snapshotBrowsers: [] },
    },
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    ...reportTabReports[0],
                    title: 'Creating an API key does nothing when validation fails',
                    metrics: reportMetricsFixture.slice(0, 1),
                    monitoring_started_at: null,
                })}
            />
        </Frame>
    ),
}

export const ReportFollowUpPending: Story = {
    parameters: {
        featureFlags: {},
    },
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    ...reportTabReports[0],
                    status: SignalReportStatus.IN_PROGRESS,
                    summary: null,
                    metrics: [],
                })}
            />
        </Frame>
    ),
}

export const ReportMinimal: Story = {
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    title: 'No summary yet',
                    summary: null,
                    status: SignalReportStatus.CANDIDATE,
                    signal_count: 1,
                })}
            />
        </Frame>
    ),
}

const exportsPlan: ReportPlanApi = {
    id: '019e64b8-0000-7000-8000-000000000201',
    title: 'feat(exports): Make large exports reliable',
    status: 'ready',
    steps: [
        {
            id: '019e64b8-0000-7000-8000-000000000211',
            title: 'feat(exports): Split large exports into chunks',
            status: 'resolved',
            depends_on: [],
            implementation_pr_url: 'https://github.com/example/app/pull/41',
            implementation_pr_state: 'merged',
            suppression_source: null,
        },
        {
            id: '019e64b8-0000-7000-8000-000000000212',
            title: 'feat(exports): Retry failed chunks with backoff',
            status: 'ready',
            depends_on: ['019e64b8-0000-7000-8000-000000000211'],
            implementation_pr_url: 'https://github.com/example/app/pull/42',
            implementation_pr_state: 'open',
            suppression_source: null,
        },
        {
            id: '019e64b8-0000-7000-8000-000000000213',
            title: 'feat(exports): Show export progress while it runs',
            status: 'ready',
            depends_on: ['019e64b8-0000-7000-8000-000000000212'],
            implementation_pr_url: null,
            implementation_pr_state: null,
            suppression_source: null,
        },
    ],
}

export const ReportPlanStep: Story = {
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    id: exportsPlan.steps[1].id,
                    title: exportsPlan.steps[1].title,
                    summary:
                        'Retry a failed chunk up to three times with exponential backoff before the export fails. ' +
                        'Keep the chunks that already succeeded.\n\n## Plan\n\n' +
                        `This is layer 2 of 3 of the plan '${exportsPlan.title}'.`,
                    priority: 'P2',
                    actionability: 'immediately_actionable',
                    plan: exportsPlan,
                })}
            />
        </Frame>
    ),
}

export const ReportPlan: Story = {
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    id: exportsPlan.id,
                    title: exportsPlan.title,
                    summary:
                        'Large exports time out and leave people without their data.\n\n## Problem\n\n' +
                        'An export runs as one job, so one slow query fails the whole export.\n\n## Solution\n\n' +
                        'Split exports into chunks, retry the chunks that fail, and show progress while it runs.',
                    priority: 'P2',
                    actionability: 'immediately_actionable',
                    plan: exportsPlan,
                })}
            />
        </Frame>
    ),
}

export const PullRequest: Story = {
    render: () => (
        <Frame>
            <ReportDetail report={pullRequestReports[0]} />
        </Frame>
    ),
}

export const PullRequestStack: Story = {
    render: () => (
        <Frame>
            <ReportDetail
                report={makeReport({
                    ...pullRequestReports[0],
                    pull_requests: [1, 2].map((number) => ({
                        id: `019e64b8-0000-7000-8000-00000000000${number}`,
                        url: `https://github.com/example/app/pull/${number}`,
                        state: number === 1 ? 'merged' : 'open',
                        merged: number === 1,
                        review_decision: number === 1 ? 'approved' : 'review_required',
                        merged_at: number === 1 ? '2026-06-11T10:00:00Z' : null,
                        claim_id: null,
                        attached_at: null,
                        attached_by: null,
                    })),
                })}
            />
        </Frame>
    ),
}

export const PullRequestChecksPassing: Story = {
    render: () => (
        <Frame>
            <ReportDetail report={pullRequestReports[1]} />
        </Frame>
    ),
}

// Opens the "Files changed" tab: the file tree beside the branch diff from `mockBranchDiff()`.
function FilesChangedTab({ report }: { report: SignalReport }): JSX.Element {
    const { setDetailTab } = useActions(inboxReportDetailLogic({ reportId: report.id, report }))
    useEffect(() => setDetailTab('files'), [setDetailTab])
    return <ReportDetail report={report} />
}

export const PullRequestFilesChanged: Story = {
    render: () => (
        <Frame>
            <FilesChangedTab report={pullRequestReports[0]} />
        </Frame>
    ),
}

export const RunInProgress: Story = {
    render: () => (
        <Frame>
            <AgentRunDetail report={runReportsMany.find((r) => r.status === SignalReportStatus.IN_PROGRESS)!} />
        </Frame>
    ),
}

export const RunFailed: Story = {
    render: () => (
        <Frame>
            <AgentRunDetail report={runReportsMany.find((r) => r.status === SignalReportStatus.FAILED)!} />
        </Frame>
    ),
}

export const RunReady: Story = {
    render: () => (
        <Frame>
            <AgentRunDetail report={pullRequestReports[0]} />
        </Frame>
    ),
}

// Inline review threads anchored onto the branch diff from `mockBranchDiff()`, with the viewer's own
// GitHub identity connected so the composer, the edit/delete affordances and the reaction pills all
// render. The default `detailMocks` return no comments and no personal connection, which is the
// empty state the other PR stories cover.
const reviewComment = (
    overrides: Partial<Record<string, unknown>> & { id: string; body: string }
): Record<string, unknown> => ({
    author: 'octocat',
    author_avatar_url: null,
    created_at: '2026-06-11T09:00:00Z',
    url: `https://github.com/PostHog/posthog/pull/12001#discussion_r${overrides.id}`,
    comment_type: 'review',
    path: 'frontend/src/scenes/invites/inviteLogic.ts',
    line: 45,
    start_line: null,
    side: 'RIGHT',
    diff_hunk: null,
    in_reply_to_id: null,
    commit_id: 'abc123',
    reactions: [],
    ...overrides,
})

const inlineReviewComments = [
    reviewComment({
        id: '1',
        author: 'twixes',
        body: 'Should this bail out before the toast fires? Right now an empty list still hits the loading state for a frame.',
        reactions: [{ id: '11', content: '+1', user_login: 'octocat' }],
    }),
    reviewComment({
        id: '2',
        author: 'octocat',
        body: 'Good catch, the early return covers it. Moved the guard above the toast.',
        in_reply_to_id: '1',
        created_at: '2026-06-11T09:12:00Z',
    }),
    reviewComment({
        id: '3',
        author: 'twixes',
        body: 'Worth trimming here too, so a whitespace-only name does not count as a recipient.',
        path: 'frontend/src/scenes/invites/InviteRow.tsx',
        line: 12,
        created_at: '2026-06-11T09:20:00Z',
        reactions: [
            { id: '31', content: 'heart', user_login: 'octocat' },
            { id: '32', content: 'rocket', user_login: 'twixes' },
        ],
    }),
]

const inlineReviewMocks = mswDecorator({
    get: {
        '/api/projects/:id/signals/reports/:reportId/pr_comments/': () => [200, { comments: inlineReviewComments }],
        '/api/users/@me/integrations/': () => [
            200,
            {
                results: [
                    {
                        id: 1,
                        installation_id: '12345',
                        repository_selection: 'all',
                        account: { type: 'Organization', name: 'PostHog' },
                        github_login: 'twixes',
                        uses_shared_installation: true,
                        created_at: '2026-05-01T00:00:00Z',
                    },
                ],
            },
        ],
    },
})

export const PullRequestInlineReview: Story = {
    decorators: [inlineReviewMocks],
    render: () => (
        <Frame>
            <ReportDetail report={pullRequestReports[0]} />
        </Frame>
    ),
}
