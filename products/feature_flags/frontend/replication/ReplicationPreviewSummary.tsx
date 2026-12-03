import { pluralize } from 'lib/utils/strings'

import type { FeatureFlagGroupType } from '~/types'

import type { FeatureFlagReplicationPreviewApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { ConditionSetSummary } from '../ConditionSetSummary'

/** What replicating a flag writes over the flag with the same key in one project. */
export function ReplicationPreviewSummary({ preview }: { preview: FeatureFlagReplicationPreviewApi }): JSX.Element {
    if (preview.blockers.length > 0) {
        return <p className="text-danger m-0">{preview.blockers.join(' ')}</p>
    }
    const groups = (preview.replicated.filters.groups ?? []) as FeatureFlagGroupType[]
    const currentCount = ((preview.existing_flag?.filters.groups ?? []) as FeatureFlagGroupType[]).length
    return (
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
    )
}
