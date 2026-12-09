import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonModal } from '@posthog/lemon-ui'

import { tagsLogic } from './tagsLogic'

export function UnverifyTagModal(): JSX.Element | null {
    const { tagToUnverify, mutationLoading, mutationError } = useValues(tagsLogic)
    const { closeModals, confirmUnverify } = useActions(tagsLogic)
    if (!tagToUnverify) {
        return null
    }

    return (
        <LemonModal
            title={`Unverify tag "${tagToUnverify.name}"?`}
            isOpen
            className="ph-no-capture"
            onClose={closeModals}
            closable={!mutationLoading}
            footer={
                <>
                    <LemonButton
                        type="secondary"
                        onClick={closeModals}
                        disabledReason={mutationLoading ? 'Wait for the change to finish.' : undefined}
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton type="primary" loading={mutationLoading} onClick={confirmUnverify}>
                        Unverify tag
                    </LemonButton>
                </>
            }
        >
            <p>PostHog can remove this tag when its last assignment is removed.</p>
            {mutationError && <LemonBanner type="error">{mutationError}</LemonBanner>}
        </LemonModal>
    )
}
