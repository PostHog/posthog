import { useValues } from 'kea'

import { flagSelectorLogic } from 'lib/components/flagSelectorLogic'
import { PropertyFilterButton } from 'lib/components/PropertyFilters/components/PropertyFilterButton'

import { FlagPropertyFilter } from '~/types'

/** A flag dependency condition, labeled with the depended-on flag's key when the viewer may read that flag. */
export function FlagDependencyFilterButton({ property }: { property: FlagPropertyFilter }): JSX.Element {
    const { flagKey } = useValues(flagSelectorLogic({ id: Number(property.key) || undefined }))
    return <PropertyFilterButton item={flagKey ? { ...property, label: flagKey } : property} />
}
