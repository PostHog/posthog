import posthog from 'posthog-js'

import { IconPullRequest } from '@posthog/icons'
import { LemonTag, Link } from '@posthog/lemon-ui'

import type { LinkedPullRequestApi } from '../../generated/api.schemas'
import type { IssueTrackerKind } from '../TicketLinkedIssuesPanel/issueTrackers'
import { PULL_REQUEST_STATE_LABELS, PULL_REQUEST_STATE_TAG_TYPES } from '../TicketLinkedIssuesPanel/linkedIssueStatus'

export interface LinkedPullRequestListProps {
    provider: IssueTrackerKind
    pullRequests: LinkedPullRequestApi[]
}

/** The pull requests or merge requests that close one linked issue, each with its state. */
export function LinkedPullRequestList({ provider, pullRequests }: LinkedPullRequestListProps): JSX.Element {
    return (
        <ul className="ph-no-capture flex flex-col gap-1">
            {pullRequests.map((pullRequest) => (
                <li key={pullRequest.url} className="flex items-center gap-2 min-w-0 text-xs">
                    <IconPullRequest className="shrink-0 text-muted-alt" />
                    <Link
                        to={pullRequest.url}
                        target="_blank"
                        className="flex-1 min-w-0 truncate"
                        title={`${pullRequest.external_id}: ${pullRequest.title}`}
                        data-attr="ticket-linked-pull-request"
                        onClick={() => {
                            // pinned: analytics event name and properties
                            posthog.capture('support ticket linked pull request clicked', {
                                provider,
                                state: pullRequest.state,
                            })
                        }}
                    >
                        {pullRequest.title}
                    </Link>
                    <LemonTag size="small" type={PULL_REQUEST_STATE_TAG_TYPES[pullRequest.state]} className="shrink-0">
                        {PULL_REQUEST_STATE_LABELS[pullRequest.state]}
                    </LemonTag>
                </li>
            ))}
        </ul>
    )
}
