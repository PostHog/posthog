import './ChartTypeChoices.css'

import clsx from 'clsx'

import type { DataFrame } from '../../../query/queryTypes'
import type { VizDefinition } from '../vizTypes'
import { ChartTypePreview } from './ChartTypePreview'

/** Kinds of chart to pick from, each with a preview of the chart's own data drawn as that kind. */
export function ChartTypeChoices({
    vizTypes,
    current,
    frames,
    options,
    onPick,
}: {
    vizTypes: VizDefinition[]
    /** The chart's own kind, which shows as picked. */
    current: string
    frames: DataFrame[] | undefined
    /** The chart's own options. Only its own kind is drawn with them, since a switch of kind drops them. */
    options: unknown
    onPick: (viz: VizDefinition) => void
}): JSX.Element {
    return (
        <div className="ChartTypeChoices">
            {vizTypes.map((viz) => (
                <div
                    key={viz.type}
                    className={clsx(
                        'ChartTypeChoices__choice',
                        viz.type === current && 'ChartTypeChoices__choice--picked'
                    )}
                >
                    <span
                        className="ChartTypeChoices__preview"
                        aria-hidden="true"
                        // `inert` keeps a preview's own buttons, such as a legend, out of the tab order. React 18 types lack the attribute.
                        {...{ inert: '' }}
                    >
                        <ChartTypePreview
                            viz={viz}
                            frames={frames}
                            options={viz.type === current ? options : undefined}
                        />
                    </span>
                    <button
                        type="button"
                        className="ChartTypeChoices__button"
                        aria-pressed={viz.type === current}
                        data-attr={`dashboard-v2-chart-editor-type-${viz.type}`}
                        onClick={() => onPick(viz)}
                    >
                        {viz.label}
                    </button>
                </div>
            ))}
        </div>
    )
}
