import type { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'

import { useStorybookMocks } from '~/mocks/browser'

import { SelfDrivingSection } from './SelfDrivingSection'

// The Autonomy settings. They read the team-wide config (`signals/config`) and the current user's
// personal override (`users/@me/signal_autonomy`), so both GETs are mocked per story to place the
// section in a given state.

interface CardState {
    /** `autostart_enabled` on the team config – the master switch. */
    enabled?: boolean
    /** Team-wide default threshold, always a concrete priority. */
    projectThreshold?: string
    /** Personal override, or null to inherit the project threshold ("Default"). */
    myThreshold?: string | null
    /** Repositories that branch from somewhere other than their default branch. */
    baseBranches?: Record<string, string>
    /** Extra repositories implementation tasks can also write to. */
    implementationRepositories?: string[]
    dailyLimit?: number | null
    reportsToday?: number
    /** Daily spend pacing: whether it is on, today's share in credits, and whether today's share is used. */
    paceDailySpend?: boolean
    dailyAllowanceCredits?: number | null
    dailyPacingLimited?: boolean
    /** Personal opt-in to being added as a GitHub assignee on the implementation PR. */
    githubAssign?: boolean
    /** Whether the project opens self-driving PRs ready for review instead of draft. */
    projectPrReady?: boolean
    /** Personal override for that, or null to follow the project ("Default"). */
    myPrReady?: boolean | null
    /** Whether the project labels self-driving PRs, and the name it labels them with. */
    prLabelEnabled?: boolean
    prLabel?: string | null
    /** Connected integrations the issue tracker picker can choose from. */
    integrations?: Record<string, unknown>[]
    /** Integration id the project already tracks issues in, and where inside it they land. */
    issueTrackingIntegration?: number | null
    issueTrackingConfig?: Record<string, string>
}

const GITHUB_INTEGRATION = { id: 1, kind: 'github', display_name: 'PostHog', config: {}, created_at: '2024-03-01' }

function useAutonomyMocks({
    enabled = true,
    projectThreshold = 'P2',
    myThreshold = null,
    baseBranches = {},
    implementationRepositories = [],
    dailyLimit = null,
    reportsToday = 0,
    paceDailySpend = false,
    dailyAllowanceCredits = null,
    dailyPacingLimited = false,
    githubAssign = false,
    projectPrReady = false,
    myPrReady = null,
    prLabelEnabled = false,
    prLabel = null,
    integrations = [],
    issueTrackingIntegration = null,
    issueTrackingConfig = {},
}: CardState): void {
    useStorybookMocks({
        get: {
            '/api/projects/:team_id/signals/config/': {
                id: 'cfg-1',
                autostart_enabled: enabled,
                default_autostart_priority: projectThreshold,
                autostart_base_branches: baseBranches,
                implementation_repositories: implementationRepositories,
                issue_tracking_integration: issueTrackingIntegration,
                issue_tracking_config: issueTrackingConfig,
                max_reports_per_day: dailyLimit,
                reports_generated_today: reportsToday,
                daily_report_limit_reached: dailyLimit != null && reportsToday >= dailyLimit,
                pace_daily_spend: paceDailySpend,
                daily_spend_allowance_credits: dailyAllowanceCredits,
                daily_spend_pacing_limited: dailyPacingLimited,
                default_open_pull_request_ready: projectPrReady,
                pull_request_label_enabled: prLabelEnabled,
                pull_request_label: prLabel,
            },
            '/api/users/@me/signal_autonomy/': {
                id: 'auto-1',
                autostart_priority: myThreshold,
                slack_notification_channel: null,
                slack_notification_min_priority: null,
                github_assign_on_pull_request: githubAssign,
                github_open_pull_request_ready: myPrReady,
            },
            '/api/projects/:team_id/integrations/': { results: integrations },
        },
    })
}

/** The legacy agents rail: a `w-80` aside with the column's `px-4 py-3`, so the card lays out as in the scene. */
function Card(state: CardState): JSX.Element {
    useAutonomyMocks(state)
    return (
        <div className="w-80 px-4 py-3 bg-surface-secondary">
            <SelfDrivingSection />
        </div>
    )
}

/** The Self-driving settings page: the section at the page's content width, or pinned narrow. */
function SettingsCard({ width, ...state }: CardState & { width: 'wide' | 'narrow' }): JSX.Element {
    useAutonomyMocks(state)
    // 32rem is about what a 1280px window leaves the settings content with the side panel open.
    return (
        <div className={width === 'wide' ? 'w-[56rem] px-6 py-6' : 'w-[32rem] px-6 py-6'}>
            <SelfDrivingSection />
        </div>
    )
}

const meta: Meta = {
    title: 'Scenes-App/Inbox/SelfDrivingSection',
    component: SelfDrivingSection,
    parameters: {
        layout: 'centered',
        viewMode: 'story',
        mockDate: '2024-03-20',
    },
}
export default meta

type Story = StoryObj

// The settings page at full width: controls sit right of their labels.
export const SettingsTab: Story = {
    render: () => <SettingsCard width="wide" dailyLimit={10} reportsToday={3} />,
}

// The settings page in a narrow window: wide controls wrap below their labels, nothing clips.
export const SettingsTabNarrow: Story = {
    render: () => <SettingsCard width="narrow" dailyLimit={10} reportsToday={3} />,
}

// A repository that branches from `develop`: the override list and the Add override button render under Base branches.
export const SettingsTabBaseBranches: Story = {
    render: () => (
        <SettingsCard
            width="wide"
            integrations={[GITHUB_INTEGRATION]}
            baseBranches={{ 'posthog/posthog.com': 'develop' }}
        />
    ),
}

// GitHub disconnected after an override was saved: the override stays readable and removable, the picker hides.
export const SettingsTabBaseBranchesWithoutGitHub: Story = {
    render: () => <SettingsCard width="wide" baseBranches={{ 'posthog/posthog.com': 'develop' }} />,
}

// An assets repository every implementation task can also write to: the list and the Add repository button render.
export const SettingsTabExtraRepositories: Story = {
    render: () => (
        <SettingsCard
            width="wide"
            integrations={[GITHUB_INTEGRATION]}
            implementationRepositories={['posthog/pr-assets']}
        />
    ),
}

// A Jira tracker with a saved project: the target reads as text with a Change button, and no picker mounts.
export const SettingsTabIssueTrackerJira: Story = {
    render: () => (
        <SettingsCard
            width="wide"
            integrations={[
                { id: 2, kind: 'jira', display_name: 'example.atlassian.net', config: {}, created_at: '2024-03-01' },
            ]}
            issueTrackingIntegration={2}
            issueTrackingConfig={{ project_key: 'ENG' }}
        />
    ),
}

// The PR label turned on with a name of the team's own: the name input renders under the row.
export const SettingsTabPullRequestLabel: Story = {
    render: () => <SettingsCard width="wide" prLabelEnabled prLabel="agent-pr" />,
}

// Master switch off on the settings page: the project threshold hides. Base branches and your own threshold stay.
export const SettingsTabDisabled: Story = {
    render: () => <SettingsCard width="wide" enabled={false} />,
}

export const NoDailyLimit: Story = {
    render: () => <Card />,
}

export const DailyLimitSet: Story = {
    render: () => <Card dailyLimit={10} reportsToday={3} />,
}

export const DailyLimitReached: Story = {
    render: () => <Card dailyLimit={10} reportsToday={10} />,
}

export const DailySpendPacingUsed: Story = {
    render: () => <Card paceDailySpend dailyAllowanceCredits={1250} dailyPacingLimited />,
    parameters: { featureFlags: [FEATURE_FLAGS.SELF_DRIVING_DAILY_PACING] },
}

// Personal override set below the project default: the personal threshold reads P1+ while the project stays P2+.
export const PersonalOverride: Story = {
    render: () => <Card myThreshold="P1" />,
}

// No personal override: the personal threshold shows "Default" and inherits the project threshold.
export const PersonalDefault: Story = {
    render: () => <Card myThreshold={null} />,
}

// Personal GitHub assignment opted in: the row's switch reads on.
export const GitHubAssignmentOn: Story = {
    render: () => <Card githubAssign />,
}

// A reviewer who opted into the full CI matrix inside a project that still defaults to draft.
export const PullRequestReadyForReview: Story = {
    render: () => <Card myPrReady />,
}

// Master switch off: the project threshold hides, your own threshold stays because it applies to your other projects.
export const Disabled: Story = {
    render: () => <Card enabled={false} />,
}

// No tracker connected: the issue tracker row offers to connect one.
export const IssueTrackerUnavailable: Story = {
    render: () => <Card />,
}

// A project under a change-management control: every PR gets a GitHub issue in `PostHog/posthog`.
export const IssueTrackerConfigured: Story = {
    render: () => (
        <Card
            integrations={[GITHUB_INTEGRATION]}
            issueTrackingIntegration={1}
            issueTrackingConfig={{ repository: 'posthog' }}
        />
    ),
}
