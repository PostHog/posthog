import './BigNumberViz.css'

import clsx from 'clsx'

import type { DataFrame } from '../../../../query/queryTypes'
import { currentPeriod, formatPercentChange, percentChange, previousPeriodOf } from '../../data/comparedFrames'
import { latestValue } from '../../data/frameShapes'
import { METRIC_FORMATTERS } from '../metric/metricSpec'
import type { BigNumberOptions } from './bigNumberSpec'

export function BigNumberViz({ frames, options }: { frames: DataFrame[]; options: BigNumberOptions }): JSX.Element {
    const format = METRIC_FORMATTERS[options.format ?? 'number']
    const first = currentPeriod(frames)[0]
    const latest = latestValue(first ? [first] : [])
    const previousFrame = first ? previousPeriodOf(frames, first) : undefined
    const previous = previousFrame ? latestValue([previousFrame]) : null
    const change = percentChange(latest, previous)
    const text = latest === null ? '-' : format(latest)
    const good = change !== null && (options.lowerIsBetter ? change <= 0 : change >= 0)
    return (
        <div className={clsx('BigNumberViz', previousFrame && 'BigNumberViz--compared')}>
            {/* The font scales with the tile, and shrinks further per character so a long value still fits. */}
            <span
                className="BigNumberViz__value"
                style={{ '--chars': Math.max(text.length, 3) } as React.CSSProperties}
            >
                {text}
            </span>
            {previousFrame && (
                <span
                    className={clsx(
                        'BigNumberViz__change',
                        change !== null &&
                            change !== 0 &&
                            (good ? 'BigNumberViz__change--good' : 'BigNumberViz__change--bad')
                    )}
                    title={previous === null ? undefined : `Previous period: ${format(previous)}`}
                >
                    {change === null ? 'No data to compare with' : `${formatPercentChange(change)} vs previous period`}
                </span>
            )}
        </div>
    )
}
