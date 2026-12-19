import { fireEvent, render, screen } from '@testing-library/react'

import { setupChartTests } from '@posthog/quill-charts/testing'

import type { DataFrame } from '../../../../query/queryTypes'
import { WorldMapViz } from './WorldMapViz'

const country = (code: string, value: number): DataFrame => ({
    name: 'Pageview',
    labels: { breakdown: '$geoip_country_code', breakdown_value: code },
    fields: [{ name: 'value', type: 'number', values: [value] }],
})

describe('WorldMapViz', () => {
    setupChartTests()

    it('runs the click action for a country chosen from the keyboard', () => {
        const onItemClick = jest.fn()
        render(
            <WorldMapViz frames={[country('US', 4210), country('GB', 1630)]} options={{}} onItemClick={onItemClick} />
        )

        fireEvent.click(screen.getByText('United Kingdom: 1,630'))

        expect(onItemClick).toHaveBeenCalledWith({
            label: 'GB',
            value: 1630,
            labels: { breakdown: '$geoip_country_code', breakdown_value: 'GB' },
        })
    })
})
