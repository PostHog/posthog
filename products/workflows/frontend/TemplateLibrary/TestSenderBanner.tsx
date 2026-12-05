import { LemonBanner } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

export function TestSenderBanner(): JSX.Element {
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
                Using the PostHog test sender. Emails only reach members of your organization until you verify a sending
                domain. Once you do, this email moves to it.
            </LemonBanner>
        </div>
    )
}
