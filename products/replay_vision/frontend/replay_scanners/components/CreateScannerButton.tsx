import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { AIConsentPopoverWrapper } from 'scenes/settings/organization/AIConsentPopoverWrapper'
import { urls } from 'scenes/urls'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import { getReplayVisionEditDisabledReason } from '../../utils/accessControl'

/**
 * "Create scanner" CTA that requires the organization to have approved AI data processing first.
 * When consent is missing, clicking surfaces the AI consent popover; approving flows straight into
 * the create-scanner journey, so the empty state stays the same whether or not consent is set.
 */
export function CreateScannerButton({
    acceptedLabel,
    dataAttr,
    size = 'small',
    type = 'primary',
    fullWidth = false,
    className,
}: {
    acceptedLabel: string
    dataAttr: string
    size?: 'small' | 'medium'
    type?: 'primary' | 'secondary' | 'tertiary'
    fullWidth?: boolean
    className?: string
}): JSX.Element {
    const { dataProcessingAccepted, dataProcessingApprovalDisabledReason } = useValues(aiConsentLogic)
    const { push } = useActions(router)
    const [consentRequested, setConsentRequested] = useState(false)
    const goToCreate = (): void => push(urls.replayVisionNewScanner())

    // A member cannot allow anything, so don't label the CTA as if they can. Clicking still opens
    // the popover, where their actual next step is to ask an admin.
    const canApproveConsent = !dataProcessingApprovalDisabledReason
    const label = dataProcessingAccepted
        ? acceptedLabel
        : canApproveConsent
          ? 'Allow AI analysis and create scanner'
          : 'Ask an admin to enable AI analysis'

    const button = (
        <LemonButton
            type={type}
            size={size}
            fullWidth={fullWidth}
            center={fullWidth}
            className={className}
            icon={dataProcessingAccepted || canApproveConsent ? <IconPlus /> : undefined}
            disabledReason={getReplayVisionEditDisabledReason()}
            data-attr={dataAttr}
            onClick={() => (dataProcessingAccepted ? goToCreate() : setConsentRequested(true))}
        >
            {label}
        </LemonButton>
    )

    if (dataProcessingAccepted) {
        return button
    }

    return (
        <AIConsentPopoverWrapper
            placement="bottom-end"
            showArrow
            ignoreDismissal
            hideTrainingDisclaimer
            pendingRedirectUrl={urls.replayVisionNewScanner()}
            hidden={!consentRequested}
            onApprove={() => {
                setConsentRequested(false)
                goToCreate()
            }}
            onDismiss={() => setConsentRequested(false)}
        >
            {button}
        </AIConsentPopoverWrapper>
    )
}
