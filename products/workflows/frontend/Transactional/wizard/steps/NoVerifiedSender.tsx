import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'

export function NoVerifiedSender({ onAddSender }: { onAddSender: () => void }): JSX.Element {
    const { testSenderOffered } = useValues(transactionalEmailWizardLogic)
    const { chooseTestSender } = useActions(transactionalEmailWizardLogic)
    const { integrationsLoading } = useValues(integrationsLogic)
    const { loadIntegrations } = useActions(integrationsLogic)

    return (
        <ProductIntroduction
            titleOverride={testSenderOffered ? 'No verified sending domain yet' : 'Set up a sending domain first'}
            thingName="email sender"
            description={
                testSenderOffered
                    ? 'Transactional emails send from a verified domain. Set one up here, or write the email now with the PostHog test sender and save it. It goes live once your domain is verified.'
                    : "Transactional emails send from a verified domain. Set one up here. Once it's verified, you can finish this email."
            }
            isEmpty
            actionElementOverride={
                <div className="flex gap-2 flex-wrap">
                    {testSenderOffered ? (
                        <LemonButton
                            type="primary"
                            onClick={chooseTestSender}
                            data-attr="transactional-email-wizard-use-test-sender"
                        >
                            Use the PostHog test sender
                        </LemonButton>
                    ) : null}
                    <LemonButton
                        type={testSenderOffered ? 'secondary' : 'primary'}
                        onClick={onAddSender}
                        data-attr="transactional-email-wizard-setup-sender"
                    >
                        Set up a sending domain
                    </LemonButton>
                    {/* Verification can finish after the setup closes, so this picks up the sender then. */}
                    <LemonButton
                        type="secondary"
                        onClick={loadIntegrations}
                        loading={integrationsLoading}
                        data-attr="transactional-email-wizard-check-senders"
                    >
                        Check again
                    </LemonButton>
                </div>
            }
        />
    )
}
