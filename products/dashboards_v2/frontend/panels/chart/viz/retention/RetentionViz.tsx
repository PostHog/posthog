import './RetentionViz.css'

import { Fragment, useContext, useMemo } from 'react'

import { dayjs } from 'lib/dayjs'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { timeOf } from '../../data/timeSeriesFrames'
import type { NoOptions } from '../../vizTypes'
import { limitRetentionGrid, retentionGridFromFrames } from './retentionGrid'

const PERCENT = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const NUMBER = new Intl.NumberFormat()
// Enough cells to fill a large tile; past this the table's layout stalls the dashboard.
const MAX_CELLS = 5_000

function cohortLabel(start: unknown, timezone: string | undefined, interval: string | null): string {
    const time = timeOf(String(start))
    if (!Number.isFinite(time)) {
        return String(start ?? '')
    }
    // Cohorts start on the project's clock, so they are read in its timezone to keep their date and hour.
    return (timezone ? dayjs.utc(time).tz(timezone) : dayjs(time)).format(
        interval === 'hour' ? 'MMM D, h A' : 'MMM D, YYYY'
    )
}

/** The classic retention table: a row per cohort, a column per period, each cell shaded by its share of the cohort. */
export function RetentionViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { timezone } = useContext(PanelHostContext)
    const { grid, hiddenCohorts } = useMemo(
        () => limitRetentionGrid(retentionGridFromFrames(frames), MAX_CELLS),
        [frames]
    )
    const { periods, groups, interval } = grid
    const showGroupNames = groups.length > 1 || groups.some((group) => group.name !== null)
    const shownCohorts = groups.reduce((count, group) => count + group.cohorts.length, 0)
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
                                    <th className="RetentionViz__cohort">
                                        {cohortLabel(cohort.start, timezone, interval)}
                                    </th>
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
            {hiddenCohorts > 0 && (
                <p className="RetentionViz__note">
                    Showing the first {NUMBER.format(shownCohorts)} of {NUMBER.format(shownCohorts + hiddenCohorts)}{' '}
                    cohorts.
                </p>
            )}
        </div>
    )
}
