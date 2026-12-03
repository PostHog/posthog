import './RetentionViz.css'

import { Fragment, useContext, useMemo } from 'react'

import { dayjs } from 'lib/dayjs'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { timeOf } from '../../data/timeSeriesFrames'
import type { NoOptions } from '../../vizTypes'
import { retentionGridFromFrames } from './retentionGrid'

const PERCENT = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const NUMBER = new Intl.NumberFormat()

function cohortLabel(start: unknown, timezone: string | undefined): string {
    const time = timeOf(String(start))
    if (!Number.isFinite(time)) {
        return String(start ?? '')
    }
    // Cohorts start at midnight in the project's timezone, so they are read there to keep their date.
    return (timezone ? dayjs.utc(time).tz(timezone) : dayjs(time)).format('MMM D, YYYY')
}

/** The classic retention table: a row per cohort, a column per period, each cell shaded by its share of the cohort. */
export function RetentionViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { timezone } = useContext(PanelHostContext)
    const { periods, groups } = useMemo(() => retentionGridFromFrames(frames), [frames])
    const showGroupNames = groups.length > 1 || groups.some((group) => group.name !== null)
    return (
        <div className="RetentionViz">
            <table className="RetentionViz__table">
                <thead>
                    <tr>
                        <th className="RetentionViz__head RetentionViz__head--cohort">Cohort</th>
                        <th className="RetentionViz__head RetentionViz__head--size">Size</th>
                        {periods.map((period) => (
                            <th key={period} className="RetentionViz__head">
                                {period}
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {groups.map((group, groupIndex) => (
                        <Fragment key={groupIndex}>
                            {showGroupNames && (
                                <tr>
                                    <th colSpan={periods.length + 2} className="RetentionViz__group">
                                        {group.name ?? 'None'}
                                    </th>
                                </tr>
                            )}
                            {group.cohorts.map((cohort, row) => (
                                <tr key={row}>
                                    <th className="RetentionViz__cohort">{cohortLabel(cohort.start, timezone)}</th>
                                    <td className="RetentionViz__size">
                                        {cohort.size === null ? '' : NUMBER.format(cohort.size)}
                                    </td>
                                    {periods.map((period, column) => {
                                        const share = cohort.shares[column] ?? null
                                        if (share === null) {
                                            return <td key={period} className="RetentionViz__cell" />
                                        }
                                        const shade = Math.min(Math.max(share, 0), 1)
                                        return (
                                            <td
                                                key={period}
                                                className={`RetentionViz__cell RetentionViz__cell--filled${shade >= 0.7 ? ' RetentionViz__cell--strong' : ''}`}
                                                style={{ '--share': shade } as React.CSSProperties}
                                            >
                                                {PERCENT.format(share)}
                                            </td>
                                        )
                                    })}
                                </tr>
                            ))}
                        </Fragment>
                    ))}
                </tbody>
            </table>
        </div>
    )
}
