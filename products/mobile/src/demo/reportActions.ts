import type { ReportTaskActionApi } from '@/api/reports'

const MERGE_REQUEST =
    "Get this approved PR merged. Fix failing CI and resolve any merge conflicts, then use the repository's merge process. Ask me before you make a decision I did not make."
const FIX_CI_REQUEST =
    'Make CI green on this PR. Fix the failing checks and resolve any merge conflicts, then stop. Do not merge it. Ask me before you make a decision I did not make.'
const RESOLVE_CONFLICTS_REQUEST =
    'Resolve the merge conflicts on this PR. Update it from its base branch, keep the intent of both sides, then stop. Do not merge it. Ask me before you make a decision I did not make.'

function pullRequestActions(): ReportTaskActionApi[] {
    return [
        {
            action: 'get_it_merged',
            available: true,
            disabled_reason: null,
            suggested_prompt_index: null,
            text: MERGE_REQUEST,
        },
        {
            action: 'make_it_green',
            available: true,
            disabled_reason: null,
            suggested_prompt_index: null,
            text: FIX_CI_REQUEST,
        },
        {
            action: 'resolve_conflicts',
            available: true,
            disabled_reason: null,
            suggested_prompt_index: null,
            text: RESOLVE_CONFLICTS_REQUEST,
        },
        {
            action: 'implement',
            available: false,
            disabled_reason: 'This report already has a pull request.',
            suggested_prompt_index: null,
            text: '',
        },
    ]
}

function prompts(...texts: string[]): ReportTaskActionApi[] {
    return texts.map((text, index) => ({
        action: 'suggested_prompt',
        available: true,
        disabled_reason: null,
        suggested_prompt_index: index,
        text,
    }))
}

// The approved pull request on the rage-clicks report also conflicts with its base, so it offers all three
// pull request actions.
const DEMO_REPORT_ACTIONS: Record<string, readonly ReportTaskActionApi[]> = {
    'demo-rage-clicks': [
        ...pullRequestActions(),
        ...prompts('Which browsers still fail after the fix?', 'Draft a reply for the Safari tickets'),
    ],
    'demo-report-load-time': prompts(
        'Which reports got slowest?',
        'How much extra database load does this add?',
        'Draft a status update for the team'
    ),
    'demo-resolve-button': prompts('Who used Resolve most before it went missing?', 'Find the PR that removed it'),
}

export function demoReportTaskActions(reportId: string): readonly ReportTaskActionApi[] {
    return DEMO_REPORT_ACTIONS[reportId] ?? []
}
