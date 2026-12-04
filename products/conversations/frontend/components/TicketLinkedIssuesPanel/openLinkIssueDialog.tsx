import { LemonDialog } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import type { ExternalIssueSearchResultApi } from '../../generated/api.schemas'
import { ExternalIssueSelect } from '../ExternalIssueSelect/ExternalIssueSelect'
import { ISSUE_TRACKER_LABELS, type IssueTrackerIntegration } from './issueTrackers'
import { singleFlight } from './singleFlight'

/** Opens a search for an existing issue to link. The dialog stays open when onSubmit throws. */
export function openLinkIssueDialog({
    integration,
    onSubmit,
}: {
    integration: IssueTrackerIntegration
    onSubmit: (issue: ExternalIssueSearchResultApi) => Promise<void>
}): void {
    LemonDialog.openForm({
        title: `Link ${ISSUE_TRACKER_LABELS[integration.kind]} issue`,
        width: '36rem',
        shouldAwaitSubmit: true,
        primaryButtonProps: { children: 'Link issue' },
        initialValues: { issue: null as ExternalIssueSearchResultApi | null },
        content: (
            <LemonField name="issue" label="Issue">
                <ExternalIssueSelect integrationId={integration.id} kind={integration.kind} />
            </LemonField>
        ),
        errors: {
            issue: (issue) => (!issue ? 'Choose an issue' : undefined),
        },
        onSubmit: singleFlight(async ({ issue }) => {
            if (issue) {
                await onSubmit(issue)
            }
        }),
    })
}
