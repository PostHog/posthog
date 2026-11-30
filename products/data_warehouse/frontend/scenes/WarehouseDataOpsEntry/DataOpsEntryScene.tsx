import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { SceneExport } from 'scenes/sceneTypes'

import { ProductKey } from '~/queries/schema/schema-general'

import { DataWarehouseScene } from '../DataOpsScene/DataWarehouseScene'
import { dataWarehouseSceneLogic } from '../DataOpsScene/dataWarehouseSceneLogic'
import { dataOpsRedirectTarget, shouldRedirectDataOps } from './dataOpsRedirect'

export const scene: SceneExport = {
    component: DataOpsEntryScene,
    logic: dataWarehouseSceneLogic,
    productKey: ProductKey.DATA_WAREHOUSE,
}

/** Data ops is not a page for a Trino organization once the console is on: its tabs live in Queries, Storage and Settings. Both signals are feature flags, so there is no loading state to flash through. */
export function DataOpsEntryScene(): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    const { dataOpsVariant } = useValues(dataWarehouseSceneLogic)
    const redirect = shouldRedirectDataOps(!!featureFlags[FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE], dataOpsVariant)

    useEffect(() => {
        if (redirect) {
            router.actions.replace(dataOpsRedirectTarget(router.values.searchParams))
        }
    }, [redirect])

    return redirect ? null : <DataWarehouseScene />
}
