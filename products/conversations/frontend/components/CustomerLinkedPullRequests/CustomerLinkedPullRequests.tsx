import { IconPullRequest } from '@posthog/icons'
import { LemonTag } from '@posthog/lemon-ui'

import type { CustomerLinkedPullRequest } from '../../types'
import { ISSUE_STATUS_TAG_TYPES } from '../TicketLinkedIssuesPanel/linkedIssueStatus'

export interface CustomerLinkedPullRequestsProps {
    pullRequests: CustomerLinkedPullRequest[]
}

/** The pull requests that the support team shared on a ticket, as its customer sees them. */
export function CustomerLinkedPullRequests({ pullRequests }: CustomerLinkedPullRequestsProps): JSX.Element {
    return (
        <div className="flex flex-col gap-1 text-xs">
            <span className="text-muted-alt">Linked pull requests</span>
            <ul className="flex flex-col gap-1">
                {pullRequests.map((pullRequest, index) => (
                    // A title can repeat, and the widget API gives no identifier.
                    <li key={index} className="flex items-center gap-2 min-w-0">
                        <IconPullRequest className="shrink-0 text-muted-alt" />
                        <span className="flex-1 min-w-0 truncate" title={pullRequest.title}>
                            {pullRequest.title}
                        </span>
                        {pullRequest.status && pullRequest.status_category ? (
                            <LemonTag
                                size="small"
                                type={ISSUE_STATUS_TAG_TYPES[pullRequest.status_category]}
                                className="shrink-0"
                            >
                                {pullRequest.status}
                            </LemonTag>
                        ) : null}
                    </li>
                ))}
            </ul>
        </div>
    )
}
