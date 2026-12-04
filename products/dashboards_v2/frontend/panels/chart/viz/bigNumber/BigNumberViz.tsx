import './BigNumberViz.css'

import type { DataFrame } from '../../../../query/queryTypes'
import { averageValue, latestValue, splitPrevious } from '../../data/frameShapes'
import { formatMetricValue, thresholdColor } from '../metric/metricSpec'
import { useElementSize } from '../metric/useElementSize'
import type { BigNumberOptions } from './bigNumberSpec'

export function BigNumberViz({ frames, options }: { frames: DataFrame[]; options: BigNumberOptions }): JSX.Element {
    const { current, change } = splitPrevious(frames)
    const value = (options.value === 'average' ? averageValue : latestValue)(current.slice(0, 1))
    const [ref, { width, height }] = useElementSize<HTMLDivElement>()
    // Mirrors the font-size rule in BigNumberViz.css. The full value is kept while its font stays readable:
    // 48px, or half the height in a shorter tile.
    const fontFor = (chars: number): number => Math.min(0.5 * height, (1.5 * width) / Math.max(chars, 3))
    const fits = (text: string): boolean => fontFor(text.length) >= Math.min(0.5 * height, 48)
    const text = value === null ? '-' : formatMetricValue(value, options.format, fits)
    return (
        <div className="BigNumberViz" ref={ref}>
            {/* The font scales with the tile, and shrinks further per character so a long value still fits. */}
            <span
                className="BigNumberViz__value"
                style={
                    {
                        '--chars': Math.max(text.length, 3),
                        color:
                            value !== null && options.thresholds
                                ? thresholdColor(value, options.thresholds)
                                : undefined,
                    } as React.CSSProperties
                }
            >
                {text}
            </span>
            {change !== null && <Change percent={change} lowerIsBetter={options.lowerIsBetter} />}
        </div>
    )
}

function Change({ percent, lowerIsBetter }: { percent: number; lowerIsBetter?: boolean }): JSX.Element {
    const rounded = Math.abs(percent).toFixed(1)
    if (Number(rounded) === 0) {
        return <span className="BigNumberViz__change">No change</span>
    }
    const up = percent > 0
    return (
        <span className="BigNumberViz__change" data-tone={up === !lowerIsBetter ? 'good' : 'bad'}>
            {up ? 'Up' : 'Down'} {rounded}%
        </span>
    )
}
