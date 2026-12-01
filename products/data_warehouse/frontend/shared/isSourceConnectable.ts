import type { FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { getSourceDisplayStatus } from 'scenes/data-pipelines/utils/nonHogFunctionTemplatesLogic'

import type { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

/**
 * Whether this user can connect the source now. A source that is not connectable shows as
 * "Coming soon" in the catalog, and every other way into its connection form must refuse it too:
 * a link that names the source reaches the form without passing the catalog.
 */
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
