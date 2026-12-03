import { useActions, useValues } from 'kea'

import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { FeatureFlagLogicProps } from 'scenes/feature-flags/featureFlagLogic'

import { featureFlagReplicationLogic } from './featureFlagReplicationLogic'
import { ReplicationPreviewSummary } from './ReplicationPreviewSummary'

export function FeatureFlagTakeOverModal({ id }: FeatureFlagLogicProps): JSX.Element | null {
    const logic = featureFlagReplicationLogic({ id })
    const { pendingTakeOver, pendingTakeOverLoading, availableTargets } = useValues(logic)
    const { saveTargets, cancelTakeOver } = useActions(logic)

    if (!pendingTakeOver) {
        return null
    }

    const projectName = (projectId: number): string =>
        availableTargets.find((target) => target.id === projectId)?.name ?? `Project ${projectId}`

    return (
        <LemonModal
            isOpen
            onClose={cancelTakeOver}
            title="Take over existing flags?"
            description="These projects already have a flag with this key. It becomes a replica of this flag."
            width={720}
            footer={
                <>
                    <LemonButton type="secondary" onClick={cancelTakeOver}>
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        loading={pendingTakeOverLoading}
                        disabledReason={
                            pendingTakeOver.previews.some((preview) => preview.blockers.length > 0)
                                ? "A flag in one of these projects can't become a replica"
                                : undefined
                        }
                        onClick={() => saveTargets(pendingTakeOver.projectIds, true)}
                        data-attr="feature-flag-replication-take-over-confirm"
                    >
                        Take over and replicate
                    </LemonButton>
                </>
            }
        >
            <div className="flex flex-col gap-4">
                {pendingTakeOver.previews.map((preview) => {
                    return (
                        <div key={preview.project_id} className="flex flex-col gap-2">
                            <h4 className="mb-0">{projectName(preview.project_id)}</h4>
                            <ReplicationPreviewSummary preview={preview} />
                        </div>
                    )
                })}
            </div>
        </LemonModal>
    )
}
