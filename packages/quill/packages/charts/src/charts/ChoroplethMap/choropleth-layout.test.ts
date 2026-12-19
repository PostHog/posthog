import type { Feature } from 'geojson'

import { areaAt, computeMapLayout } from './choropleth-layout'
import type { MapGeography } from './geography'

function square(lon: number, lat: number, size: number): Feature {
    return {
        type: 'Feature',
        properties: {},
        geometry: {
            type: 'Polygon',
            coordinates: [
                [
                    [lon, lat],
                    [lon, lat + size],
                    [lon + size, lat + size],
                    [lon + size, lat],
                    [lon, lat],
                ],
            ],
        },
    }
}

const BIG = square(-60, -20, 40)
const TINY = square(10, 0, 0.01)
const TINY_NEIGHBOR = square(10.02, 0, 0.01)
const GEOGRAPHY: MapGeography = {
    areas: [
        { id: 'AA', name: 'Big', feature: BIG, center: undefined },
        { id: 'BB', name: 'Tiny', feature: TINY, center: undefined },
        { id: 'CC', name: 'Tiny neighbor', feature: TINY_NEIGHBOR, center: undefined },
    ],
    outline: { type: 'FeatureCollection', features: [BIG, TINY, TINY_NEIGHBOR] },
    countryBorders: null,
}
const PLOT = { left: 0, top: 0, width: 800, height: 400 }

describe('choropleth-layout', () => {
    it('finds the area under the cursor and nothing outside it', () => {
        const layout = computeMapLayout(GEOGRAPHY, PLOT)
        const [x0, y0, x1, y1] = layout.areas[0].bounds

        expect(areaAt(layout, () => true, (x0 + x1) / 2, (y0 + y1) / 2)).toBe(0)
        expect(areaAt(layout, () => true, x0 - 5, (y0 + y1) / 2)).toBe(-1)
    })

    it('hits the topmost drawn dot where tiny areas overlap', () => {
        const layout = computeMapLayout(GEOGRAPHY, PLOT)
        const dot = layout.areas[1].dot!

        expect(areaAt(layout, () => true, dot.x + 3, dot.y)).toBe(2)
        expect(areaAt(layout, (index) => index === 1, dot.x + 3, dot.y)).toBe(1)
        expect(areaAt(layout, () => false, dot.x + 3, dot.y)).toBe(-1)
    })
})
