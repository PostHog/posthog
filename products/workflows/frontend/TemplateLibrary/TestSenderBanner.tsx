import { LemonBanner } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { testSenderMoveNote } from './testSenderMoveNote'

export function TestSenderBanner({ fromAddress }: { fromAddress?: string }): JSX.Element {
    return (
        <div data-attr="transactional-test-sender-banner">
            <LemonBanner
                type="warning"
                action={{
                    children: 'Verify a domain',
                    to: urls.workflowsEmailDomain('new'),
                    'data-attr': 'transactional-test-sender-verify-domain',
                }}
            >
                Using the PostHog test sender. Emails only reach members of your organization with a verified email
                address until you verify a sending domain. <span>{testSenderMoveNote(fromAddress)}</span>
            </LemonBanner>
        </div>
    )
}
