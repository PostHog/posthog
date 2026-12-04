import type { IntegrationKind, IntegrationType } from '~/types'

export const ISSUE_TRACKER_KINDS = ['github', 'gitlab', 'linear', 'jira'] as const satisfies readonly IntegrationKind[]

export type IssueTrackerKind = (typeof ISSUE_TRACKER_KINDS)[number]

export type IssueTrackerIntegration = IntegrationType & { kind: IssueTrackerKind }

export const ISSUE_TRACKER_LABELS: Record<IssueTrackerKind, string> = {
    github: 'GitHub',
    gitlab: 'GitLab',
    linear: 'Linear',
    jira: 'Jira',
}
