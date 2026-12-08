import { useMemo } from 'react'

import { type ChoroplethDatum, ChoroplethMap, type ChoroplethMapConfig } from '@posthog/quill-charts'

import { countryValuesFromFrames } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

type CountryLabels = Record<string, string> | undefined

const CONFIG: ChoroplethMapConfig = {
    valueFormatter: (value) => value.toLocaleString(undefined, { maximumFractionDigits: 2 }),
}

export function WorldMapViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const data = useMemo<ChoroplethDatum<CountryLabels>[]>(
        () =>
            Array.from(countryValuesFromFrames(frames), ([id, country]) => ({
                id,
                value: country.value,
                meta: country.labels,
            })),
        [frames]
    )
    return (
        <ChoroplethMap<CountryLabels>
            geography="countries"
            data={data}
            config={CONFIG}
            dataAttr="dashboard-v2-world-map"
            onAreaClick={
                onItemClick &&
                (({ id, value, meta }) => {
                    if (value !== null) {
                        onItemClick({ label: id, value, ...(meta ? { labels: meta } : {}) })
                    }
                })
            }
        />
    )
}
