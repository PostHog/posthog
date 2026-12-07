import { Meta, StoryObj } from '@storybook/react'

import { playHoverAtFraction, Stage, useReactiveTheme } from '../../story-helpers'
import { ChoroplethMap } from './ChoroplethMap'
import type { ChoroplethDatum } from './types'

const PAGEVIEWS_BY_COUNTRY: ChoroplethDatum[] = [
    { id: 'US', value: 48210 },
    { id: 'GB', value: 12904 },
    { id: 'DE', value: 9870 },
    { id: 'IN', value: 8433 },
    { id: 'FR', value: 6120 },
    { id: 'CA', value: 5402 },
    { id: 'BR', value: 4310 },
    { id: 'NL', value: 3980 },
    { id: 'AU', value: 3511 },
    { id: 'ES', value: 2207 },
    { id: 'JP', value: 1960 },
    { id: 'PL', value: 1422 },
    { id: 'SG', value: 1310 },
    { id: 'SE', value: 1104 },
    { id: 'MX', value: 980 },
    { id: 'HK', value: 655 },
    { id: 'ZA', value: 512 },
    { id: 'NG', value: 301 },
    { id: 'AR', value: 288 },
    { id: 'MT', value: 120 },
    { id: 'KE', value: 96 },
]

const SIGNUPS_BY_REGION: ChoroplethDatum[] = [
    { id: 'US-CA', value: 1840 },
    { id: 'US-NY', value: 1322 },
    { id: 'US-TX', value: 904 },
    { id: 'US-WA', value: 760 },
    { id: 'US-MA', value: 512 },
    { id: 'US-IL', value: 433 },
    { id: 'US-FL', value: 398 },
    { id: 'US-CO', value: 287 },
    { id: 'GB-LND', value: 1104 },
    { id: 'DE-BE', value: 640 },
    { id: 'DE-BY', value: 402 },
    { id: 'FR-75', value: 388 },
    { id: 'NL-NH', value: 344 },
    { id: 'IN-KA', value: 512 },
    { id: 'AU-NSW', value: 230 },
    { id: 'BR-SP', value: 301 },
    { id: 'CA-ON', value: 466 },
]

const meta: Meta<typeof ChoroplethMap> = {
    title: 'Charts/ChoroplethMap',
    component: ChoroplethMap,
    tags: ['autodocs'],
}
export default meta

type Story = StoryObj<typeof ChoroplethMap>

export const Countries: Story = {
    render: function Render() {
        const theme = useReactiveTheme()
        return (
            <Stage width={800} height={420}>
                <ChoroplethMap geography="countries" data={PAGEVIEWS_BY_COUNTRY} theme={theme} />
            </Stage>
        )
    },
}

export const HoveredCountry: Story = {
    render: function Render() {
        const theme = useReactiveTheme()
        return (
            <Stage width={800} height={420}>
                <ChoroplethMap geography="countries" data={PAGEVIEWS_BY_COUNTRY} theme={theme} />
            </Stage>
        )
    },
    play: async ({ canvasElement }) => {
        await playHoverAtFraction(canvasElement, 0.2, 0.3)
    },
}

export const Regions: Story = {
    render: function Render() {
        const theme = useReactiveTheme()
        return (
            <Stage width={800} height={420}>
                <ChoroplethMap
                    geography="regions"
                    data={SIGNUPS_BY_REGION}
                    theme={theme}
                    config={{ colorScale: 'linear' }}
                />
            </Stage>
        )
    },
}
