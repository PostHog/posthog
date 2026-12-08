import type { DataFrame } from '../../../../query/queryTypes'

export type RetentionCohort = {
    /** The cohort's start, as the frame's time field holds it: epoch milliseconds or an ISO string. */
    start: unknown
    /** The count in the first period, which every share in the row is measured against. */
    size: number | null
    /** Each period's count as a share of `size`, from 0 to 1. Null past the end of the data. */
    shares: (number | null)[]
}

export type RetentionGroup = {
    name: string | null
    cohorts: RetentionCohort[]
}

export type RetentionGrid = {
    /** The column headers, from the frame with the most periods. */
    periods: string[]
    groups: RetentionGroup[]
    /** The cohort period, such as `hour` or `week`, when the frames name one. */
    interval: string | null
}

function countOf(value: unknown): number | null {
    return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function shareOf(count: number | null, size: number | null): number | null {
    if (count === null || size === null) {
        return null
    }
    // A cohort that nobody entered has no share to show, but its later periods are not missing data either.
    return size === 0 ? 0 : count / size
}

export function retentionGridFromFrames(frames: DataFrame[]): RetentionGrid {
    let periods: string[] = []
    const interval = frames.find((frame) => frame.meta?.interval)?.meta?.interval ?? null
    const groups = frames.flatMap((frame): RetentionGroup[] => {
        const cohortField = frame.fields.find((field) => field.type === 'time')
        const periodFields = frame.fields.filter((field) => field.type === 'number')
        if (!cohortField || cohortField.values.length === 0 || periodFields.length === 0) {
            return []
        }
        if (periodFields.length > periods.length) {
            periods = periodFields.map((field) => field.name)
        }
        const cohorts = cohortField.values.map((start, row): RetentionCohort => {
            const counts = periodFields.map((field) => countOf(field.values[row]))
            const size = counts[0]
            return { start, size, shares: counts.map((count) => shareOf(count, size)) }
        })
        return [{ name: frame.name ?? null, cohorts }]
    })
    return { periods, groups, interval }
}

/** Keeps the first cohorts, in table order, until their cells reach `maxCells`. Always keeps one, so the table is never empty. */
export function limitRetentionGrid(
    grid: RetentionGrid,
    maxCells: number
): { grid: RetentionGrid; hiddenCohorts: number } {
    let rowsLeft = Math.max(1, Math.floor(maxCells / Math.max(1, grid.periods.length)))
    let hiddenCohorts = 0
    const groups: RetentionGroup[] = []
    for (const group of grid.groups) {
        const kept = group.cohorts.slice(0, rowsLeft)
        hiddenCohorts += group.cohorts.length - kept.length
        rowsLeft -= kept.length
        if (kept.length > 0) {
            groups.push({ ...group, cohorts: kept })
        }
    }
    return { grid: { ...grid, groups }, hiddenCohorts }
}

export function hasNoCohorts(frames: DataFrame[]): boolean {
    return retentionGridFromFrames(frames).groups.length === 0
}
