import { useActions, useValues } from 'kea'

import { LemonCheckbox } from '@posthog/lemon-ui'

import { FeatureFlagLogicProps } from 'scenes/feature-flags/featureFlagLogic'

import { FeatureFlagReplicatedPartEnumApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { featureFlagReplicationLogic } from './featureFlagReplicationLogic'

const PART_LABELS: Record<FeatureFlagReplicatedPartEnumApi, string> = {
    conditions: 'Release conditions',
    payloads: 'Payloads',
}

export function FeatureFlagReplicatedParts({ id }: FeatureFlagLogicProps): JSX.Element {
    const logic = featureFlagReplicationLogic({ id })
    const { featureFlag, replicatedParts, savedReplicatedPartsLoading } = useValues(logic)
    const { saveReplicatedParts } = useActions(logic)

    const disabledReason = !featureFlag.can_edit
        ? "You don't have edit access to this flag"
        : savedReplicatedPartsLoading
          ? 'Saving…'
          : undefined

    return (
        <div className="flex flex-col gap-1">
            <h4 className="mb-0">Keep in sync</h4>
            <p className="text-secondary text-sm m-0">
                A part that isn't kept in sync arrives when the replica is created. After that, each project keeps its
                own.
            </p>
            <div className="flex flex-wrap gap-4">
                {Object.values(FeatureFlagReplicatedPartEnumApi).map((part) => (
                    <LemonCheckbox
                        key={part}
                        label={PART_LABELS[part]}
                        checked={replicatedParts.includes(part)}
                        onChange={(checked) =>
                            saveReplicatedParts(
                                checked
                                    ? [...replicatedParts, part]
                                    : replicatedParts.filter((replicatedPart) => replicatedPart !== part)
                            )
                        }
                        disabledReason={disabledReason}
                        data-attr={`feature-flag-replication-part-${part}`}
                    />
                ))}
            </div>
        </div>
    )
}
