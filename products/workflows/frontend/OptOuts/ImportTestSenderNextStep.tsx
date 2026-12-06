import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { ImportProviderOptionApi, ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { importedTestSenderTemplateIds, importTestSenderLogic } from './importTestSenderLogic'

export function ImportTestSenderNextStep({
    run,
    provider,
}: {
    run: ProviderImportRunApi
    provider: ImportProviderOptionApi
}): JSX.Element | null {
    const logic = importTestSenderLogic({ templateIds: importedTestSenderTemplateIds(run) })
    const { isSending, result, testSenderTemplateId } = useValues(logic)
    const { sendTest } = useActions(logic)
    if (!testSenderTemplateId) {
        // A test refused because the template moved off the test sender still says why.
        return result && 'error' in result ? <div className="text-sm text-danger">{result.error}</div> : null
    }
    return (
        <div className="space-y-2" data-attr={`${provider.key}-import-test-sender`}>
            <LemonBanner type="warning">
                The transactional templates use the PostHog test sender, so they only reach members of your organization
                with a verified email address. Once you verify your sending domain, they move to it on their own.
            </LemonBanner>
            <div className="flex flex-wrap gap-2">
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => sendTest()}
                    loading={isSending}
                    data-attr={`${provider.key}-import-test-sender-send`}
                >
                    Send me a test
                </LemonButton>
                <LemonButton
                    type="secondary"
                    size="small"
                    to={urls.workflowsEmailDomain('new')}
                    data-attr={`${provider.key}-import-test-sender-verify`}
                >
                    Verify a domain
                </LemonButton>
            </div>
            {result && 'sentTo' in result ? (
                <div className="text-sm text-success">
                    <span>Sent to </span>
                    <span translate="no">{result.sentTo}</span>
                    <span>. It comes from the PostHog test sender.</span>
                </div>
            ) : result ? (
                <div className="text-sm text-danger">{result.error}</div>
            ) : null}
        </div>
    )
}
