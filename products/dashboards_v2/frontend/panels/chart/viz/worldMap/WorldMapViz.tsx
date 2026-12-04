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

function countryName(code: string): string {
    return COUNTRY_CODE_TO_LONG_NAME[code] ?? code
}

function formatValue(value: number): string {
    return value.toLocaleString(undefined, { maximumFractionDigits: 2 })
}

// Kept apart from the tooltip, so a pointer move redraws the tooltip and not every country.
const Countries = memo(function Countries({
    countries,
    accent,
    clickable,
}: {
    countries: Map<string, CountryValue>
    accent: string
    clickable: boolean
}): JSX.Element {
    const max = Math.max(0, ...Array.from(countries.values(), (country) => country.value))
    return (
        <>
            {CODES.map((code) => {
                const value = countries.get(code)?.value ?? 0
                const share = max > 0 && value > 0 ? SHARE_FLOOR + ((100 - SHARE_FLOOR) * value) / max : null
                const focusable = clickable && countries.has(code)
                return (
                    <path
                        key={code}
                        d={WORLD_PATHS[code]}
                        data-code={code}
                        {...(focusable
                            ? {
                                  tabIndex: 0,
                                  role: 'button',
                                  'aria-label': `${countryName(code)}: ${formatValue(value)}`,
                              }
                            : {})}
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

    const select = (target: EventTarget): boolean => {
        const code = codeAt(target)
        const country = code ? countries.get(code) : undefined
        if (!onItemClick || !code || !country) {
            return false
        }
        onItemClick({ label: code, value: country.value, ...(country.labels ? { labels: country.labels } : {}) })
        return true
    }

    const onKeyDown = (event: React.KeyboardEvent<SVGSVGElement>): void => {
        if ((event.key === 'Enter' || event.key === ' ') && select(event.target)) {
            event.preventDefault()
        }
    }

    const onFocus = (event: React.FocusEvent<SVGSVGElement>): void => {
        const code = codeAt(event.target)
        const rect = containerRef.current?.getBoundingClientRect()
        if (!code || !rect || !countries.has(code) || !(event.target instanceof Element)) {
            return
        }
        const box = event.target.getBoundingClientRect()
        const x = box.left + box.width / 2 - rect.left
        setHover({ code, x, y: box.top + box.height / 2 - rect.top, flip: x > rect.width / 2 })
    }

    const hovered = hover ? countries.get(hover.code) : undefined
    return (
        <div className="WorldMapViz" ref={containerRef}>
            <svg
                className={onItemClick ? 'WorldMapViz__map WorldMapViz__map--clickable' : 'WorldMapViz__map'}
                viewBox="0 0 2754 1200"
                role={onItemClick ? 'group' : 'img'}
                aria-label="World map"
                data-attr="dashboard-v2-world-map"
                onPointerMove={onPointerMove}
                onPointerLeave={() => setHover(null)}
                onClick={(event) => select(event.target)}
                onKeyDown={onKeyDown}
                onFocus={onFocus}
                onBlur={() => setHover(null)}
            >
                <Countries countries={countries} accent={accent} clickable={!!onItemClick} />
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
                            <span className="WorldMapViz__tooltipName">{countryName(hover.code)}</span>
                            <span className="WorldMapViz__tooltipValue">{formatValue(hovered.value)}</span>
                        </div>
                    </TooltipSurface>
                </div>
            )}
        </div>
    )
}
