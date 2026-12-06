import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonBanner } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { senderFrom } from 'scenes/hog-functions/email-templater/emailSenderFields'
import { EmailSenderForm } from 'scenes/hog-functions/email-templater/EmailSenderForm'
import { EmailSenderPicker } from 'scenes/hog-functions/email-templater/EmailSenderPicker'

import { EmailSetupModal } from '../../../Channels/EmailSetup/EmailSetupModal'
import { sandboxSenderLogic } from '../../../Channels/sandboxSenderLogic'
import { TEST_SENDER_SENSITIVE_REASON } from '../../../Channels/testSenderOffer'
import { workflowsEmailSuspensionLogic } from '../../../workflowsEmailSuspensionLogic'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'
import { NoVerifiedSender } from './NoVerifiedSender'

export function SenderStep(): JSX.Element {
    const { draft } = useValues(transactionalEmailWizardLogic)
    const { updateEmail } = useActions(transactionalEmailWizardLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const [senderSetupOpen, setSenderSetupOpen] = useState(false)
    const from = senderFrom(draft.email)

    const finishSenderSetup = (integrationId?: number): void => {
        setSenderSetupOpen(false)
        loadIntegrations()
        if (integrationId && !from.integrationId) {
            updateEmail({ from: { ...from, integrationId } })
        }
    }

    // A new sender swaps the empty state for the picker, so the setup sits outside both to stay open.
    return (
        <>
            <SenderStepContent onAddSender={() => setSenderSetupOpen(true)} />
            {senderSetupOpen ? (
                <EmailSetupModal entry="transactional" onComplete={finishSenderSetup} onClose={finishSenderSetup} />
            ) : null}
        </>
    )
}

function SenderStepContent({ onAddSender }: { onAddSender: () => void }): JSX.Element {
    const { draft, senders, sendsFromTestSender } = useValues(transactionalEmailWizardLogic)
    const { updateEmail } = useActions(transactionalEmailWizardLogic)
    const { integrations, integrationsLoading } = useValues(integrationsLogic)
    const { sandboxStatusLoading } = useValues(sandboxSenderLogic)
    const { suspensionStatusLoading } = useValues(workflowsEmailSuspensionLogic)

    // A failed load clears the loading flag, and falls through to the retry below.
    if (
        (integrations === null && integrationsLoading) ||
        (senders.length === 0 && (sandboxStatusLoading || suspensionStatusLoading))
    ) {
        return <Spinner className="text-lg" />
    }

    if (sendsFromTestSender && draft.sensitive) {
        return (
            <LemonBanner
                type="warning"
                className="max-w-200"
                action={{
                    children: 'Set up a sending domain',
                    onClick: onAddSender,
                    'data-attr': 'transactional-email-wizard-setup-sender',
                }}
            >
                {TEST_SENDER_SENSITIVE_REASON} Turn off Protect sensitive data on the Name step, or set up a sending
                domain.
            </LemonBanner>
        )
    }

    if (sendsFromTestSender) {
        return (
            <LemonBanner
                type="info"
                className="max-w-200"
                action={{
                    children: 'Set up a sending domain',
                    onClick: onAddSender,
                    'data-attr': 'transactional-email-wizard-setup-sender',
                }}
            >
                This email uses the PostHog test sender until you verify a sending domain. Until then, it only reaches
                members of your organization with a verified email address.
            </LemonBanner>
        )
    }

    if (senders.length === 0) {
        return <NoVerifiedSender onAddSender={onAddSender} />
    }

    const from = senderFrom(draft.email)

    return (
        <div className="max-w-160 flex flex-col gap-3 [&>div]:w-full [&>div]:p-0">
            <LemonField.Pure label="Sender">
                <EmailSenderPicker
                    from={from}
                    senders={senders}
                    dataAttrPrefix="transactional-email"
                    onChangeFrom={(next) => updateEmail({ from: next })}
                    onAddSender={onAddSender}
                />
            </LemonField.Pure>
            <EmailSenderForm
                from={from}
                replyTo={draft.email.replyTo}
                senders={senders}
                dataAttrPrefix="transactional-email"
                onChangeFrom={(next) => updateEmail({ from: next })}
                onChangeReplyTo={(replyTo) => updateEmail({ replyTo })}
                onClear={() => updateEmail({ from: { ...from, name: undefined, email: undefined }, replyTo: '' })}
            />
        </div>
    )
}
