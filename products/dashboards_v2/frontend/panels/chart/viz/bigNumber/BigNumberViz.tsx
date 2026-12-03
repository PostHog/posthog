import './BigNumberViz.css'

import type { DataFrame } from '../../../../query/queryTypes'
import { latestValue } from '../../data/frameShapes'
import { METRIC_FORMATTERS, thresholdColor } from '../metric/metricSpec'
import type { BigNumberOptions } from './bigNumberSpec'

export function BigNumberViz({ frames, options }: { frames: DataFrame[]; options: BigNumberOptions }): JSX.Element {
    const latest = latestValue(frames.slice(0, 1))
    const text = latest === null ? '-' : METRIC_FORMATTERS[options.format ?? 'number'](latest)
    return (
        <div className="BigNumberViz">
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
        </div>
    )
}
