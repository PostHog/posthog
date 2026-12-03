import { useActions, useValues } from 'kea'

import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'
import { FeatureFlagLogicProps } from 'scenes/feature-flags/featureFlagLogic'

import type { FeatureFlagGroupType } from '~/types'

import { ConditionSetSummary } from '../ConditionSetSummary'
import { featureFlagReplicationLogic } from './featureFlagReplicationLogic'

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
                    const groups = (preview.replicated.filters.groups ?? []) as FeatureFlagGroupType[]
                    const currentCount = ((preview.existing_flag?.filters.groups ?? []) as FeatureFlagGroupType[])
                        .length
                    return (
                        <div key={preview.project_id} className="flex flex-col gap-2">
                            <h4 className="mb-0">{projectName(preview.project_id)}</h4>
                            {preview.blockers.length > 0 ? (
                                <p className="text-danger m-0">{preview.blockers.join(' ')}</p>
                            ) : (
                                <>
                                    <p className="text-secondary m-0">
                                        It stays {preview.existing_flag?.active ? 'on' : 'off'}. Its{' '}
                                        {pluralize(currentCount, 'release condition')} become these{' '}
                                        {pluralize(groups.length, 'condition', 'conditions', false)}:
                                    </p>
                                    <ul className="flex flex-col gap-2 m-0 pl-4">
                                        {groups.map((group, index) => (
                                            <li key={index} className="flex flex-col gap-1">
                                                <ConditionSetSummary group={group} aggregationTargetName="users" />
                                                <span className="text-sm text-secondary">
                                                    {group.rollout_percentage === 0
                                                        ? 'Starts at 0%'
                                                        : `Keeps its rollout of ${group.rollout_percentage ?? 100}%`}
                                                </span>
                                            </li>
                                        ))}
                                    </ul>
                                </>
                            )}
                        </div>
                    )
                })}
            </div>
        </LemonModal>
    )
}
