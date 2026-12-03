import { useValues } from 'kea'

import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { HoglakeCredentials } from '../DataOpsScene/tabs/HoglakeCredentials'
import { MyHoglakeCredentials } from '../DataOpsScene/tabs/MyHoglakeCredentials'
import { WarehouseConsoleGate } from '../WarehouseConsole/WarehouseConsoleGate'
import { warehouseConsoleLogic } from '../WarehouseConsole/warehouseConsoleLogic'
import { WarehouseConsoleState } from '../WarehouseConsole/WarehouseConsoleState'
import { WarehouseLoginsSection } from './WarehouseLoginsSection'

export const scene: SceneExport = {
    component: WarehouseAccessScene,
    productKey: ProductKey.DATA_WAREHOUSE,
}

function WarehouseAccessContent(): JSX.Element {
    const { consoleState, warehouseStatus } = useValues(warehouseConsoleLogic)

    if (consoleState !== 'ready') {
        return <WarehouseConsoleState page="access" />
    }
    return (
        <>
            <WarehouseLoginsSection />
            {/* Hoglake credentials reach only a hoglake catalog: a DuckLake one has nothing behind them. */}
            {warehouseStatus?.trino?.hoglake && (
                <>
                    <MyHoglakeCredentials />
                    <HoglakeCredentials />
                </>
            )}
        </>
    )
}

export function WarehouseAccessScene(): JSX.Element {
    return (
        <WarehouseConsoleGate>
            <SceneContent>
                <SceneTitleSection
                    name={sceneConfigurations[Scene.WarehouseAccess].name}
                    description={sceneConfigurations[Scene.WarehouseAccess].description}
                    resourceType={{ type: 'data_warehouse' }}
                />
                <div data-quill className="@container/warehouse-access flex flex-col gap-4">
                    <WarehouseAccessContent />
                </div>
            </SceneContent>
        </WarehouseConsoleGate>
    )
}
