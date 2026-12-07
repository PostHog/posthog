import { dayjs } from 'lib/dayjs'
import {
    escapeDottedHogQLIdentifier,
    escapeHogQLString,
    escapePropertyAsHogQLIdentifier,
    escapeRawPropertyAsHogQLIdentifier,
} from 'lib/utils/hogql'

import { getAutoBoxPlotSettings } from '~/queries/nodes/DataVisualization/Components/Charts/sqlBoxPlotAdapter'
import {
    BIConfig,
    BISort,
    BIQueryLimit,
    BIAggregation,
    BIDateBucket,
    BIDataSource,
    BIField,
    BIValue,
    BIFilter,
    BIFilterOperator,
    BIResultFilter,
} from '~/queries/schema/schema-business-intelligence'
import {
    ChartSettings,
    DataVisualizationNode,
    DatabaseSchemaTable,
    DatabaseSerializedFieldType,
    HogQLQuery,
    NodeKind,
} from '~/queries/schema/schema-general'
import { ChartDisplayType } from '~/types'

import {
    BI_TABLE_CALCULATIONS,
    buildBIAnalysisQuery,
    hasBIAnalysis,
    isBIAnalysisConfig,
    isBITableCalculation,
} from './biAnalysis'
import { biComparisonSeries, getBIComparisonDisabledReason, getBIComparisonDateExpression } from './biComparison'
import { limitBIComparisonQuery } from './biComparisonLimit'
import {
    buildBIConditionExpression,
    isBIConditionGroup,
    isBIResultFilter,
    normalizeBIConditionGroup,
} from './biFilterGroups'
import { localFieldError } from './biLocalFields'
import { getBIMeasureSettings, isBIMeasureSettings, mergeBIMeasureSettings } from './biMeasureSettings'
import { getBIChartFields, getBIPaneFields, isBIPanes } from './biPaneConfig'
import { getBIFiltersPlaceholder, getBIQueryFilters, normalizeBIDates } from './biQueryFilters'
import { isBIPivotTable } from './biTableLayout'

export enum BIEditorView {
    SQL = 'sql',
    BI = 'bi',
}

export type BIShelf = 'rows' | 'columns' | 'values' | 'filters'

export const BI_QUERY_LIMITS = [100, 1000, 10000, 50000] as const

export interface BISortOption {
    key: string
    label: string
    expression: string
}

export function getBIDataSourceKey(source: BIDataSource): string {
    return JSON.stringify([source.connectionId ?? null, source.table])
}

/** Keys an open editor by shelf too, because the same field can sit on several shelves at once. */
export function getBIShelfEditorKey(shelf: BIShelf, fieldId: string): string {
    return `${shelf}:${fieldId}`
}

export function getBIFieldId(source: BIDataSource, expression: string): string {
    return JSON.stringify([source.connectionId ?? null, source.table, expression])
}

export function changeBIFilterOperator(filter: BIFilter, operator: BIFilterOperator): BIFilter {
    const wasMultiple = ['in', 'not_in'].includes(filter.operator)
    const isMultiple = ['in', 'not_in'].includes(operator)
    if (wasMultiple === isMultiple) {
        return { ...filter, operator }
    }
    return {
        ...filter,
        operator,
        ...(isMultiple
            ? { values: filter.values ?? (filter.value ? [filter.value] : []) }
            : { value: filter.values?.[0] ?? '', values: filter.values?.slice(0, 1) }),
    }
}

export interface BIEditorState {
    editorView: BIEditorView
    config: BIConfig
}

export interface BIQueryBuildResult {
    query: string
    node: DataVisualizationNode
}

function mergeBIAxisLabel(
    current: string | undefined,
    previous: string | undefined,
    generated: string | undefined
): string | undefined {
    return current !== previous ? (current ?? generated) : generated
}

function getBIChartColumnLabel(settings: ChartSettings | undefined, column: string): string | undefined {
    if (settings?.xAxis?.column === column) {
        return settings.xAxisLabel
    }
    const axis = settings?.yAxis?.find((axis) => axis.column === column)
    return (
        axis?.settings?.display?.label ??
        (settings?.yAxis?.length === 1 ? settings.leftYAxisSettings?.label : undefined)
    )
}

export function mergeBIChartSettings(
    current: ChartSettings | undefined,
    generated: ChartSettings | undefined,
    previousDefaults?: ChartSettings,
    preserveNumericAxes = false,
    numericColumns: string[] = []
): ChartSettings | undefined {
    if (!generated) {
        if (current?.seriesBreakdownColumn) {
            const { xAxis, xAxisLabel, yAxis, seriesBreakdownColumn, showLegend, ...settings } = current
            return settings
        }
        return current
    }
    if (preserveNumericAxes && current?.xAxis?.column) {
        const axes = [
            generated.xAxis,
            ...(generated.yAxis ?? []),
            ...numericColumns.map((column) => ({ column, settings: undefined })),
        ].filter((axis) => axis?.column)
        const selectedX = axes.find((axis) => axis?.column === current.xAxis?.column)
        const selectedY = current.yAxis?.filter(
            (axis) => axis.column !== selectedX?.column && axes.some((available) => available?.column === axis.column)
        )
        if (selectedX && selectedY?.length) {
            return {
                ...current,
                ...generated,
                xAxis: {
                    ...selectedX,
                    ...current.xAxis,
                    settings: mergeBIMeasureSettings(current.xAxis.settings, selectedX.settings),
                },
                xAxisLabel: mergeBIAxisLabel(
                    current.xAxisLabel,
                    getBIChartColumnLabel(previousDefaults, selectedX.column),
                    getBIChartColumnLabel(generated, selectedX.column)
                ),
                yAxis: selectedY.map((axis) => ({
                    ...axis,
                    settings: mergeBIMeasureSettings(
                        axis.settings,
                        axes.find((available) => available?.column === axis.column)?.settings
                    ),
                })),
                leftYAxisSettings: {
                    ...generated.leftYAxisSettings,
                    ...current.leftYAxisSettings,
                    label: mergeBIAxisLabel(
                        current.leftYAxisSettings?.label,
                        selectedY.length === 1
                            ? getBIChartColumnLabel(previousDefaults, selectedY[0].column)
                            : previousDefaults?.leftYAxisSettings?.label,
                        selectedY.length === 1
                            ? getBIChartColumnLabel(generated, selectedY[0].column)
                            : generated.leftYAxisSettings?.label
                    ),
                },
            }
        }
    }
    return {
        ...current,
        ...generated,
        xAxisLabel:
            current?.xAxis?.column === generated.xAxis?.column && current?.xAxisLabel !== previousDefaults?.xAxisLabel
                ? (current?.xAxisLabel ?? generated.xAxisLabel)
                : generated.xAxisLabel,
        leftYAxisSettings: {
            ...generated.leftYAxisSettings,
            ...current?.leftYAxisSettings,
            label:
                current?.leftYAxisSettings?.label !== previousDefaults?.leftYAxisSettings?.label
                    ? (current?.leftYAxisSettings?.label ?? generated.leftYAxisSettings?.label)
                    : generated.leftYAxisSettings?.label,
        },
        xAxis: generated.xAxis
            ? {
                  ...(current?.xAxis?.column === generated.xAxis.column ? current.xAxis : {}),
                  ...generated.xAxis,
              }
            : current?.xAxis,
        yAxis:
            generated.yAxis?.map((axis) => {
                const saved = current?.yAxis?.find((savedAxis) => savedAxis.column === axis.column)
                return {
                    ...saved,
                    ...axis,
                    settings: mergeBIMeasureSettings(saved?.settings, axis.settings),
                }
            }) ?? current?.yAxis,
        boxPlot: current?.boxPlot || generated.boxPlot ? { ...generated.boxPlot, ...current?.boxPlot } : undefined,
        heatmap: current?.heatmap || generated.heatmap ? { ...current?.heatmap, ...generated.heatmap } : undefined,
    }
}

export const BI_FIELD_DRAG_MIME_TYPE = 'application/x-posthog-bi-field'

export const DEFAULT_BI_CONFIG: BIConfig = {
    source: null,
    chartType: ChartDisplayType.Auto,
    rows: [],
    columns: [],
    values: [],
    filters: [],
    limit: 50000,
    sort: null,
}

export function normalizeBIConfig(config: BIConfig): BIConfig {
    let normalized = normalizeBIDates(config)
    if (normalized.panes) {
        const fields = getBIPaneFields(normalized).map((field) => field.id)
        normalized = {
            ...normalized,
            panes: fields.length && !normalized.compareFilter?.compare ? { ...normalized.panes, fields } : undefined,
        }
    }
    if (
        normalized.colorBy &&
        ((normalized.chartType !== ChartDisplayType.ScatterPlot && getBIChartFields(normalized).length !== 2) ||
            !getBIChartFields(normalized).some((field) => field.id === normalized.colorBy))
    ) {
        normalized = { ...normalized, colorBy: undefined }
    }
    if (normalized.comparisonPeriod) {
        normalized = { ...normalized, compareFilter: { ...normalized.compareFilter, compare: false } }
    }
    if (normalized.compareFilter?.compare && getBIComparisonDisabledReason(normalized)) {
        normalized = { ...normalized, compareFilter: { compare: false } }
    }
    const sort = normalized.sort
    if (sort && !getBISortOptions(normalized).some((option) => option.key === sort.key)) {
        normalized = { ...normalized, sort: null }
    }
    if (
        normalized.topN &&
        (![...normalized.rows, ...normalized.columns].some((field) => field.id === normalized.topN?.fieldId) ||
            normalized.topN.measureIndex >= Math.max(1, normalized.values.length))
    ) {
        normalized = { ...normalized, topN: undefined }
    }

    if (normalized.rowFilterGroup) {
        normalized = {
            ...normalized,
            rowFilterGroup: normalizeBIConditionGroup(
                normalized.rowFilterGroup,
                normalized.filters.map((filter) => filter.field.id)
            ),
        }
    }
    if (normalized.resultFilterGroup) {
        normalized = {
            ...normalized,
            resultFilterGroup: normalizeBIConditionGroup(
                normalized.resultFilterGroup,
                (normalized.resultFilters ?? []).map((filter) => filter.id)
            ),
        }
    }
    return normalized
}

const BI_AGGREGATIONS = new Set<BIAggregation>([
    'count',
    'count_distinct',
    'sum',
    'average',
    'minimum',
    'maximum',
    'custom',
])
const BI_FILTER_OPERATORS = new Set<BIFilterOperator>([
    'in',
    'not_in',
    'between',
    'equals',
    'not_equals',
    'contains',
    'greater_than',
    'less_than',
    'last_7_days',
    'is_set',
    'is_not_set',
    'custom',
])
const BI_DATE_BUCKETS = new Set<BIDateBucket>(['minute', 'hour', 'day', 'week', 'month', 'quarter', 'year'])

const DATE_BUCKET_FUNCTIONS: Record<BIDateBucket, string> = {
    minute: 'toStartOfMinute',
    hour: 'toStartOfHour',
    day: 'toStartOfDay',
    week: 'toStartOfWeek',
    month: 'toStartOfMonth',
    quarter: 'toStartOfQuarter',
    year: 'toStartOfYear',
}

const DEFAULT_DATE_FIELD_BY_TABLE: Record<string, string> = {
    events: 'timestamp',
    sessions: '$start_timestamp',
    heatmaps: 'timestamp',
    session_replay_events: 'start_time',
    raw_session_replay_events: 'min_first_timestamp',
}

const NUMERIC_FIELD_TYPES = new Set<DatabaseSerializedFieldType>(['integer', 'float', 'decimal'])

export function isNumericBIField(field: BIField): boolean {
    return NUMERIC_FIELD_TYPES.has(field.type)
}

export function isNumericBIResultField(field: BIField): boolean {
    return isNumericBIField(field) || !!field.datePart
}

export function isDateTimeBIField(field: BIField): boolean {
    return !field.datePart && (field.type === 'date' || field.type === 'datetime')
}

export function isBIFieldCompatible(source: BIDataSource | null, field: BIField): boolean {
    return (
        !source ||
        (source.table === field.source.table && (source.connectionId ?? null) === (field.source.connectionId ?? null))
    )
}

export function defaultAggregationForField(field: BIField): BIAggregation {
    if (isIdentifierBIField(field)) {
        return 'count'
    }

    return isNumericBIField(field) ? 'sum' : 'count_distinct'
}

const IDENTIFIER_FIELD_NAME_REGEX = /(^|_)(id|uuid)$/i

function isIdentifierBIField(field: BIField): boolean {
    return IDENTIFIER_FIELD_NAME_REGEX.test(
        field.name
            .split('.')
            .pop()!
            .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    )
}

export function isBIMeasureField(field: BIField): boolean {
    if (field.localDefinition?.kind === 'expression') {
        return field.localDefinition.aggregate
    }
    return !field.localDefinition && (isNumericBIField(field) || isIdentifierBIField(field))
}

export const BI_SHELF_PILL_DRAG_MIME_TYPE = 'application/x-posthog-bi-shelf-pill'

export interface BIShelfPillDragData {
    shelf: BIShelf
    index: number
    dragSessionId: string
}

export function parseBIShelfPillDragData(serialized: string): BIShelfPillDragData | null {
    try {
        const candidate = JSON.parse(serialized) as Partial<BIShelfPillDragData>
        if (
            ['rows', 'columns', 'values', 'filters'].includes(candidate.shelf as string) &&
            typeof candidate.index === 'number' &&
            Number.isInteger(candidate.index) &&
            candidate.index >= 0 &&
            typeof candidate.dragSessionId === 'string'
        ) {
            return { shelf: candidate.shelf as BIShelf, index: candidate.index, dragSessionId: candidate.dragSessionId }
        }
    } catch {
        return null
    }
    return null
}

/**
 * Where a field dropped from the data pane lands. Measures dropped on rows or columns are aggregated
 * rather than grouped, and exact timestamps are bucketed by day so grouping stays readable.
 */
export function getBIDropTarget(field: BIField, shelf: BIShelf): { field: BIField; shelf: BIShelf } {
    if ((shelf === 'rows' || shelf === 'columns') && isBIMeasureField(field)) {
        return { field, shelf: 'values' }
    }
    if ((shelf === 'rows' || shelf === 'columns') && isDateTimeBIField(field) && !field.dateBucket) {
        return { field: { ...field, dateBucket: 'day' }, shelf }
    }
    return { field, shelf }
}

const DATA_PANE_FIELD_TYPES = new Set<DatabaseSerializedFieldType>([
    'integer',
    'float',
    'decimal',
    'string',
    'datetime',
    'date',
    'boolean',
    'array',
    'json',
    'expression',
    'unknown',
])

export interface BIDataPaneFields {
    dimensions: BIField[]
    measures: BIField[]
}

export function getBIDataPaneFields(
    table: Pick<DatabaseSchemaTable, 'fields'> | undefined,
    source: BIDataSource,
    path: string[] = []
): BIDataPaneFields {
    const fields = Object.values(table?.fields ?? {})
        .filter((field) => DATA_PANE_FIELD_TYPES.has(field.type))
        .map((field): BIField => {
            const name = [...path, field.name].join('.')
            const expression = escapeDottedHogQLIdentifier(name)
            return { id: getBIFieldId(source, expression), name, expression, type: field.type, source }
        })
        .sort((first, second) => first.name.localeCompare(second.name))

    return {
        dimensions: fields.filter((field) => !isBIMeasureField(field)),
        measures: fields.filter(isBIMeasureField),
    }
}

export interface BIChartFit {
    fits: boolean
    requirement: string
}

export function getBIAutoChartType(config: BIConfig): ChartDisplayType {
    const dimensions = getBIChartFields({ ...config, chartType: ChartDisplayType.Auto })
    if (dimensions.length > 2) {
        return ChartDisplayType.ActionsTable
    }
    if (dimensions.some(isDateTimeBIField)) {
        return ChartDisplayType.ActionsLineGraph
    }
    if (dimensions.length) {
        return config.values.length && config.values.every((value) => value.shelf === 'columns')
            ? ChartDisplayType.ActionsBarValue
            : ChartDisplayType.ActionsBar
    }
    return config.values.length <= 1 ? ChartDisplayType.BoldNumber : ChartDisplayType.ActionsTable
}

/** Describes the chart types panel: which chart types suit the fields on the shelves. */
export function getBIChartFit(config: BIConfig, chartType: ChartDisplayType): BIChartFit {
    const rowCount = config.rows.length
    const columnCount = config.columns.length
    const chartFields = getBIChartFields({ ...config, chartType })
    const dimensionCount = chartFields.length
    const hasDateDimension = chartFields.some(isDateTimeBIField)
    const numericColumnCount =
        [...config.rows, ...config.columns].filter(isNumericBIResultField).length + Math.max(1, config.values.length)

    switch (chartType) {
        case ChartDisplayType.Auto:
            return {
                fits: true,
                requirement:
                    'Uses lines for dates, bars for one or two categorical dimensions, and a number for a single total',
            }
        case ChartDisplayType.ActionsTable:
            return { fits: true, requirement: 'any combination of fields' }
        case ChartDisplayType.ActionsProportionBar:
            return { fits: numericColumnCount >= 1, requirement: 'at least 1 numeric column' }
        case ChartDisplayType.ScatterPlot:
            return { fits: numericColumnCount >= 2, requirement: 'at least 2 numeric columns, one for each axis' }
        case ChartDisplayType.BoxPlot:
            return { fits: numericColumnCount >= 6, requirement: '6 numeric summary columns' }
        case ChartDisplayType.ActionsLineGraph:
        case ChartDisplayType.ActionsAreaGraph:
            return {
                fits: hasDateDimension && (dimensionCount <= 2 || !!config.compareFilter?.compare),
                requirement: config.compareFilter?.compare
                    ? '1 date, any breakdown dimensions, and measures'
                    : '1 date, up to 1 more dimension, and any measures',
            }
        case ChartDisplayType.ActionsBar:
        case ChartDisplayType.ActionsBarValue:
        case ChartDisplayType.ActionsStackedBar:
            return {
                fits: dimensionCount >= 1 && (dimensionCount <= 2 || !!config.compareFilter?.compare),
                requirement: config.compareFilter?.compare
                    ? 'Any dimensions and measures'
                    : '1 or 2 dimensions, and any measures',
            }
        case ChartDisplayType.ActionsPie:
        case ChartDisplayType.ActionsDonut:
            return {
                fits: dimensionCount === 1 && config.values.length <= 1,
                requirement: '1 dimension and up to 1 measure',
            }
        case ChartDisplayType.TwoDimensionalHeatmap:
            return {
                fits: rowCount >= 1 && columnCount >= 1,
                requirement: '1 or more dimensions on rows and on columns, and any measures',
            }
        case ChartDisplayType.BoldNumber:
        case ChartDisplayType.Metric:
            return {
                fits: !!config.compareFilter?.compare || (dimensionCount === 0 && config.values.length <= 1),
                requirement: config.compareFilter?.compare
                    ? 'A comparison card for each dimension and measure'
                    : 'no dimensions and up to 1 measure',
            }
        default:
            return { fits: true, requirement: '' }
    }
}

export function createDefaultDateFilter(source: BIDataSource): BIFilter | null {
    if (source.connectionId) {
        return null
    }

    const expression = DEFAULT_DATE_FIELD_BY_TABLE[source.table]
    if (!expression) {
        return null
    }

    return {
        field: {
            id: `bi-default:${source.table}:${expression}`,
            name: expression,
            expression,
            type: 'datetime',
            source,
        },
        operator: 'last_7_days',
        value: '',
    }
}

export function serializeBIField(field: BIField): string {
    return JSON.stringify(field)
}

function parseBIFieldValue(value: unknown): BIField | null {
    if (!value || typeof value !== 'object') {
        return null
    }

    const candidate = value as Partial<BIField>
    if (
        (candidate.localDefinition !== undefined && !!localFieldError(candidate.localDefinition)) ||
        typeof candidate.id !== 'string' ||
        typeof candidate.name !== 'string' ||
        (candidate.label !== undefined && typeof candidate.label !== 'string') ||
        typeof candidate.expression !== 'string' ||
        typeof candidate.type !== 'string' ||
        (candidate.localFieldId !== undefined && typeof candidate.localFieldId !== 'string') ||
        (candidate.dateBucket !== undefined &&
            (!BI_DATE_BUCKETS.has(candidate.dateBucket) ||
                (candidate.type !== 'date' && candidate.type !== 'datetime'))) ||
        (candidate.datePart !== undefined &&
            (!['month', 'quarter', 'day_of_week'].includes(candidate.datePart) ||
                (candidate.type !== 'date' && candidate.type !== 'datetime') ||
                candidate.dateBucket !== undefined)) ||
        !candidate.source ||
        typeof candidate.source.table !== 'string' ||
        (candidate.source.connectionId !== undefined && typeof candidate.source.connectionId !== 'string')
    ) {
        return null
    }

    return candidate as BIField
}

export function parseBIField(serializedField: string): BIField | null {
    try {
        return parseBIFieldValue(JSON.parse(serializedField))
    } catch {
        return null
    }
}

export function parseBIEditorState(editorViewValue: unknown, configValue: unknown): BIEditorState | null {
    if (editorViewValue !== BIEditorView.SQL && editorViewValue !== BIEditorView.BI) {
        return null
    }

    if (configValue === undefined) {
        return {
            editorView: editorViewValue,
            config: { ...DEFAULT_BI_CONFIG, rows: [], columns: [], values: [], filters: [] },
        }
    }

    let decodedConfig = configValue
    if (typeof configValue === 'string') {
        try {
            decodedConfig = JSON.parse(configValue)
        } catch {
            return null
        }
    }
    if (!decodedConfig || typeof decodedConfig !== 'object') {
        return null
    }

    const candidate = decodedConfig as Partial<BIConfig>
    if (
        candidate.hierarchies != null &&
        (!Array.isArray(candidate.hierarchies) ||
            candidate.hierarchies.some(
                (hierarchy) =>
                    !hierarchy ||
                    typeof hierarchy.id !== 'string' ||
                    typeof hierarchy.name !== 'string' ||
                    !Array.isArray(hierarchy.levels) ||
                    hierarchy.levels.length < 2 ||
                    hierarchy.levels.length > 10 ||
                    hierarchy.levels.some((field) => !parseBIFieldValue(field))
            ))
    ) {
        return null
    }
    if (
        candidate.localFields != null &&
        (!Array.isArray(candidate.localFields) || candidate.localFields.some((field) => !parseBIFieldValue(field)))
    ) {
        return null
    }
    if (
        candidate.memberAliases != null &&
        (!Array.isArray(candidate.memberAliases) ||
            candidate.memberAliases.some(
                (entry) =>
                    !entry ||
                    !parseBIFieldValue(entry.field) ||
                    !Array.isArray(entry.aliases) ||
                    entry.aliases.some(
                        (alias) =>
                            !alias ||
                            (alias.value !== null && typeof alias.value !== 'string') ||
                            typeof alias.label !== 'string' ||
                            !alias.label.trim()
                    ) ||
                    new Set(entry.aliases.map((alias) => alias.value)).size !== entry.aliases.length
            ))
    ) {
        return null
    }
    if (
        candidate.hierarchyDrillPath != null &&
        (!Array.isArray(candidate.hierarchyDrillPath) ||
            candidate.hierarchyDrillPath.some(
                (step) =>
                    !step ||
                    typeof step.hierarchyId !== 'string' ||
                    !parseBIFieldValue(step.previousField) ||
                    !parseBIFieldValue(step.nextField) ||
                    !Array.isArray(step.filterIds) ||
                    step.filterIds.some((id) => typeof id !== 'string')
            ))
    ) {
        return null
    }
    if (candidate.comparisonPeriod != null && candidate.comparisonPeriod !== 'previous') {
        return null
    }
    if (
        (candidate.querySnapshot != null &&
            (candidate.querySnapshot.kind !== NodeKind.HogQLQuery ||
                typeof candidate.querySnapshot.query !== 'string')) ||
        (candidate.catalogMetric != null && typeof candidate.catalogMetric !== 'string')
    ) {
        return null
    }
    if (!isBIAnalysisConfig(candidate)) {
        return null
    }
    const metricContext = candidate.catalogMetricContext
    if (
        metricContext != null &&
        (!candidate.querySnapshot ||
            !candidate.catalogMetric ||
            typeof metricContext.id !== 'string' ||
            (metricContext.status !== 'approved' && metricContext.status !== 'proposed') ||
            typeof metricContext.isDrifted !== 'boolean' ||
            typeof metricContext.unit !== 'string' ||
            (metricContext.owner != null && typeof metricContext.owner !== 'string') ||
            (metricContext.updatedAt != null && typeof metricContext.updatedAt !== 'string'))
    ) {
        return null
    }
    if (
        candidate.compareFilter !== undefined &&
        (!candidate.compareFilter ||
            typeof candidate.compareFilter !== 'object' ||
            (candidate.compareFilter.compare !== undefined && typeof candidate.compareFilter.compare !== 'boolean') ||
            (candidate.compareFilter.compare_to != null && typeof candidate.compareFilter.compare_to !== 'string'))
    ) {
        return null
    }
    if (
        candidate.dateRange !== undefined &&
        (!candidate.dateRange ||
            typeof candidate.dateRange !== 'object' ||
            [candidate.dateRange.date_from, candidate.dateRange.date_to].some(
                (bound) => bound != null && typeof bound !== 'string'
            ) ||
            (candidate.dateRange.explicitDate !== undefined && typeof candidate.dateRange.explicitDate !== 'boolean'))
    ) {
        return null
    }
    if (candidate.dateField !== undefined && candidate.dateField !== null && !parseBIFieldValue(candidate.dateField)) {
        return null
    }
    const source =
        candidate.source === null
            ? null
            : candidate.source &&
                typeof candidate.source.table === 'string' &&
                (candidate.source.connectionId === undefined || typeof candidate.source.connectionId === 'string')
              ? candidate.source
              : undefined
    const rows = Array.isArray(candidate.rows) ? candidate.rows.map(parseBIFieldValue) : null
    const columns = Array.isArray(candidate.columns) ? candidate.columns.map(parseBIFieldValue) : null
    const values = Array.isArray(candidate.values)
        ? candidate.values.map((value): BIValue | null => {
              if (!value || typeof value !== 'object') {
                  return null
              }
              const valueCandidate = value as Partial<BIValue>
              const field = parseBIFieldValue(valueCandidate.field)
              if (
                  !field ||
                  !isBIMeasureSettings(valueCandidate) ||
                  !BI_AGGREGATIONS.has(valueCandidate.aggregation as BIAggregation) ||
                  (valueCandidate.shelf !== undefined && !['rows', 'columns'].includes(valueCandidate.shelf)) ||
                  (valueCandidate.label !== undefined && typeof valueCandidate.label !== 'string') ||
                  (valueCandidate.tableCalculation !== undefined &&
                      !isBITableCalculation(valueCandidate.tableCalculation)) ||
                  (valueCandidate.customExpression !== undefined && typeof valueCandidate.customExpression !== 'string')
              ) {
                  return null
              }
              return {
                  field,
                  aggregation: valueCandidate.aggregation as BIAggregation,
                  customExpression: valueCandidate.customExpression,
                  label: valueCandidate.label,
                  ...(valueCandidate.shelf ? { shelf: valueCandidate.shelf } : {}),
                  ...(valueCandidate.formatting ? { formatting: valueCandidate.formatting } : {}),
                  ...(valueCandidate.display ? { display: valueCandidate.display } : {}),
                  ...(valueCandidate.tableCalculation ? { tableCalculation: valueCandidate.tableCalculation } : {}),
              }
          })
        : null
    const filters = Array.isArray(candidate.filters)
        ? candidate.filters.map((filter): BIFilter | null => {
              if (!filter || typeof filter !== 'object') {
                  return null
              }
              const filterCandidate = filter as Partial<BIFilter>
              const field = parseBIFieldValue(filterCandidate.field)
              if (
                  !field ||
                  !BI_FILTER_OPERATORS.has(filterCandidate.operator as BIFilterOperator) ||
                  typeof filterCandidate.value !== 'string' ||
                  (filterCandidate.label !== undefined && typeof filterCandidate.label !== 'string') ||
                  (filterCandidate.values !== undefined &&
                      (!Array.isArray(filterCandidate.values) ||
                          !filterCandidate.values.every((value) => typeof value === 'string'))) ||
                  (filterCandidate.valueTo !== undefined && typeof filterCandidate.valueTo !== 'string') ||
                  (filterCandidate.enabled !== undefined && typeof filterCandidate.enabled !== 'boolean') ||
                  (filterCandidate.customExpression !== undefined &&
                      typeof filterCandidate.customExpression !== 'string')
              ) {
                  return null
              }
              return {
                  field,
                  label: filterCandidate.label?.trim() || undefined,
                  operator: filterCandidate.operator as BIFilterOperator,
                  value: filterCandidate.value,
                  customExpression: filterCandidate.customExpression,
                  values: filterCandidate.values,
                  valueTo: filterCandidate.valueTo,
                  enabled: filterCandidate.enabled,
              }
          })
        : null
    const sortCandidate = candidate.sort
    // undefined tolerates states persisted before sort existed
    const sort: BISort | null | undefined =
        sortCandidate === undefined || sortCandidate === null
            ? null
            : typeof sortCandidate === 'object' &&
                typeof sortCandidate.key === 'string' &&
                (sortCandidate.direction === 'asc' || sortCandidate.direction === 'desc')
              ? { key: sortCandidate.key, direction: sortCandidate.direction }
              : undefined

    if (
        source === undefined ||
        (candidate.panes != null && !isBIPanes(candidate.panes)) ||
        (candidate.rowFilterGroup !== undefined && !isBIConditionGroup(candidate.rowFilterGroup)) ||
        (candidate.resultFilterGroup !== undefined && !isBIConditionGroup(candidate.resultFilterGroup)) ||
        (candidate.resultFilters !== undefined &&
            (!Array.isArray(candidate.resultFilters) || !candidate.resultFilters.every(isBIResultFilter))) ||
        sort === undefined ||
        !Object.values(ChartDisplayType).includes(candidate.chartType as ChartDisplayType) ||
        !rows ||
        rows.some((field) => !field) ||
        !columns ||
        columns.some((field) => !field) ||
        !values ||
        values.some((value) => !value) ||
        !filters ||
        filters.some((filter) => !filter) ||
        !BI_QUERY_LIMITS.includes(candidate.limit as BIQueryLimit)
    ) {
        return null
    }

    const config: BIConfig = {
        source,
        ...(candidate.panes
            ? {
                  panes: {
                      ...candidate.panes,
                      independentAxes: candidate.panes.independentAxes ?? undefined,
                      referenceLines: candidate.panes.referenceLines ?? undefined,
                  },
              }
            : {}),
        ...(candidate.colorBy === null || typeof candidate.colorBy === 'string' ? { colorBy: candidate.colorBy } : {}),
        ...(candidate.querySnapshot ? { querySnapshot: candidate.querySnapshot } : {}),
        ...(candidate.catalogMetric ? { catalogMetric: candidate.catalogMetric } : {}),
        ...(metricContext
            ? {
                  catalogMetricContext: {
                      ...metricContext,
                      owner: metricContext.owner ?? null,
                      updatedAt: metricContext.updatedAt ?? null,
                  },
              }
            : {}),
        ...(candidate.localFields ? { localFields: candidate.localFields } : {}),
        ...(candidate.hierarchies ? { hierarchies: candidate.hierarchies } : {}),
        ...(candidate.memberAliases ? { memberAliases: candidate.memberAliases } : {}),
        ...(candidate.hierarchyDrillPath ? { hierarchyDrillPath: candidate.hierarchyDrillPath } : {}),
        ...(candidate.comparisonPeriod ? { comparisonPeriod: candidate.comparisonPeriod } : {}),
        ...(candidate.rowFilterGroup ? { rowFilterGroup: candidate.rowFilterGroup } : {}),
        ...(candidate.resultFilterGroup ? { resultFilterGroup: candidate.resultFilterGroup } : {}),
        ...(candidate.resultFilters ? { resultFilters: candidate.resultFilters } : {}),
        ...(candidate.topN ? { topN: candidate.topN } : {}),
        ...(candidate.totals ? { totals: candidate.totals } : {}),
        ...(candidate.pivotInitialState === 'expanded' || candidate.pivotInitialState === 'collapsed'
            ? { pivotInitialState: candidate.pivotInitialState }
            : {}),
        ...(candidate.missingDates ? { missingDates: candidate.missingDates } : {}),
        ...(candidate.compareFilter !== undefined ? { compareFilter: candidate.compareFilter } : {}),
        ...(candidate.dateField !== undefined
            ? { dateField: candidate.dateField === null ? null : parseBIFieldValue(candidate.dateField) }
            : {}),
        ...(candidate.dateRange !== undefined ? { dateRange: candidate.dateRange } : {}),
        chartType: candidate.chartType as ChartDisplayType,
        rows: rows as BIField[],
        columns: columns as BIField[],
        values: values as BIValue[],
        filters: filters as BIFilter[],
        limit: candidate.limit as BIQueryLimit,
        sort,
    }
    const fields = [
        ...config.rows,
        ...config.columns,
        ...config.values.map((value) => value.field),
        ...config.filters.map((filter) => filter.field),
        ...(config.dateField ? [config.dateField] : []),
        ...(config.localFields ?? []),
    ]

    if (fields.length > 0 && (!source || fields.some((field) => !isBIFieldCompatible(source, field)))) {
        return null
    }

    return { editorView: editorViewValue, config: normalizeBIConfig(config) }
}

function sanitizeAlias(value: string): string {
    const alias = value
        .replaceAll(/[^a-zA-Z0-9_]+/g, '_')
        .replaceAll(/^_+|_+$/g, '')
        .toLowerCase()

    return alias || 'value'
}

function dimensionAlias(shelf: 'row' | 'column', field: BIField, index: number): string {
    return `bi_${shelf}_${sanitizeAlias(field.name || field.expression)}${index > 0 ? `_${index + 1}` : ''}`
}

interface BIDimension {
    alias: string
    field: BIField
}

interface BIPivotAxis {
    alias: string
    expression: string
    label: string
}

function aggregationAlias(value: BIValue, index: number): string {
    if (value.aggregation === 'custom' && value.label?.trim()) {
        return `${value.label.trim()}${index > 0 ? `_${index + 1}` : ''}`
    }
    return `${value.aggregation}_${sanitizeAlias(value.field.name)}${index > 0 ? `_${index + 1}` : ''}`
}

const DOTTED_IDENTIFIER_REGEX = /^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*$/

export function fieldExpression(field: BIField): string {
    const expression = field.expression.trim() || field.name
    const escapedExpression = DOTTED_IDENTIFIER_REGEX.test(expression)
        ? escapeDottedHogQLIdentifier(expression)
        : expression

    if (field.datePart) {
        const functions = { month: 'toMonth', quarter: 'toQuarter', day_of_week: 'toDayOfWeek' }
        return `${functions[field.datePart]}(${escapedExpression})`
    }
    return field.dateBucket ? `${DATE_BUCKET_FUNCTIONS[field.dateBucket]}(${escapedExpression})` : escapedExpression
}

function pivotAxis(shelf: 'row' | 'column', dimensions: BIDimension[]): BIPivotAxis | null {
    if (dimensions.length === 0) {
        return null
    }

    return {
        alias: dimensions.length === 1 ? dimensions[0].alias : `bi_${shelf}s`,
        expression:
            dimensions.length === 1
                ? fieldExpression(dimensions[0].field)
                : `toJSONString(tuple(${dimensions.map(({ field }) => fieldExpression(field)).join(', ')}))`,
        label: dimensions.map(({ field }) => field.name || field.expression).join(' / '),
    }
}

function aggregationExpression(value: BIValue): string | null {
    if (value.aggregation === 'custom') {
        return value.customExpression?.trim() || null
    }

    const field = fieldExpression(value.field)

    if (!field) {
        return null
    }

    switch (value.aggregation) {
        case 'count':
            return `count(${field})`
        case 'count_distinct':
            return `count(DISTINCT ${field})`
        case 'sum':
            return `sum(${field})`
        case 'average':
            return `avg(${field})`
        case 'minimum':
            return `min(${field})`
        case 'maximum':
            return `max(${field})`
    }
}

export function getBIFilterValidationError(filter: BIFilter): string | null {
    if (
        filter.enabled === false ||
        !isNumericBIResultField(filter.field) ||
        ['custom', 'contains', 'is_set', 'is_not_set', 'last_7_days'].includes(filter.operator)
    ) {
        return null
    }
    const values =
        filter.operator === 'in' || filter.operator === 'not_in'
            ? (filter.values ?? [])
            : filter.operator !== 'between' && filter.values
              ? filter.values.slice(0, 1)
              : [filter.value, ...(filter.operator === 'between' ? [filter.valueTo ?? ''] : [])].filter(
                    (value) => value.trim() !== ''
                )
    return values.some(
        (value) =>
            !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(value.trim()) || !Number.isFinite(Number(value))
    )
        ? 'Enter a valid number for each filter value.'
        : null
}

export function getBIFilterSummary(filter: BIFilter): string {
    const dateFormat =
        filter.field.type === 'datetime' && filter.value.slice(0, 10) === filter.valueTo?.slice(0, 10)
            ? 'MMM D, HH:mm'
            : filter.value.slice(0, 4) !== filter.valueTo?.slice(0, 4)
              ? 'MMM D, YYYY'
              : 'MMM D'
    const formatValue = (value: string): string =>
        isDateTimeBIField(filter.field) && dayjs(value).isValid() ? dayjs(value).format(dateFormat) : value
    switch (filter.operator) {
        case 'in':
        case 'not_in': {
            const values = filter.values ?? []
            const selection = values.length === 1 ? values[0] || '(empty string)' : `${values.length} values`
            return values.length ? `${filter.operator === 'not_in' ? 'Except ' : ''}${selection}` : 'All values'
        }
        case 'between':
            return filter.value && filter.valueTo
                ? `${formatValue(filter.value)} to ${formatValue(filter.valueTo)}`
                : filter.value
                  ? `From ${formatValue(filter.value)}`
                  : filter.valueTo
                    ? `Up to ${formatValue(filter.valueTo)}`
                    : 'All values'
        case 'is_set':
            return 'Has a value'
        case 'is_not_set':
            return 'Has no value'
        case 'last_7_days':
            return 'Last 7 days'
        case 'custom':
            return filter.customExpression?.trim() || 'Add SQL condition'
        default: {
            const prefix = {
                equals: '',
                not_equals: 'Not ',
                contains: 'Contains ',
                greater_than: '> ',
                less_than: '< ',
            }[filter.operator]
            return filter.value
                ? `${prefix}${filter.value}`
                : ['equals', 'not_equals'].includes(filter.operator) && filter.values?.includes('')
                  ? `${prefix}(empty string)`
                  : 'All values'
        }
    }
}

function filterExpression(filter: BIFilter): string | null {
    if (filter.enabled === false) {
        return null
    }
    const field = fieldExpression(filter.field)

    if (filter.operator === 'custom') {
        return filter.customExpression?.trim() || null
    }

    if (filter.operator === 'is_set') {
        return `${field} IS NOT NULL`
    }
    if (filter.operator === 'is_not_set') {
        return `${field} IS NULL`
    }
    if (filter.operator === 'last_7_days') {
        return `(${field} >= now() - INTERVAL 7 DAY AND ${field} < now())`
    }
    // Strip leading zeroes so decimal input cannot become an octal HogQL literal.
    const literal = (value: string): string =>
        isNumericBIResultField(filter.field) ? value.trim().replace(/^([+-]?)0+(?=\d)/, '$1') : escapeHogQLString(value)
    if (filter.operator === 'in' || filter.operator === 'not_in') {
        const values = filter.values ?? []
        return values.length
            ? `${field} ${filter.operator === 'in' ? 'IN' : 'NOT IN'} (${values.map(literal).join(', ')})`
            : null
    }
    if (filter.operator === 'between') {
        const bounds = [
            filter.value.trim() ? `${field} >= ${literal(filter.value)}` : null,
            filter.valueTo?.trim() ? `${field} <= ${literal(filter.valueTo)}` : null,
        ].filter(Boolean)
        return bounds.length ? `(${bounds.join(' AND ')})` : null
    }
    if (
        !filter.value.trim() &&
        !(['equals', 'not_equals'].includes(filter.operator) && filter.values?.includes(filter.value))
    ) {
        return null
    }

    const value = literal(filter.value)

    switch (filter.operator) {
        case 'equals':
            return `${field} = ${value}`
        case 'not_equals':
            return `${field} != ${value}`
        case 'contains':
            return `lower(${field}) LIKE lower(${escapeHogQLString(`%${filter.value}%`)})`
        case 'greater_than':
            return `${field} > ${value}`
        case 'less_than':
            return `${field} < ${value}`
    }
}

export function isBIFilterActive(filter: BIFilter): boolean {
    return !!filterExpression(filter)
}

export function buildBIRowFilterExpressions(config: BIConfig, excludedIndex?: number): string[] {
    const filters = config.filters.filter(
        (filter, index) =>
            index !== excludedIndex &&
            (filter.field.expression.trim() || filter.field.name.trim() || filter.operator === 'custom')
    )
    if (!config.rowFilterGroup) {
        return filters.map(filterExpression).filter((expression): expression is string => !!expression)
    }
    const group = normalizeBIConditionGroup(
        config.rowFilterGroup,
        filters.map((filter) => filter.field.id)
    )
    const expression = buildBIConditionExpression(
        group,
        new Map(filters.map((filter) => [filter.field.id, filterExpression(filter)]))
    )
    return expression ? [expression] : []
}

export function resultAsRowFilter(config: BIConfig, filter: BIResultFilter): BIFilter | null {
    const value = config.values[filter.measureIndex]
    const alias = config.values.length
        ? computeBIQueryParts(config).configuredValues.find((part) => part.value === value)?.alias
        : filter.measureIndex === 0
          ? 'count'
          : undefined
    if (!alias || !config.source) {
        return null
    }
    return {
        field: {
            id: filter.id,
            name: alias,
            expression: escapeRawPropertyAsHogQLIdentifier(alias),
            type: 'float',
            source: config.source,
        },
        operator:
            filter.operator === 'greater_than_or_equal' || filter.operator === 'less_than_or_equal'
                ? 'between'
                : filter.operator,
        value: filter.operator === 'less_than_or_equal' ? '' : filter.value,
        valueTo:
            filter.operator === 'less_than_or_equal'
                ? filter.value
                : filter.operator === 'greater_than_or_equal'
                  ? ''
                  : filter.valueTo,
        enabled: filter.enabled,
    }
}

export function getBIResultFilterValidationError(config: BIConfig, filter: BIResultFilter): string | null {
    if (filter.enabled === false) {
        return null
    }
    const row = resultAsRowFilter(config, filter)
    return row ? getBIFilterValidationError(row) : 'Select a valid measure for this result filter.'
}

function buildBIResultFilterExpression(config: BIConfig): string | null {
    const filters = config.resultFilters ?? []
    const group = normalizeBIConditionGroup(
        config.resultFilterGroup,
        filters.map((filter) => filter.id)
    )
    return buildBIConditionExpression(
        group,
        new Map(
            filters.map((filter) => {
                const row = resultAsRowFilter(config, filter)
                return [filter.id, row ? filterExpression(row) : null]
            })
        )
    )
}

export function buildBIFilterOptionsQuery(config: BIConfig, index: number): HogQLQuery | null {
    config = normalizeBIConfig(config)
    const filter = config.filters[index]
    if (
        !config.source ||
        !filter?.field.expression.trim() ||
        config.filters.some((other, otherIndex) => otherIndex !== index && getBIFilterValidationError(other))
    ) {
        return null
    }
    const expression = fieldExpression(filter.field)
    const conditions = buildBIRowFilterExpressions(config, index)
    return {
        kind: NodeKind.HogQLQuery,
        connectionId: config.source.connectionId,
        filters: getBIQueryFilters(config),
        query: `SELECT DISTINCT toString(${expression}) AS value\nFROM ${escapePropertyAsHogQLIdentifier(config.source.table)}\nWHERE ${[getBIFiltersPlaceholder(config), `${expression} IS NOT NULL`, ...conditions].map((condition) => `(${condition})`).join(' AND ')}`,
    }
}

interface BIConfiguredValue {
    value: BIValue
    expression: string
    alias: string
}

interface BIQueryParts {
    rowDimensions: BIDimension[]
    columnDimensions: BIDimension[]
    configuredValues: BIConfiguredValue[]
}

function computeBIQueryParts(config: BIConfig): BIQueryParts {
    const rowDimensions = config.rows
        .map((field, index) => ({ alias: dimensionAlias('row', field, index), field }))
        .filter(({ field }) => field.expression.trim() || field.name.trim())
    const columnDimensions = config.columns
        .map((field, index) => ({ alias: dimensionAlias('column', field, index), field }))
        .filter(({ field }) => field.expression.trim() || field.name.trim())
    const configuredValues = config.values
        .map((value) => ({ value, expression: aggregationExpression(value), alias: '' }))
        .filter((configuredValue): configuredValue is BIConfiguredValue => !!configuredValue.expression)

    const expressions = [
        ...rowDimensions.map(({ field }) => fieldExpression(field)),
        ...columnDimensions.map(({ field }) => fieldExpression(field)),
        ...configuredValues.map(({ expression }) => expression),
        ...config.filters.map((filter) => filter.customExpression || fieldExpression(filter.field)),
        ...(config.dateField ? [fieldExpression(config.dateField)] : []),
    ]
    const usedAliases = new Set([
        'bi_rows',
        'bi_columns',
        'bi_comparison',
        'bi_period',
        'bi_grouping',
        'bi_rank',
        ...[...rowDimensions, ...columnDimensions].map((_, index) => `bi_grouping_${index}`),
    ])
    for (const dimension of [...rowDimensions, ...columnDimensions]) {
        const preferred = dimension.alias
        let suffix = 2
        while (
            usedAliases.has(dimension.alias) ||
            expressions.some((expression) => expression.includes(dimension.alias))
        ) {
            dimension.alias = `${preferred}_${suffix++}`
        }
        usedAliases.add(dimension.alias)
    }
    const reservedAliases = new Set(configuredValues.map(({ value }, index) => aggregationAlias(value, index)))
    configuredValues.forEach((configuredValue, index) => {
        const preferred = aggregationAlias(configuredValue.value, index)
        let alias = preferred
        let suffix = 2
        // Avoid shadowing identifiers even inside authored formulas and SQL filters.
        while (
            usedAliases.has(alias) ||
            expressions.some(
                (expression) =>
                    expression.includes(alias) || expression.includes(escapeRawPropertyAsHogQLIdentifier(alias))
            )
        ) {
            do {
                alias = `${preferred}_${suffix++}`
            } while (reservedAliases.has(alias))
        }
        configuredValue.alias = alias
        usedAliases.add(alias)
    })

    return { rowDimensions, columnDimensions, configuredValues }
}

function needsGeneratedDimensionAliases(dimensions: BIDimension[], hasMeasures: boolean): boolean {
    const expressions = dimensions.map(({ field }) => fieldExpression(field))
    return (
        new Set(expressions).size !== expressions.length ||
        (!hasMeasures && expressions.includes('count')) ||
        expressions.some((expression) => expression.includes('%') || /^(true|false|null|team_id)$/i.test(expression))
    )
}

export function getBIResultDimensions(config: BIConfig): { field: BIField; column: string; position?: number }[] {
    const { rowDimensions, columnDimensions } = computeBIQueryParts(config)
    const dimensions = [...rowDimensions, ...columnDimensions]
    if (isBIPivotTable(config)) {
        return [rowDimensions, columnDimensions].flatMap((side, index) =>
            side.map(({ field, alias }, position) => ({
                field,
                column: side.length === 1 ? alias : index === 0 ? 'bi_rows' : 'bi_columns',
                position: side.length > 1 ? position : undefined,
            }))
        )
    }
    const aliased =
        needsGeneratedDimensionAliases(dimensions, config.values.length > 0) ||
        hasBIAnalysis(config) ||
        config.compareFilter?.compare ||
        (dimensions.length === 2 &&
            [
                ChartDisplayType.Auto,
                ChartDisplayType.ActionsBar,
                ChartDisplayType.ActionsBarValue,
                ChartDisplayType.ActionsStackedBar,
                ChartDisplayType.ActionsLineGraph,
                ChartDisplayType.ActionsAreaGraph,
            ].includes(config.chartType))
    return dimensions.map(({ field, alias }) => ({ field, column: aliased ? alias : fieldExpression(field) }))
}

export function getBIResultMeasureColumns(config: BIConfig): { column: string; value?: BIValue }[] {
    const { configuredValues } = computeBIQueryParts(config)
    return configuredValues.length
        ? configuredValues.map(({ alias, value }) => ({ column: alias, value }))
        : [{ column: 'count' }]
}

export function buildBIRowsQuery(config: BIConfig, previous = false, limit = 1000): HogQLQuery | null {
    if (!config.source || config.filters.some(getBIFilterValidationError)) {
        return null
    }
    const placeholder = getBIFiltersPlaceholder(config)
    const conditions = [
        previous ? placeholder.replace('{filters', '{filters.previous') : placeholder,
        ...buildBIRowFilterExpressions(config),
    ]
    return {
        kind: NodeKind.HogQLQuery,
        connectionId: config.source.connectionId,
        filters: getBIQueryFilters(config),
        query: `SELECT * FROM ${escapePropertyAsHogQLIdentifier(config.source.table)} WHERE ${conditions.map((condition) => `(${condition})`).join(' AND ')} LIMIT ${limit}`,
    }
}

export function buildBITopMembership(config: BIConfig): string | null {
    const { rowDimensions, columnDimensions, configuredValues } = computeBIQueryParts(config)
    const dimension = [...rowDimensions, ...columnDimensions].find(({ field }) => field.id === config.topN?.fieldId)
    if (!dimension || !config.topN || !config.source) {
        return null
    }
    const expression = fieldExpression(dimension.field)
    const measure = config.values.length
        ? configuredValues.find(({ value }) => value === config.values[config.topN!.measureIndex])?.expression
        : 'count(*)'
    if (!measure) {
        return null
    }
    const conditions = [getBIFiltersPlaceholder(config), ...buildBIRowFilterExpressions(config)]
    const top = `SELECT ${expression} AS bi_key FROM ${escapePropertyAsHogQLIdentifier(config.source.table)} WHERE ${conditions.map((condition) => `(${condition})`).join(' AND ')} GROUP BY bi_key ORDER BY ${measure} DESC, bi_key ASC LIMIT ${config.topN.count}`
    return `((${expression} IS NOT NULL AND ${expression} IN (SELECT bi_key FROM (${top}) WHERE bi_key IS NOT NULL)) OR (${expression} IS NULL AND (SELECT count(*) FROM (${top}) WHERE bi_key IS NULL) > 0))`
}

const SORT_AGGREGATION_LABELS: Record<Exclude<BIAggregation, 'custom'>, string> = {
    count: 'Count',
    count_distinct: 'Count distinct',
    sum: 'Sum',
    average: 'Average',
    minimum: 'Minimum',
    maximum: 'Maximum',
}

function sortValueLabel(value: BIValue): string {
    if (value.aggregation === 'custom') {
        return value.label?.trim() || value.customExpression?.trim() || 'Custom value'
    }

    return `${SORT_AGGREGATION_LABELS[value.aggregation]} of ${value.field.name || value.field.expression}`
}

export function getBISortOptions(config: BIConfig): BISortOption[] {
    if (!config.source) {
        return []
    }

    const { rowDimensions, columnDimensions, configuredValues } = computeBIQueryParts(config)
    // Without dimensions the query returns a single aggregate row, so there is nothing to sort
    if (rowDimensions.length === 0 && columnDimensions.length === 0) {
        return []
    }

    // The same field can back several value entries with different aggregations, so value keys
    // carry an occurrence suffix; the first occurrence keeps the unsuffixed key persisted states use
    const valueOccurrences = new Map<string, number>()
    const options: BISortOption[] = [
        ...rowDimensions.map(({ field }) => ({
            key: `rows:${field.id}`,
            label: field.name || field.expression,
            expression: fieldExpression(field),
        })),
        ...columnDimensions.map(({ field }) => ({
            key: `columns:${field.id}`,
            label: field.name || field.expression,
            expression: fieldExpression(field),
        })),
        ...(configuredValues.length > 0
            ? configuredValues.map(({ value, alias }) => {
                  const occurrence = valueOccurrences.get(value.field.id) ?? 0
                  valueOccurrences.set(value.field.id, occurrence + 1)
                  return {
                      key: occurrence === 0 ? `values:${value.field.id}` : `values:${value.field.id}:${occurrence + 1}`,
                      label: sortValueLabel(value),
                      expression: escapeRawPropertyAsHogQLIdentifier(alias),
                  }
              })
            : [{ key: 'values:count', label: 'Count', expression: 'count' }]),
    ]

    const seenKeys = new Set<string>()
    return options.filter((option) => {
        if (seenKeys.has(option.key)) {
            return false
        }
        seenKeys.add(option.key)
        return true
    })
}

/** The sort option key for the value at `index`, matching the keys `getBISortOptions` returns. */
export function getBIValueSortKey(config: BIConfig, index: number): string | null {
    const value = config.values[index]
    if (!value || !aggregationExpression(value)) {
        return null
    }
    const occurrence = config.values
        .slice(0, index)
        .filter((previous) => previous.field.id === value.field.id && !!aggregationExpression(previous)).length
    return occurrence === 0 ? `values:${value.field.id}` : `values:${value.field.id}:${occurrence + 1}`
}

const PILL_AGGREGATION_PREFIXES: Record<Exclude<BIAggregation, 'custom'>, string> = {
    count: 'COUNT',
    count_distinct: 'COUNTD',
    sum: 'SUM',
    average: 'AVG',
    minimum: 'MIN',
    maximum: 'MAX',
}

export function getBIFieldPillLabel(field: BIField): string {
    if (field.label?.trim()) {
        return field.label.trim()
    }
    const name = field.name || field.expression.trim()
    if (!name) {
        return 'New calculation'
    }
    if (field.datePart) {
        const labels = { month: 'Month of year', quarter: 'Quarter of year', day_of_week: 'Day of week' }
        return `${labels[field.datePart]}(${name})`
    }
    return field.dateBucket ? `${field.dateBucket.toUpperCase()}(${name})` : name
}

export function getBIValuePillLabel(value: BIValue): string {
    if (value.display?.label?.trim()) {
        return value.display.label.trim()
    }
    if (value.tableCalculation) {
        return `${BI_TABLE_CALCULATIONS.find((option) => option.value === value.tableCalculation?.type)?.label} · ${getBIValuePillLabel({ ...value, tableCalculation: undefined })}`
    }
    if (value.aggregation === 'custom') {
        return value.label?.trim() || value.customExpression?.trim() || 'New calculation'
    }
    return `${PILL_AGGREGATION_PREFIXES[value.aggregation]}(${getBIFieldPillLabel(value.field)})`
}

function buildOrderByExpression(
    config: BIConfig,
    dimensions: BIDimension[],
    configuredValues: BIConfiguredValue[]
): string | null {
    if (dimensions.length === 0) {
        return null
    }

    const sort = config.sort
    const selectedOption = sort ? getBISortOptions(config).find((option) => option.key === sort.key) : undefined
    if (sort && selectedOption) {
        return `${selectedOption.expression} ${sort.direction === 'asc' ? 'ASC' : 'DESC'}`
    }

    // Date dimensions follow chronological order; other dimensions keep the largest values first.
    const dateDimension = dimensions.find(({ field }) => isDateTimeBIField(field))
    if (dateDimension) {
        return `${fieldExpression(dateDimension.field)} ASC`
    }

    const firstValueAlias =
        configuredValues.length > 0 ? escapeRawPropertyAsHogQLIdentifier(configuredValues[0].alias) : 'count'
    return `${firstValueAlias} DESC`
}

export function buildBIQuery(config: BIConfig, probeForMoreRows = false): BIQueryBuildResult | null {
    if (config.querySnapshot) {
        return {
            query: config.querySnapshot.query,
            node: { kind: NodeKind.DataVisualizationNode, source: config.querySnapshot, display: config.chartType },
        }
    }
    config = normalizeBIConfig(config)
    if (
        !config.source ||
        config.filters.some(getBIFilterValidationError) ||
        config.resultFilters?.some((filter) => getBIResultFilterValidationError(config, filter))
    ) {
        return null
    }

    const { rowDimensions, columnDimensions, configuredValues } = computeBIQueryParts(config)
    const dimensions = [...rowDimensions, ...columnDimensions]
    const generatedDimensionAliases = needsGeneratedDimensionAliases(dimensions, configuredValues.length > 0)
    const comparing = !!config.compareFilter?.compare
    const dimensionExpressions = dimensions.map(({ field }) => fieldExpression(field))
    const isPivotTable = isBIPivotTable(config)
    const hasSeriesBreakdown =
        dimensions.length === 2 &&
        [
            ChartDisplayType.Auto,
            ChartDisplayType.ActionsBar,
            ChartDisplayType.ActionsBarValue,
            ChartDisplayType.ActionsStackedBar,
            ChartDisplayType.ActionsLineGraph,
            ChartDisplayType.ActionsAreaGraph,
        ].includes(config.chartType)
    const pivotRowAxis = isPivotTable ? pivotAxis('row', rowDimensions) : null
    const pivotColumnAxis = isPivotTable ? pivotAxis('column', columnDimensions) : null
    const dimensionSelectExpressions = isPivotTable
        ? [pivotRowAxis, pivotColumnAxis]
              .filter((axis): axis is BIPivotAxis => axis !== null)
              .map(({ alias, expression }) => `${expression} AS ${alias}`)
        : dimensions.map(({ field, alias }) =>
              hasSeriesBreakdown || comparing || hasBIAnalysis(config) || generatedDimensionAliases
                  ? `${fieldExpression(field)} AS ${alias}`
                  : `${fieldExpression(field)} AS ${escapeRawPropertyAsHogQLIdentifier(fieldExpression(field))}`
          )
    const valueExpressions =
        configuredValues.length > 0
            ? configuredValues.map(
                  ({ expression, alias }) => `${expression} AS ${escapeRawPropertyAsHogQLIdentifier(alias)}`
              )
            : ['count(*) AS count']
    const selectExpressions = [...dimensionSelectExpressions, ...valueExpressions]
    const filters = buildBIRowFilterExpressions(config)
    const queryParts = [
        `SELECT\n    ${selectExpressions.join(',\n    ')}`,
        `FROM ${escapePropertyAsHogQLIdentifier(config.source.table)}`,
    ]

    queryParts.push(
        `WHERE\n    ${[getBIFiltersPlaceholder(config), ...filters.map((filter) => `(${filter})`)].join('\n    AND ')}`
    )
    if (dimensionExpressions.length > 0) {
        const grouping = generatedDimensionAliases ? dimensions.map(({ alias }) => alias) : dimensionExpressions
        queryParts.push(`GROUP BY\n    ${grouping.join(',\n    ')}`)
    }

    const orderByExpression = buildOrderByExpression(config, dimensions, configuredValues)
    if (orderByExpression) {
        queryParts.push(`ORDER BY\n    ${orderByExpression}`)
    }

    const resultLimit = normalizeBIConfig(config).limit + (probeForMoreRows ? 1 : 0)
    queryParts.push(`LIMIT ${resultLimit}`)

    let query = queryParts.join('\n')

    const chartFieldIds = new Set(getBIChartFields(config).map((field) => field.id))
    const chartDimensions = [...columnDimensions, ...rowDimensions].filter(({ field }) => chartFieldIds.has(field.id))
    const colorDimension = chartDimensions.find(({ field }) => field.id === config.colorBy)
    const axisDimensions = chartDimensions.filter((dimension) => dimension !== colorDimension)
    const xDimension = axisDimensions.find(({ field }) => isDateTimeBIField(field)) ?? axisDimensions[0]
    const breakdownDimension = colorDimension ?? chartDimensions.find((dimension) => dimension !== xDimension)
    let seriesSettings: ChartSettings | undefined =
        hasSeriesBreakdown && xDimension && breakdownDimension
            ? {
                  xAxis: { column: xDimension.alias },
                  xAxisLabel: getBIFieldPillLabel(xDimension.field),
                  yAxis:
                      configuredValues.length > 0
                          ? configuredValues.map(({ alias }) => ({ column: alias }))
                          : [{ column: 'count' }],
                  seriesBreakdownColumn: breakdownDimension.alias,
                  showLegend: true,
              }
            : {
                  xAxis: xDimension
                      ? {
                            column:
                                hasBIAnalysis(config) || generatedDimensionAliases
                                    ? xDimension.alias
                                    : fieldExpression(xDimension.field),
                        }
                      : undefined,
                  yAxis: configuredValues.length
                      ? configuredValues.map(({ alias }) => ({ column: alias }))
                      : [{ column: 'count' }],
                  seriesBreakdownColumn: undefined,
              }

    if (comparing) {
        const orderDimension = dimensions.find(({ field }) =>
            ['ASC', 'DESC'].some((direction) => orderByExpression === `${fieldExpression(field)} ${direction}`)
        )
        const comparisonOrder = orderDimension
            ? `${orderDimension.alias} ${orderByExpression?.endsWith(' ASC') ? 'ASC' : 'DESC'}`
            : orderByExpression
        const periodLabel = config.compareFilter?.compare_to ? 'Comparison period' : 'Previous period'
        const buildPeriod = (previous: boolean): string => {
            const expressions = dimensions.map(({ field }) =>
                fieldExpression(
                    previous && isDateTimeBIField(field)
                        ? { ...field, expression: getBIComparisonDateExpression(field) }
                        : field
                )
            )
            const select = [
                ...dimensions.map(({ alias }, index) => `${expressions[index]} AS ${alias}`),
                ...valueExpressions,
                `${biComparisonSeries(
                    escapeHogQLString(previous ? periodLabel : 'Current period'),
                    dimensions
                        .filter((dimension) => dimension !== xDimension)
                        .map((dimension) => expressions[dimensions.indexOf(dimension)])
                )} AS bi_comparison`,
            ]
            const placeholder = getBIFiltersPlaceholder(config)
            return [
                `SELECT\n    ${select.join(',\n    ')}`,
                `FROM ${escapePropertyAsHogQLIdentifier(config.source!.table)}`,
                `WHERE\n    ${[previous ? placeholder.replace('{filters', '{filters.previous') : placeholder, ...filters.map((filter) => `(${filter})`)].join('\n    AND ')}`,
                ...(expressions.length
                    ? [
                          `GROUP BY ${[...(generatedDimensionAliases ? dimensions.map(({ alias }) => alias) : expressions), 'bi_comparison'].join(', ')}`,
                      ]
                    : []),
            ].join('\n')
        }
        query = limitBIComparisonQuery({
            query: `(${buildPeriod(false)})\nUNION ALL\n(${buildPeriod(true)})`,
            config,
            columns: [
                ...dimensions.map(({ alias }) => alias),
                ...(configuredValues.length ? configuredValues.map(({ alias }) => alias) : ['count']),
                'bi_comparison',
            ],
            dimensions: dimensions.map(({ alias }) => alias),
            order: comparisonOrder,
            probe: probeForMoreRows,
        })
        seriesSettings = {
            xAxis: { column: xDimension?.alias ?? 'bi_comparison' },
            xAxisLabel: xDimension ? getBIFieldPillLabel(xDimension.field) : 'Period',
            yAxis: configuredValues.length
                ? configuredValues.map(({ alias }) => ({ column: alias }))
                : [{ column: 'count' }],
            seriesBreakdownColumn: xDimension ? 'bi_comparison' : undefined,
            showLegend: true,
        }
    }

    const pivotTableSettings = isPivotTable
        ? {
              heatmap: {
                  xAxisColumn: pivotColumnAxis?.alias,
                  yAxisColumn: pivotRowAxis?.alias,
                  valueColumn: configuredValues[0]?.alias ?? 'count',
                  xAxisLabel: pivotColumnAxis?.label ?? 'Columns',
                  yAxisLabel: pivotRowAxis?.label ?? 'Rows',
              },
          }
        : undefined

    if (hasBIAnalysis(config)) {
        const placeholder = getBIFiltersPlaceholder(config)
        const where = (previous: boolean): string =>
            [
                previous ? placeholder.replace('{filters', '{filters.previous') : placeholder,
                ...filters.map((filter) => `(${filter})`),
            ].join(' AND ')
        query = buildBIAnalysisQuery(config, {
            rows: rowDimensions.map((dimension) => ({ ...dimension, expression: fieldExpression(dimension.field) })),
            columns: columnDimensions.map((dimension) => ({
                ...dimension,
                expression: fieldExpression(dimension.field),
            })),
            measures: configuredValues.length ? configuredValues : [{ alias: 'count', expression: 'count(*)' }],
            from: escapePropertyAsHogQLIdentifier(config.source.table),
            where: where(false),
            orderBy: orderByExpression,
            resultLimit,
            resultWhere: buildBIResultFilterExpression(config),
            ...(comparing
                ? {
                      previousWhere: where(true),
                      previousDimensions: dimensions.map(({ field }) =>
                          fieldExpression(
                              isDateTimeBIField(field)
                                  ? {
                                        ...field,
                                        expression: getBIComparisonDateExpression(field),
                                    }
                                  : field
                          )
                      ),
                  }
                : {}),
        })
        seriesSettings ??= {
            xAxis: xDimension ? { column: xDimension.alias } : undefined,
            yAxis: configuredValues.length
                ? configuredValues.map(({ alias }) => ({ column: alias }))
                : [{ column: 'count' }],
        }
    }

    const calculatedFormats = configuredValues
        .filter(({ value }) => !!getBIMeasureSettings(value))
        .map(({ alias, value }) => ({
            column: alias,
            settings: getBIMeasureSettings(value),
        }))
    seriesSettings = {
        ...seriesSettings,
        xAxisLabel: seriesSettings?.xAxisLabel ?? (xDimension ? getBIFieldPillLabel(xDimension.field) : undefined),
        leftYAxisSettings: {
            label:
                configuredValues.length === 0
                    ? 'Count of rows'
                    : configuredValues.length === 1
                      ? getBIValuePillLabel(configuredValues[0].value)
                      : undefined,
        },
    }
    if (config.missingDates) {
        seriesSettings = { ...seriesSettings, showNullsAsZero: false }
    }
    if (calculatedFormats.length) {
        seriesSettings = {
            ...seriesSettings,
            xAxis: seriesSettings?.xAxis ?? (xDimension ? { column: fieldExpression(xDimension.field) } : undefined),
            yAxis: (seriesSettings?.yAxis ?? configuredValues.map(({ alias }) => ({ column: alias }))).map((axis) => ({
                ...axis,
                ...calculatedFormats.find((format) => format.column === axis.column),
            })),
        }
    }

    if (config.chartType === ChartDisplayType.ScatterPlot) {
        const numericColumns = [
            ...(configuredValues.length < 2
                ? getBIResultDimensions(config)
                      .filter(({ field }) => isNumericBIResultField(field))
                      .map(({ column, field }) => ({ column, label: getBIFieldPillLabel(field) }))
                : []),
            ...(configuredValues.length
                ? configuredValues.map(({ alias, value }) => ({ column: alias, label: getBIValuePillLabel(value) }))
                : [{ column: 'count', label: 'Count of rows' }]),
        ]
        const [x, ...ys] = numericColumns
        seriesSettings = {
            ...seriesSettings,
            xAxis: x ? { column: x.column } : undefined,
            xAxisLabel: x?.label,
            yAxis: ys.map(({ column }) => ({
                column,
                ...calculatedFormats.find((format) => format.column === column),
            })),
            leftYAxisSettings: { label: ys.length === 1 ? ys[0].label : undefined },
            seriesBreakdownColumn: undefined,
        }
    }

    if (config.chartType === ChartDisplayType.BoxPlot) {
        const columns = [
            ...getBIResultDimensions(config).map(({ column, field }) => ({
                name: column,
                type: { isNumerical: isNumericBIResultField(field) },
            })),
            ...configuredValues.map(({ alias }) => ({ name: alias, type: { isNumerical: true } })),
        ].map((column, dataIndex) => ({ ...column, dataIndex }))
        seriesSettings = { ...seriesSettings, boxPlot: getAutoBoxPlotSettings(columns) }
    }

    return {
        query,
        node: {
            kind: NodeKind.DataVisualizationNode,
            source: {
                kind: NodeKind.HogQLQuery,
                query,
                connectionId: config.source.connectionId,
                sendRawQuery: undefined,
                filters: getBIQueryFilters(config),
            },
            display: config.chartType,
            ...(calculatedFormats.length || dimensions.length
                ? {
                      tableSettings: {
                          columns: [
                              ...(isPivotTable
                                  ? [pivotRowAxis, pivotColumnAxis]
                                        .filter((axis): axis is BIPivotAxis => !!axis)
                                        .map((axis) => axis.alias)
                                  : dimensions.map((dimension) =>
                                        hasBIAnalysis(config) ||
                                        comparing ||
                                        hasSeriesBreakdown ||
                                        generatedDimensionAliases
                                            ? dimension.alias
                                            : fieldExpression(dimension.field)
                                    )),
                              ...(configuredValues.length ? configuredValues.map((value) => value.alias) : ['count']),
                              ...(comparing ? ['bi_comparison'] : []),
                          ].map((column) => {
                              const dimension = dimensions.find(
                                  (dimension) =>
                                      (hasBIAnalysis(config) ||
                                      comparing ||
                                      hasSeriesBreakdown ||
                                      generatedDimensionAliases ||
                                      isPivotTable
                                          ? dimension.alias
                                          : fieldExpression(dimension.field)) === column
                              )
                              return (
                                  calculatedFormats.find((format) => format.column === column) ?? {
                                      column,
                                      ...(dimension
                                          ? { settings: { display: { label: getBIFieldPillLabel(dimension.field) } } }
                                          : {}),
                                  }
                              )
                          }),
                      },
                  }
                : {}),
            ...(pivotTableSettings || seriesSettings
                ? { chartSettings: { ...seriesSettings, ...pivotTableSettings } }
                : {}),
        },
    }
}
