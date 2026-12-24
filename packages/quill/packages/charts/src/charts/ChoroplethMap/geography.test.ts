import { geoArea } from 'd3-geo'

import { loadGeography } from './geography'

describe('geography', () => {
    it.each(['countries', 'regions'] as const)(
        'gives each %s code one area, none covering more than a hemisphere',
        async (kind) => {
            const { areas } = await loadGeography(kind)
            const ids = areas.flatMap((area) => (area.id ? [area.id] : []))

            expect(new Set(ids).size).toBe(ids.length)
            expect(areas.filter((area) => geoArea(area.feature) > 2 * Math.PI).map((area) => area.id)).toEqual([])
        }
    )
})
