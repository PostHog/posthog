import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useState } from 'react'

import { IconSparkles } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { projectLogic } from 'scenes/projectLogic'
import { userLogic } from 'scenes/userLogic'

import {
    WIZARD_SPEND_AUDIT_URL_PARAM,
    type WizardSpendAuditLogicProps,
    wizardSpendAuditEnabled,
    wizardSpendAuditLogic,
} from 'products/wizard/frontend/views/spend-audit/wizardSpendAuditLogic'
import { WizardSpendAuditModal } from 'products/wizard/frontend/views/spend-audit/WizardSpendAuditModal'

// Mounting the audit logic starts the user's Wizard run sync, so it mounts on the first click or on
// a GitHub return, not with the page.
function OptimizeSpendModal({
    openRequests,
    ...props
}: WizardSpendAuditLogicProps & { openRequests: number }): JSX.Element {
    const { openModal } = useActions(wizardSpendAuditLogic(props))

    useEffect(() => {
        if (openRequests > 0) {
            openModal('billing_button')
        }
    }, [openRequests]) // oxlint-disable-line react-hooks/exhaustive-deps

    return <WizardSpendAuditModal {...props} />
}

export function OptimizeSpendCta(): JSX.Element | null {
    const { currentProjectId } = useValues(projectLogic)
    const { user } = useValues(userLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { preflight } = useValues(preflightLogic)
    const [openRequests, setOpenRequests] = useState(0)
    // Read once: the logic strips the parameter as soon as it mounts, and the modal has to stay
    // mounted through the setup that follows.
    const [returningFromGitHub] = useState(() => !!router.values.searchParams[WIZARD_SPEND_AUDIT_URL_PARAM])

    if (!currentProjectId || !user || !wizardSpendAuditEnabled(featureFlags, preflight)) {
        return null
    }

    return (
        <>
            <div
                className="flex flex-wrap items-center justify-between gap-4 rounded-lg border bg-surface-primary p-4"
                data-attr="billing-optimize-spend"
            >
                <div className="min-w-0 flex-1">
                    <h3 className="mb-1">Find savings in your setup</h3>
                    <p className="mb-0 text-secondary">
                        The setup agent audits how your code sends data to PostHog, opens a pull request with the code
                        changes that lower your bill, and writes a notebook with the settings to change.
                    </p>
                </div>
                <LemonButton
                    type="primary"
                    icon={<IconSparkles />}
                    onClick={() => setOpenRequests((count) => count + 1)}
                    data-attr="billing-optimize-spend-button"
                >
                    Optimize my spend
                </LemonButton>
            </div>
            {(openRequests > 0 || returningFromGitHub) && (
                <OptimizeSpendModal projectId={String(currentProjectId)} userId={user.id} openRequests={openRequests} />
            )}
        </>
    )
}
