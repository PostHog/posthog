import { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { isFileSystemImportShown } from 'lib/utils/fileSystemImportFlags'

import { groupProducts, productsItemName } from '~/layout/panel-layout/navbar/tabs/productsCatalog'
import { getDefaultTreeProducts, iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'

import type { SceneHeaderCrumbMenuGroup } from './SceneHeaderCrumbMenu'

/** The sidebar's products, under the same category headings the sidebar uses, for the product crumb to switch between. */
export function sceneProductGroups(
    featureFlags: FeatureFlagsSet,
    isOrganizationAdmin: boolean
): SceneHeaderCrumbMenuGroup[] {
    const seen = new Set<string>()
    const products = getDefaultTreeProducts().filter((item) => {
        if (!item.href || seen.has(item.href) || !isFileSystemImportShown(item, featureFlags, isOrganizationAdmin)) {
            return false
        }
        seen.add(item.href)
        return true
    })
    return groupProducts(products, '').map((group) => ({
        label: group.label,
        items: group.items.map((item) => ({
            key: item.href!,
            name: productsItemName(item),
            path: item.href!,
            icon: item.iconType ? iconForType(item.iconType) : undefined,
        })),
    }))
}
