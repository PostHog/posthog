import './BigNumberViz.css'

import type { DataFrame } from '../../../../query/queryTypes'
import { latestValue, splitPrevious } from '../../data/frameShapes'
import { formatMetricValue, thresholdColor } from '../metric/metricSpec'
import { useElementSize } from '../metric/useElementSize'
import type { BigNumberOptions } from './bigNumberSpec'

export function BigNumberViz({ frames, options }: { frames: DataFrame[]; options: BigNumberOptions }): JSX.Element {
    const { current, change } = splitPrevious(frames)
    const latest = latestValue(current.slice(0, 1))
    const [ref, { width, height }] = useElementSize<HTMLDivElement>()
    // Mirrors the font-size rule in BigNumberViz.css. The full value is kept while its font stays at least 70% of
    // what a compact value of about five characters would get.
    const fontFor = (chars: number): number => Math.min(0.5 * height, (1.5 * width) / Math.max(chars, 3))
    const fits = (text: string): boolean => fontFor(text.length) >= 0.7 * fontFor(5)
    const text = latest === null ? '-' : formatMetricValue(latest, options.format, fits)
    return (
        <div className="BigNumberViz" ref={ref}>
            {/* The font scales with the tile, and shrinks further per character so a long value still fits. */}
            <span
                className="BigNumberViz__value"
                style={
                    {
                        '--chars': Math.max(text.length, 3),
                        color:
                            latest !== null && options.thresholds
                                ? thresholdColor(latest, options.thresholds)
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
