import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { initKeaTests } from '~/test/init'

import { DATA_PANE } from './todayData'
import { isPaneProductShown, paneConfigProductForPath, paneProducts } from './todayPaneProducts'

const CONSOLE_ROWS = [
    ['warehouse-overview', 'Overview', '/warehouse/overview'],
    ['warehouse-posthog-data', 'PostHog data', '/warehouse/posthog-data'],
    ['warehouse-source-data', 'Source data', '/warehouse/source-data'],
    ['warehouse-usage', 'Usage', '/warehouse/usage'],
    ['warehouse-queries', 'Queries', '/warehouse/queries'],
    ['warehouse-storage', 'Storage', '/warehouse/storage'],
    ['warehouse-access', 'Access', '/warehouse/access'],
    ['warehouse-connect', 'Connect', '/warehouse/connect'],
    ['warehouse-settings', 'Settings', '/warehouse/settings'],
] as const

function shownKeys(sectionId: string, flags: Record<string, boolean>): string[] {
    const found = paneProducts(DATA_PANE).sections.find(({ section }) => section.id === sectionId)
    return (found?.products ?? []).filter((product) => isPaneProductShown(product, flags)).map(({ key }) => key)
}

function shownWarehouseKeys(flags: Record<string, boolean>): string[] {
    return shownKeys('warehouse', flags)
}

describe('the warehouse section of the Data pane', () => {
    it('lists the console pages after the existing rows, and only with the console flag on', () => {
        const flags = { [FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE]: true }
        const consoleKeys = CONSOLE_ROWS.map(([key]) => key)

        expect(shownWarehouseKeys(flags).slice(-consoleKeys.length)).toEqual(consoleKeys)
        expect(shownWarehouseKeys({}).filter((key) => consoleKeys.includes(key as never))).toEqual([])
    })

    it.each([
        [false, true, true],
        [true, true, false],
        [true, false, true],
    ])('with the console flag %s and data-area %s, Data ops shows: %s', (consoleOn, dataArea, dataOpsShown) => {
        const flags = {
            [FEATURE_FLAGS.DATA_WAREHOUSE_SCENE]: true,
            [FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE]: consoleOn,
            [FEATURE_FLAGS.DATA_AREA]: dataArea,
        }
        expect(shownWarehouseKeys(flags).includes('data_warehouse')).toBe(dataOpsShown)
    })

    it.each([
        [false, 'warehouse', 'definitions'],
        [true, 'definitions', 'warehouse'],
    ])('with the console flag %s, Models shows in %s and not in %s', (consoleOn, shownIn, hiddenIn) => {
        initKeaTests()
        featureFlagLogic.mount()
        const flags = { [FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE]: consoleOn }
        featureFlagLogic.actions.setFeatureFlags(consoleOn ? [FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE] : [], flags)

        expect(shownKeys(shownIn, flags)).toContain('data_modeling')
        expect(shownKeys(hiddenIn, flags)).not.toContain('data_modeling')
    })

    const pathRows: [string, string, string][] = [
        ...CONSOLE_ROWS.map(([key, label, path]): [string, string, string] => [path, key, label]),
        ['/warehouse', 'warehouse-settings', 'Settings'],
    ]

    it.each(pathRows)('opens %s on the %s row, labeled %s', (path, key, label) => {
        const product = paneConfigProductForPath(DATA_PANE, path)

        expect(product?.key).toBe(key)
        expect(product?.label).toBe(label)
    })

    it('keeps the Data ops path on the Data ops row', () => {
        expect(paneConfigProductForPath(DATA_PANE, '/data-ops')?.key).toBe('data_warehouse')
    })
})
