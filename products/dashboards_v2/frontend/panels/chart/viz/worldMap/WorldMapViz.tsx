import { useMemo } from 'react'

import { type ChoroplethDatum, ChoroplethMap, type ChoroplethMapConfig } from '@posthog/quill-charts'

import { COUNTRY_CODE_TO_LONG_NAME } from 'lib/utils/country'

import type { ChartClick } from '../../chartClick'
import { countryValuesFromFrames } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

type CountryLabels = Record<string, string> | undefined

function formatValue(value: number): string {
    return value.toLocaleString(undefined, { maximumFractionDigits: 2 })
}

const CONFIG: ChoroplethMapConfig = { valueFormatter: formatValue }

function countryClick(id: string, value: number, labels: CountryLabels): ChartClick {
    return { label: id, value, ...(labels ? { labels } : {}) }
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
        <div className="relative flex min-h-0 w-full flex-1 flex-col ph-replay-block">
            <ChoroplethMap<CountryLabels>
                geography="countries"
                data={data}
                config={CONFIG}
                dataAttr="dashboard-v2-world-map"
                onAreaClick={
                    onItemClick &&
                    (({ id, value, meta }) => {
                        if (value !== null) {
                            onItemClick(countryClick(id, value, meta))
                        }
                    })
                }
            />
            {/* The map is a canvas, so keyboard users reach its countries through these buttons. Each shows only while focused.
                `ph-no-capture` keeps the query values they hold out of autocapture, as `ph-replay-block` keeps the map out of replay. */}
            {onItemClick && data.length > 0 && (
                <ul aria-label="Countries" className="absolute bottom-2 left-2 m-0 list-none p-0 ph-no-capture">
                    {data.map(({ id, value, meta }) => (
                        <li key={id}>
                            <button
                                type="button"
                                className="sr-only rounded border border-primary bg-surface-primary text-xs focus-visible:not-sr-only focus-visible:px-2 focus-visible:py-1"
                                data-attr="dashboard-v2-world-map-country"
                                onClick={() => onItemClick(countryClick(id, value, meta))}
                            >
                                {`${COUNTRY_CODE_TO_LONG_NAME[id] ?? id}: ${formatValue(value)}`}
                            </button>
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}
