import type { LemonTagType } from '@posthog/lemon-ui'

import type { ExternalIssueStatusCategoryEnumApi, ExternalPullRequestStateEnumApi } from '../../generated/api.schemas'

// One color scale for issues and pull requests: not started, in progress, done, dropped.
export const ISSUE_STATUS_TAG_TYPES: Record<ExternalIssueStatusCategoryEnumApi, LemonTagType> = {
    open: 'default',
    in_progress: 'highlight',
    done: 'success',
    canceled: 'muted',
}

export const PULL_REQUEST_STATE_TAG_TYPES: Record<ExternalPullRequestStateEnumApi, LemonTagType> = {
    draft: 'default',
    open: 'highlight',
    merged: 'success',
    closed: 'muted',
}

export const PULL_REQUEST_STATE_LABELS: Record<ExternalPullRequestStateEnumApi, string> = {
    draft: 'Draft',
    open: 'Open',
    merged: 'Merged',
    closed: 'Closed',
}
