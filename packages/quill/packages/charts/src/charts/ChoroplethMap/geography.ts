import type { Feature, FeatureCollection, MultiLineString } from 'geojson'
import { feature, mesh } from 'topojson-client'
import type { GeometryCollection, Topology } from 'topojson-specification'

import type { ChoroplethGeography } from './types'

interface AreaProperties {
    name?: string
    country?: string
    /** True center, [lon, lat], kept for an area too small to draw as a shape. */
    c?: [number, number]
}

export interface MapArea {
    /** ISO code, or undefined for land that no code covers, such as a disputed area. */
    id: string | undefined
    name: string
    feature: Feature
    center: [number, number] | undefined
}

export interface MapGeography {
    areas: MapArea[]
    outline: FeatureCollection
    countryBorders: MultiLineString | null
}

let countryNames: Intl.DisplayNames | null | undefined

function countryName(code: string): string {
    if (countryNames === undefined) {
        countryNames =
            typeof Intl.DisplayNames === 'function' ? new Intl.DisplayNames(['en'], { type: 'region' }) : null
    }
    try {
        return countryNames?.of(code) ?? code
    } catch {
        return code
    }
}

function countryOf(geometry: { properties?: unknown }): string | undefined {
    return (geometry.properties as AreaProperties | undefined)?.country
}

export function parseGeography(topology: Topology, kind: ChoroplethGeography): MapGeography {
    const object = topology.objects.areas as GeometryCollection<AreaProperties>
    const outline = feature(topology, object)
    const areas = outline.features.map((f): MapArea => {
        const id = typeof f.id === 'string' ? f.id : undefined
        const properties: AreaProperties = f.properties ?? {}
        return {
            id,
            name: kind === 'countries' && id ? countryName(id) : (properties.name ?? id ?? ''),
            feature: f,
            center: properties.c,
        }
    })
    const countryBorders =
        kind === 'regions' ? mesh(topology, object, (a, b) => a !== b && countryOf(a) !== countryOf(b)) : null
    return { areas, outline, countryBorders }
}

const LOADERS: Record<ChoroplethGeography, () => Promise<unknown>> = {
    countries: () => import('./geo/world-countries').then((m) => m.default),
    regions: () => import('./geo/world-regions').then((m) => m.default),
}

// One entry per geography, so the cache is bounded; a failed load is dropped so a remount retries.
const loaded = new Map<ChoroplethGeography, Promise<MapGeography>>()

export function loadGeography(kind: ChoroplethGeography): Promise<MapGeography> {
    let pending = loaded.get(kind)
    if (!pending) {
        pending = LOADERS[kind]().then((topology) => parseGeography(topology as Topology, kind))
        loaded.set(kind, pending)
        pending.catch(() => loaded.delete(kind))
    }
    return pending
}
