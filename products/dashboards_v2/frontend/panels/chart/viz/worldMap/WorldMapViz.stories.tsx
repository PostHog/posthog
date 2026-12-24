import type { Meta, StoryObj } from '@storybook/react'

import type { DataFrame, RunQuery } from '../../../../query/queryTypes'
import { ContentTile } from '../../../../tiles/core/ContentTile'
import type { SavedPanel } from '../../../core/panelSchema'
import { createChartPanel } from '../../createChartPanel'

const VISITORS: Record<string, number> = { US: 4210, GB: 1630, DE: 1180, IN: 960, BR: 720, FR: 540, JP: 410, AU: 260 }

// The shape the query batch runner gives a trends query with a world map display: one number per breakdown value.
const country = (code: string, value: number): DataFrame => ({
    name: 'Pageview',
    labels: { series_index: '0', breakdown: '$geoip_country_code', breakdown_value: code },
    fields: [{ name: 'value', type: 'number', values: [value] }],
})

const runQuery: RunQuery = async () => ({
    frames: Object.entries(VISITORS).map(([code, value]) => country(code, value)),
})

const PANELS = [createChartPanel({ runQuery })]

const visitors: SavedPanel = {
    type: 'chart',
    title: 'Active users by country',
    config: {
        query: { language: 'hogql', query: 'select 1' },
        viz: { type: 'world-map' },
        click: 'menu',
        clickProperty: '$geoip_country_code',
    },
}

const meta: Meta<typeof ContentTile> = {
    title: 'Products/Dashboards v2/World map',
    component: ContentTile,
    parameters: { testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="dashboard-v2-world-map"]' } },
}
export default meta

export const ByCountry: StoryObj<typeof ContentTile> = {
    render: () => (
        <div className="flex h-96 w-[40rem] flex-col">
            <ContentTile panel={visitors} panels={PANELS} />
        </div>
    ),
}
