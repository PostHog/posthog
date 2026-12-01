import type { FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { getSourceDisplayStatus } from 'scenes/data-pipelines/utils/nonHogFunctionTemplatesLogic'

import type { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

export function isSourceConnectable(
    source: Pick<SourceConfigResponseApi, 'featureFlag' | 'unreleasedSource'>,
    featureFlags: FeatureFlagsSet
): boolean {
    // A flag that the source declares but that is absent from `featureFlags` reads as off, because
    // featureFlagLogic only exposes truthy flags outside cloud. Without this, a flag-gated source
    // falls back to `unreleasedSource` and shows as connectable to users outside the rollout.
    const featureFlagValue: boolean | undefined = source.featureFlag
        ? !!featureFlags[source.featureFlag as FeatureFlagKey]
        : undefined
    return getSourceDisplayStatus(!!source.unreleasedSource, featureFlagValue).status !== 'coming_soon'
}
