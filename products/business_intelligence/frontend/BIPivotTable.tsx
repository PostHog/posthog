import { useMemo, useState } from 'react'

import { IconChevronDown, IconChevronRight } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTable, Tooltip } from '@posthog/lemon-ui'

import { getContrastingTextClass } from '~/queries/nodes/DataVisualization/colorUtils'
import { estimateColumnWidths } from '~/queries/nodes/DataVisualization/Components/Table'
import { BIConfig } from '~/queries/schema/schema-business-intelligence'
import { ChartSettings } from '~/queries/schema/schema-general'

import { captureBIWorksheetAction } from './biEditorAnalytics'
import { getBIFieldPillLabel } from './biEditorTypes'
import { biPivotKey, BIPivotMember, buildBIPivotModel, getBIPivotCollapsedKeys, visibleBIPivotMembers } from './biPivot'
import { formatBIMeasure, getBIResultMeasures } from './biResultPresentation'

// Virtualization still needs a full-size scroll area, which browsers cap even with only a few cells mounted.
const MAX_PIVOT_MEASURE_COLUMNS = 10000
const MAX_PIVOT_ROWS = 100000
const MAX_WIDTH_ESTIMATE_TITLE_LENGTH = 1024

interface BIPivotTableRow {
    key: string
    member: BIPivotMember
    showValues: boolean
    measure?: ReturnType<typeof getBIResultMeasures>[number]
}

export function BIPivotTable({
    config,
    columns,
    results,
    chartSettings,
    onInspect,
    embedded,
    cellBackground,
    formattingLoadFailed,
}: {
    embedded?: boolean
    cellBackground?: (record: Record<string, unknown>, column: string) => string | undefined
    formattingLoadFailed?: boolean
    config: BIConfig
    columns: string[]
    results: unknown[][]
    chartSettings?: ChartSettings
    onInspect?: (record: Record<string, unknown>) => void
}): JSX.Element {
    const expansionScope = JSON.stringify([
        config.pivotInitialState ?? 'expanded',
        config.rows.map((field) => [field.id, field.expression]),
        config.columns.map((field) => [field.id, field.expression]),
    ])
    const [expansion, setExpansion] = useState<{
        scope: string
        rows: Record<string, boolean>
        columns: Record<string, boolean>
    }>({ scope: expansionScope, rows: {}, columns: {} })
    if (expansion.scope !== expansionScope) {
        setExpansion({ scope: expansionScope, rows: {}, columns: {} })
    }
    const expandedRows = expansion.scope === expansionScope ? expansion.rows : undefined
    const expandedColumns = expansion.scope === expansionScope ? expansion.columns : undefined
    const model = useMemo(() => buildBIPivotModel(config, columns, results), [config, columns, results])
    const collapsedRows = useMemo(
        () => getBIPivotCollapsedKeys(model.rows, config.pivotInitialState, expandedRows),
        [model.rows, config.pivotInitialState, expandedRows]
    )
    const collapsedColumns = useMemo(
        () => getBIPivotCollapsedKeys(model.columns, config.pivotInitialState, expandedColumns),
        [model.columns, config.pivotInitialState, expandedColumns]
    )
    const columnMembers = useMemo(
        () => new Map(visibleBIPivotMembers(model.columns, new Set(), true).map((member) => [member.key, member])),
        [model.columns]
    )
    const measures = useMemo(() => getBIResultMeasures(config, chartSettings), [config, chartSettings])
    const measuresOnRows = config.values.every((value) => value.shelf !== 'columns')
    const mixedMeasureShelves = !measuresOnRows && config.values.some((value) => value.shelf !== 'columns')
    const measuresPerColumn = measuresOnRows ? 1 : measures.length
    const rows = useMemo(() => visibleBIPivotMembers(model.rows, collapsedRows, true), [model.rows, collapsedRows])
    const visibleColumns = useMemo(
        () => visibleBIPivotMembers(model.columns, collapsedColumns, !!config.totals?.subtotals),
        [model.columns, collapsedColumns, config.totals?.subtotals]
    )
    const exceedsRowLimit = rows.length * (measuresOnRows ? measures.length : 1) > MAX_PIVOT_ROWS
    const exceedsColumnLimit = visibleColumns.length * measuresPerColumn > MAX_PIVOT_MEASURE_COLUMNS
    const tableRows = useMemo<BIPivotTableRow[]>(
        () =>
            exceedsRowLimit || exceedsColumnLimit
                ? []
                : rows.flatMap((member) => {
                      const row = {
                          member,
                          showValues:
                              !member.children.length || collapsedRows.has(member.key) || !!config.totals?.subtotals,
                      }
                      return measuresOnRows
                          ? measures.map((measure) => ({ ...row, key: `${member.key}:${measure.column}`, measure }))
                          : [{ ...row, key: member.key }]
                  }),
        [rows, measures, measuresOnRows, exceedsRowLimit, exceedsColumnLimit, collapsedRows, config.totals?.subtotals]
    )
    const rowTitle = [...config.rows.map(getBIFieldPillLabel), ...(measuresOnRows ? ['Measure'] : [])].join(' / ')
    const virtualizeColumns = visibleColumns.length * measuresPerColumn > 50
    const columnWidths = useMemo(() => {
        if (exceedsRowLimit || exceedsColumnLimit) {
            return []
        }
        const titles = [
            rowTitle,
            ...(virtualizeColumns
                ? []
                : visibleColumns.flatMap((column) =>
                      (measuresOnRows ? [undefined] : measures).map((measure) =>
                          [column.label, measure?.label].filter(Boolean).join(' / ')
                      )
                  )),
        ].map((title) => title.slice(0, MAX_WIDTH_ESTIMATE_TITLE_LENGTH))
        // Sample the result, not mounted cells, so scrolling cannot change the layout.
        return estimateColumnWidths(titles, tableRows.length, (rowIndex, columnIndex) => {
            const row = tableRows[rowIndex]
            let label: string
            if (columnIndex === 0) {
                const indentation = '  '.repeat(Math.max(0, row.member.path.length - 1))
                label = `${indentation}${row.member.children.length ? '   ' : ''}${row.member.label}${row.measure ? ` ${row.measure.label}` : ''}`
            } else {
                const column = visibleColumns[Math.floor((columnIndex - 1) / measuresPerColumn)]
                const measure = row.measure ?? measures[(columnIndex - 1) % measuresPerColumn]
                const record = model.cells.get(row.member.key)?.get(column.key)
                label = formatBIMeasure(row.showValues ? record?.[measure.column] : null, measure.settings)
            }
            return { value: label, formattedValue: label, type: 'STRING' }
        })
    }, [
        rowTitle,
        virtualizeColumns,
        visibleColumns,
        measuresOnRows,
        measures,
        measuresPerColumn,
        tableRows,
        model.cells,
        exceedsRowLimit,
        exceedsColumnLimit,
    ])
    if (exceedsRowLimit) {
        return (
            <LemonBanner type="info">
                This pivot has more than 100,000 rows. Reduce the row dimensions or measures, or use Top N.
            </LemonBanner>
        )
    }
    if (exceedsColumnLimit) {
        return (
            <LemonBanner type="info">
                This pivot has more than 10,000 measure columns. Reduce the column dimensions or use Top N.
            </LemonBanner>
        )
    }
    const toggle = (member: BIPivotMember, side: 'rows' | 'columns'): void => {
        const expanded = (side === 'rows' ? collapsedRows : collapsedColumns).has(member.key)
        setExpansion((current) => {
            const state = current?.scope === expansionScope ? current : { scope: expansionScope, rows: {}, columns: {} }
            return { ...state, [side]: { ...state[side], [member.key]: expanded } }
        })
        captureBIWorksheetAction('pivot_hierarchy_toggled', config, {
            hierarchy_axis: side,
            hierarchy_depth: member.path.length,
            expanded,
        })
    }
    const header = (member: BIPivotMember, side: 'rows' | 'columns'): JSX.Element => {
        const collapsed = (side === 'rows' ? collapsedRows : collapsedColumns).has(member.key)
        return member.children.length ? (
            <LemonButton
                size="xsmall"
                type="tertiary"
                className="max-w-full"
                truncate
                tooltip={<span className="ph-replay-block ph-no-capture">{member.label}</span>}
                icon={collapsed ? <IconChevronRight /> : <IconChevronDown />}
                aria-expanded={!collapsed}
                aria-label={`${collapsed ? 'Expand' : 'Collapse'} ${member.label}`}
                data-attr={`bi-pivot-toggle-${side}`}
                onClick={() => toggle(member, side)}
            >
                {member.label}
            </LemonButton>
        ) : (
            <Tooltip title={<span className="ph-replay-block ph-no-capture">{member.label}</span>}>
                <span className="block truncate">{member.label}</span>
            </Tooltip>
        )
    }
    const headerRows = Array.from({ length: config.columns.length }, (_, depth) => {
        const cells: { title: React.ReactNode; colSpan: number; key: string }[] = [
            {
                title: depth === 0 ? config.columns.map(getBIFieldPillLabel).join(' / ') : '',
                colSpan: 1,
                key: 'rows',
            },
        ]
        for (const column of visibleColumns) {
            const path = column.path.slice(0, depth + 1)
            const key = biPivotKey(path)
            const previous = cells[cells.length - 1]
            if (previous.key === key) {
                previous.colSpan += measuresPerColumn
            } else {
                const member = columnMembers.get(key)
                cells.push({
                    key,
                    colSpan: measuresPerColumn,
                    title:
                        depth < column.path.length && member
                            ? header(member, 'columns')
                            : depth === 0 && !column.path.length
                              ? 'Total'
                              : depth === column.path.length && column.children.length
                                ? 'Subtotal'
                                : '',
                })
            }
        }
        return cells
    })
    return (
        <div className="h-full w-full min-h-0 min-w-0 flex flex-col" data-attr="bi-pivot-table">
            {mixedMeasureShelves && (
                <LemonBanner type="info">
                    Measures on both shelves are shown as columns. Move all measures to Rows to show them vertically.
                </LemonBanner>
            )}
            {formattingLoadFailed && (
                <LemonBanner type="warning">
                    Couldn't load conditional formatting. Reload the page to try again.
                </LemonBanner>
            )}
            <LemonTable<BIPivotTableRow>
                className="DataVisualizationTable"
                embedded={embedded}
                allowContentScroll
                virtualized
                virtualizedColumnWidth={virtualizeColumns ? 192 : undefined}
                tableLayout="fixed"
                tableStyle={
                    virtualizeColumns
                        ? undefined
                        : { minWidth: columnWidths.reduce((total, width) => total + width, 0) }
                }
                rowKey="key"
                dataSource={tableRows}
                useURLForSorting={false}
                firstColumnSticky
                uppercaseHeader={false}
                headerRows={headerRows}
                emptyState="No results for these filters"
                columns={[
                    {
                        key: 'rows',
                        title: rowTitle,
                        width: columnWidths[0],
                        render: (_, { member, measure }) => (
                            <div className="flex min-w-0 items-center gap-1 whitespace-nowrap">
                                {member.path.slice(1).map((_, index) => (
                                    <span key={index} className="w-3 shrink-0" />
                                ))}
                                {header(member, 'rows')}
                                {measure && (
                                    <Tooltip
                                        title={<span className="ph-replay-block ph-no-capture">{measure.label}</span>}
                                    >
                                        <span className="block truncate">{measure.label}</span>
                                    </Tooltip>
                                )}
                            </div>
                        ),
                    },
                    ...visibleColumns.flatMap((column, columnIndex) =>
                        (measuresOnRows ? [undefined] : measures).map((columnMeasure, measureIndex) => {
                            let cachedRow: BIPivotTableRow | undefined
                            let background: string | undefined
                            const getBackground = (row: BIPivotTableRow): string | undefined => {
                                if (cachedRow !== row) {
                                    const measure = row.measure ?? columnMeasure!
                                    const record = model.cells.get(row.member.key)?.get(column.key)
                                    background =
                                        record && row.showValues ? cellBackground?.(record, measure.column) : undefined
                                    cachedRow = row
                                }
                                return background
                            }
                            return {
                                key: `${column.key}:${columnMeasure?.column ?? 'values'}`,
                                title: columnMeasure?.label ?? '',
                                width: virtualizeColumns
                                    ? undefined
                                    : columnWidths[1 + columnIndex * measuresPerColumn + measureIndex],
                                align: 'right' as const,
                                style: (_: unknown, row: BIPivotTableRow) => ({ backgroundColor: getBackground(row) }),
                                className: (_: unknown, row: BIPivotTableRow) => {
                                    const color = getBackground(row)
                                    return color ? getContrastingTextClass(color) : ''
                                },
                                render: (_: unknown, row: BIPivotTableRow) => {
                                    const measure = row.measure ?? columnMeasure!
                                    const record = model.cells.get(row.member.key)?.get(column.key)
                                    const label = formatBIMeasure(
                                        row.showValues ? record?.[measure.column] : null,
                                        measure.settings
                                    )
                                    return record && row.showValues && onInspect ? (
                                        <LemonButton
                                            size="xsmall"
                                            type="tertiary"
                                            fullWidth
                                            noPadding
                                            data-attr="bi-pivot-inspect"
                                            onClick={() => onInspect(record)}
                                            tooltip="Explore this result"
                                        >
                                            <span
                                                className={`w-full text-right ${getBackground(row) ? getContrastingTextClass(getBackground(row)!) : ''}`}
                                            >
                                                {label}
                                            </span>
                                        </LemonButton>
                                    ) : (
                                        label
                                    )
                                },
                            }
                        })
                    ),
                ]}
            />
        </div>
    )
}
