import './WorldMapViz.css'

import { memo, useMemo, useRef, useState } from 'react'

import { TooltipSurface, useResolvedChartTheme } from '@posthog/quill-charts'

import { COUNTRY_CODE_TO_LONG_NAME, countryCodeToFlag } from 'lib/utils/country'

import { type CountryValue, countryValuesFromFrames } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'
import { WORLD_PATHS } from './worldPaths'

// The faintest accent share a country with a value gets, so a small value still stands apart from no data.
const SHARE_FLOOR = 20
const TOOLTIP_OFFSET_PX = 12
const CODES = Object.keys(WORLD_PATHS)

type Hover = { code: string; x: number; y: number; flip: boolean }

function codeAt(target: EventTarget): string | null {
    return target instanceof Element ? target.getAttribute('data-code') : null
}

// Kept apart from the tooltip, so a pointer move redraws the tooltip and not every country.
const Countries = memo(function Countries({
    countries,
    accent,
}: {
    countries: Map<string, CountryValue>
    accent: string
}): JSX.Element {
    const max = Math.max(0, ...Array.from(countries.values(), (country) => country.value))
    return (
        <>
            {CODES.map((code) => {
                const value = countries.get(code)?.value ?? 0
                const share = max > 0 && value > 0 ? SHARE_FLOOR + ((100 - SHARE_FLOOR) * value) / max : null
                return (
                    <path
                        key={code}
                        d={WORLD_PATHS[code]}
                        data-code={code}
                        className={
                            share === null
                                ? 'WorldMapViz__country'
                                : 'WorldMapViz__country WorldMapViz__country--valued'
                        }
                        // oxlint-disable-next-line react/forbid-dom-props
                        style={
                            share === null
                                ? undefined
                                : { fill: `color-mix(in oklab, ${accent} ${share.toFixed(1)}%, var(--border))` }
                        }
                    />
                )
            })}
        </>
    )
})

export function WorldMapViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const countries = useMemo(() => countryValuesFromFrames(frames), [frames])
    const accent = useResolvedChartTheme().colors[0]
    const containerRef = useRef<HTMLDivElement>(null)
    const [hover, setHover] = useState<Hover | null>(null)

    const onPointerMove = (event: React.PointerEvent<SVGSVGElement>): void => {
        const code = codeAt(event.target)
        const rect = containerRef.current?.getBoundingClientRect()
        if (!code || !rect || !countries.has(code)) {
            setHover(null)
            return
        }
        const x = event.clientX - rect.left
        setHover({ code, x, y: event.clientY - rect.top, flip: x > rect.width / 2 })
    }

    const onClick = (event: React.MouseEvent<SVGSVGElement>): void => {
        const code = codeAt(event.target)
        const country = code ? countries.get(code) : undefined
        if (onItemClick && code && country) {
            onItemClick({ label: code, value: country.value, ...(country.labels ? { labels: country.labels } : {}) })
        }
    }

    const hovered = hover ? countries.get(hover.code) : undefined
    return (
        <div className="WorldMapViz" ref={containerRef}>
            <svg
                className={onItemClick ? 'WorldMapViz__map WorldMapViz__map--clickable' : 'WorldMapViz__map'}
                viewBox="0 0 2754 1200"
                role="img"
                aria-label="World map"
                data-attr="dashboard-v2-world-map"
                onPointerMove={onPointerMove}
                onPointerLeave={() => setHover(null)}
                onClick={onClick}
            >
                <Countries countries={countries} accent={accent} />
            </svg>
            {hover && hovered && (
                <div
                    className="WorldMapViz__tooltip"
                    // oxlint-disable-next-line react/forbid-dom-props
                    style={{
                        top: hover.y + TOOLTIP_OFFSET_PX,
                        left: hover.flip ? hover.x - TOOLTIP_OFFSET_PX : hover.x + TOOLTIP_OFFSET_PX,
                        transform: hover.flip ? 'translateX(-100%)' : undefined,
                    }}
                >
                    <TooltipSurface data-attr="dashboard-v2-world-map-tooltip">
                        <div className="WorldMapViz__tooltipRow">
                            <span aria-hidden="true">{countryCodeToFlag(hover.code)}</span>
                            <span className="WorldMapViz__tooltipName">
                                {COUNTRY_CODE_TO_LONG_NAME[hover.code] ?? hover.code}
                            </span>
                            <span className="WorldMapViz__tooltipValue">
                                {hovered.value.toLocaleString(undefined, { maximumFractionDigits: 2 })}
                            </span>
                        </div>
                    </TooltipSurface>
                </div>
            )}
        </div>
    )
}
