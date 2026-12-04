import { humanFriendlyNumber } from 'lib/utils/numbers'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import type { FeatureFlagFilters } from '~/types'

import type { ExperimentHealthCheckResultApiRowsItem } from '../generated/api.schemas'
import { formatHealthPValue, formatHealthPercentage, formatHours } from './healthCheckValues'
import type { HealthPanelCheck } from './healthPanelChecks'

type HealthRow = ExperimentHealthCheckResultApiRowsItem

/** One cell of a check's table: text, a variant shown with its color, or a time in the reader's zone. */
export type HealthRowCell = { text: string } | { variant: string } | { time: string }

export interface HealthRowsColumn {
    key: string
    title: string
    align?: 'right'
}

export interface HealthConditionsChange {
    changedAt: string
    before: FeatureFlagFilters
    after: FeatureFlagFilters
}

export interface HealthRowsRow {
    cells: Record<string, HealthRowCell>
    /** What the row shows when it expands. Absent when the server sent no saved conditions for it. */
    conditionsChange?: HealthConditionsChange
}

export interface HealthRowsTable {
    columns: HealthRowsColumn[]
    rows: HealthRowsRow[]
}

/** A significant variant's difference against the smallest difference its sample can reliably detect. */
export interface HealthDetectableEffect {
    variant: string
    difference: number
    detectable: number
    /** The end of the shared scale, in percent, so every variant's line reads on the same axis. */
    scaleMax: number
}

function text(value: string): HealthRowCell {
    return { text: value }
}

function numberOf(row: HealthRow, key: string): number | null {
    const value = row[key]
    return typeof value === 'number' ? value : null
}

function stringOf(row: HealthRow, key: string): string | null {
    const value = row[key]
    return typeof value === 'string' ? value : null
}

function filtersOf(row: HealthRow, key: string): FeatureFlagFilters | null {
    const value = row[key]
    // The server sends the groups as the flag stores them, so their shape is the flag's, not a generated type.
    return typeof value === 'object' && value !== null && Array.isArray(value.groups)
        ? (value as FeatureFlagFilters)
        : null
}

function conditionsChangeOf(row: HealthRow): HealthConditionsChange | undefined {
    const changedAt = stringOf(row, 'changed_at')
    const before = filtersOf(row, 'before_filters')
    const after = filtersOf(row, 'after_filters')
    return changedAt && before && after ? { changedAt, before, after } : undefined
}

function count(row: HealthRow, key: string): HealthRowCell {
    const value = numberOf(row, key)
    return text(value === null ? '' : humanFriendlyNumber(value, 0))
}

function percentage(value: number | null, signed = false): string {
    if (value === null) {
        return ''
    }
    const sign = signed && value > 0 ? '+' : ''
    return `${sign}${formatHealthPercentage(value)}`
}

function rowsOf(check: HealthPanelCheck): HealthRow[] {
    // An exposure check carries no rows.
    return 'rows' in check ? (check.rows ?? []) : []
}

function significanceTable(rows: HealthRow[]): HealthRowsTable {
    return {
        columns: [
            { key: 'variant', title: 'Variant' },
            { key: 'difference', title: 'Difference', align: 'right' },
            { key: 'detectable', title: 'Smallest reliable difference', align: 'right' },
            { key: 'significant', title: 'Significant', align: 'right' },
        ],
        rows: rows.map((row) => ({
            cells: {
                variant: { variant: stringOf(row, 'variant') ?? '' },
                difference: text(percentage(numberOf(row, 'difference_percentage'), true)),
                detectable: text(percentage(numberOf(row, 'detectable_difference_percentage'))),
                significant: text(row.significant === true ? 'Yes' : 'No'),
            },
        })),
    }
}

function points(value: number | null): string {
    if (value === null) {
        return ''
    }
    const sign = value > 0 ? '+' : ''
    return `${sign}${Number(value.toFixed(1))} points`
}

function preExposureTable(rows: HealthRow[]): HealthRowsTable {
    return {
        columns: [
            { key: 'variant', title: 'Variant' },
            { key: 'difference', title: 'Difference before exposure', align: 'right' },
            { key: 'p_value', title: 'p-value', align: 'right' },
            { key: 'cuped_shift', title: 'Moved by CUPED', align: 'right' },
        ],
        rows: rows.map((row) => {
            const pValue = numberOf(row, 'pre_exposure_p_value')
            return {
                cells: {
                    variant: { variant: stringOf(row, 'variant') ?? '' },
                    difference: text(percentage(numberOf(row, 'pre_exposure_difference_percentage'), true)),
                    p_value: text(pValue === null ? '' : formatHealthPValue(pValue)),
                    cuped_shift: text(points(numberOf(row, 'cuped_shift_percentage'))),
                },
            }
        }),
    }
}

function forcedTable(rows: HealthRow[], units: string): HealthRowsTable {
    return {
        columns: [
            { key: 'variant', title: 'Variant' },
            { key: 'matched', title: capitalizeFirstLetter(units), align: 'right' },
            { key: 'forced', title: 'Forced by a release condition', align: 'right' },
            { key: 'share', title: 'Share forced', align: 'right' },
        ],
        rows: rows.map((row) => ({
            cells: {
                variant: { variant: stringOf(row, 'variant') ?? '' },
                matched: count(row, 'variant_matched_count'),
                forced: count(row, 'forced_count'),
                share: text(percentage(numberOf(row, 'forced_percentage'))),
            },
        })),
    }
}

function metricLabel(row: HealthRow): string {
    const name = stringOf(row, 'metric_name') ?? ''
    const side = stringOf(row, 'ratio_side')
    const role = stringOf(row, 'metric_role')
    const metric = side ? `${capitalizeFirstLetter(side)} of ${name}` : name
    return role ? `${metric} (${role})` : metric
}

function zeroMetricsTable(rows: HealthRow[], units: string): HealthRowsTable {
    return {
        columns: [
            { key: 'metric', title: 'Metric at 0 in every variant' },
            { key: 'samples', title: capitalizeFirstLetter(units), align: 'right' },
            { key: 'data', title: 'Data', align: 'right' },
        ],
        rows: rows.map((row) => {
            const hours = numberOf(row, 'data_hours')
            return {
                cells: {
                    metric: text(metricLabel(row)),
                    samples: count(row, 'sample_count'),
                    data: text(hours === null ? '' : formatHours(hours)),
                },
            }
        }),
    }
}

function changeEffect(row: HealthRow, units: string): string {
    if (row.before_exposure === true) {
        return 'Saved before anyone was exposed, so it moved nobody'
    }
    if (row.before_exposure === null) {
        return "Couldn't tell whether anyone was exposed before it"
    }
    return `Saved after ${units} were exposed`
}

function flagChangesTable(rows: HealthRow[], units: string): HealthRowsTable {
    // Only a change of the bucketing names its setting, because the split and the conditions are one setting each.
    const namesSetting = rows.some((row) => stringOf(row, 'changed_setting') !== null)
    return {
        columns: [
            { key: 'saved', title: 'Saved' },
            ...(namesSetting ? [{ key: 'setting', title: 'Setting' }] : []),
            { key: 'before', title: 'Before' },
            { key: 'after', title: 'After' },
            { key: 'effect', title: 'Effect' },
        ],
        rows: rows.map((row) => ({
            cells: {
                saved: { time: stringOf(row, 'changed_at') ?? '' },
                ...(namesSetting ? { setting: text(stringOf(row, 'changed_setting') ?? '') } : {}),
                before: text(stringOf(row, 'before') ?? ''),
                after: text(stringOf(row, 'after') ?? ''),
                effect: text(changeEffect(row, units)),
            },
            conditionsChange: conditionsChangeOf(row),
        })),
    }
}

function receivedText(received: HealthRow[string]): string {
    if (received === true) {
        return 'Yes'
    }
    // PostHog keeps no record of the name, so it can't tell.
    return received === false ? 'No' : 'Unknown'
}

function metricEventsTable(rows: HealthRow[]): HealthRowsTable {
    return {
        columns: [
            { key: 'metric', title: 'Metric' },
            { key: 'event', title: 'Event' },
            { key: 'received', title: 'Received' },
        ],
        rows: rows.map((row) => ({
            cells: {
                metric: text(metricLabel(row)),
                event: text(stringOf(row, 'event') ?? ''),
                received: text(receivedText(row.event_received)),
            },
        })),
    }
}

/** What a check read per variant, metric or flag change, as a table. Null for a check that read no rows. */
export function healthCheckRowsTable(check: HealthPanelCheck, units: string): HealthRowsTable | null {
    const rows = rowsOf(check)
    if (rows.length === 0) {
        return null
    }
    switch (check.key) {
        case 'early_significance':
            return significanceTable(rows)
        case 'pre_exposure_difference':
            return preExposureTable(rows)
        case 'forced_variant_release_condition':
            return forcedTable(rows, units)
        case 'metric_all_zero':
            return zeroMetricsTable(rows, units)
        case 'metric_event_not_ingested':
            return metricEventsTable(rows)
        case 'split_changed_mid_run':
        case 'bucketing_changed_mid_run':
        case 'release_conditions_changed_mid_run':
            return flagChangesTable(rows, units)
        default:
            return null
    }
}

function scaleMax(largest: number): number {
    // A quarter of headroom keeps the marker off the end of the line, and a multiple of 5 gives a readable axis.
    return Math.max(5, Math.ceil((largest * 1.25) / 5) * 5)
}

export function healthFlagChangeTimes(check: HealthPanelCheck): string[] {
    return rowsOf(check).flatMap((row) => {
        const changedAt = stringOf(row, 'changed_at')
        return changedAt ? [changedAt] : []
    })
}

/** Whether a flag change of the check came after anyone was exposed. A change the server couldn't time counts too. */
export function healthChangedWhileExposed(check: HealthPanelCheck): boolean {
    return rowsOf(check).some((row) => row.before_exposure !== true)
}

/** The significant variants of the significance check, each against the difference its sample can detect. */
export function healthDetectableEffects(check: HealthPanelCheck): HealthDetectableEffect[] {
    if (check.key !== 'early_significance') {
        return []
    }
    const effects = rowsOf(check)
        .filter((row) => row.significant === true)
        .flatMap((row) => {
            const variant = stringOf(row, 'variant')
            const difference = numberOf(row, 'difference_percentage')
            const detectable = numberOf(row, 'detectable_difference_percentage')
            return variant === null || difference === null || detectable === null
                ? []
                : [{ variant, difference, detectable }]
        })
    const max = scaleMax(Math.max(0, ...effects.flatMap((effect) => [Math.abs(effect.difference), effect.detectable])))
    return effects.map((effect) => ({ ...effect, scaleMax: max }))
}
