import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { forms } from 'kea-forms'
import type { DeepPartial, DeepPartialMap, FieldName, ValidationErrorType } from 'kea-forms'
import { loaders } from 'kea-loaders'
import { router } from 'kea-router'
import { subscriptions } from 'kea-subscriptions'
import posthog from 'posthog-js'

import api, { ApiConfig, ApiError } from 'lib/api'
import { tryShowMCPHint } from 'lib/components/MCPHint/mcpHintLogic'
import { openTakeOwnershipDialog, ownerUnavailableCause } from 'lib/components/openTakeOwnershipDialog'
import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { formatDate } from 'lib/utils/datetime'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { insightVizDataLogic } from 'scenes/insights/insightVizDataLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { performQuery } from '~/queries/query'
import { containsHogQLQuery, isFunnelsQuery, isInsightVizNode, isMetricsQuery } from '~/queries/schema/node-guards'
import {
    AlertCalculationInterval,
    AlertConditionType,
    GoalLine,
    HogQLAlertConfig,
    InsightThresholdType,
    InsightsThresholdBounds,
    MetricsQueryResponse,
    Node,
} from '~/queries/schema/schema-general'
import { AvailableFeature, InsightLogicProps, IntervalType, InsightModel } from '~/types'

import {
    alertsPartialUpdate,
    alertsSimulateCreate,
    alertsTakeOwnershipCreate,
} from 'products/alerts/frontend/generated/api'
import {
    blockSubmitWithoutEntitlement,
    getDefaultSimulationRange,
    isSubDailyAlertInterval,
} from 'products/alerts/frontend/logic/alertIntervalHelpers'
import { resolveSnoozeUntil } from 'products/alerts/frontend/utils'
import { trendsDataLogic } from 'products/product_analytics/frontend/insights/trends/trendsDataLogic'

import {
    AlertConfig,
    AlertSimulationResult,
    AlertType,
    AlertTypeWrite,
    AnomalyPoint,
    isFunnelsAlertConfig,
    isHogQLAlertConfig,
    isTrendsAlertConfig,
    supportsOngoingInterval,
} from '../types'
import { canCheckOngoingInterval, getAlertFormValidationErrors } from './alertFormSchema'
import { alertLogic } from './alertLogic'
import { alertNotificationLogic } from './alertNotificationLogic'
import { ALERT_NOTIFICATION_TYPE_PAGERDUTY } from './alertNotifications'
import { alertsLogic } from './alertsLogic'
import { getDefaultAnomalyDetectorConfig } from './detectorConfigDefaults'
import { deriveFunnelAlertPreview, FunnelAlertPreview } from './funnelAlertPreview'
import { columnIsNumeric, deriveHogQLAlertPreview, HogQLAlertPreview } from './hogqlAlertPreview'
import { insightAlertsLogic } from './insightAlertsLogic'
import { deriveMetricsAlertPreviewSeries, MetricsAlertPreviewSeries, metricsPreviewP95 } from './metricsAlertPreview'

export { canCheckOngoingInterval, THRESHOLD_BOUNDS_FORM_ERROR, thresholdAlertHasBounds } from './alertFormSchema'

export type AlertFormType = Pick<
    AlertType,
    | 'name'
    | 'enabled'
    | 'created_at'
    | 'calculation_interval'
    | 'threshold'
    | 'condition'
    | 'subscribed_users'
    | 'checks'
    | 'config'
    | 'skip_weekend'
    | 'schedule_restriction'
    | 'schedule_start_time'
    | 'detector_config'
    | 'evaluation_delay_intervals'
    | 'investigation_agent_enabled'
    | 'investigation_gates_notifications'
    | 'investigation_inconclusive_action'
    | 'fires_per_breakdown_value'
> & {
    id?: AlertType['id']
    created_by?: AlertType['created_by'] | null
    insight?: InsightModel['id']
}

const ONGOING_DISABLED_REASON =
    'Can only alert for ongoing period when checking for absolute value/increase above a set upper threshold.'
const ONGOING_EXCLUDED_REASON =
    "This insight excludes incomplete periods, so there's no ongoing period to check. Include incomplete periods in the insight's date filter to use this."
const ONGOING_TOOLTIP_FUNNEL =
    'By default the alert uses the most recently completed period. Enable this to evaluate the current, still-in-progress period instead — useful to be alerted sooner, at the cost of a partial datapoint.'
const ONGOING_TOOLTIP_TRENDS =
    "Checks the insight value for the ongoing period (current week/month) that hasn't yet completed. Use this if you want to be alerted right away when the insight value rises/increases above threshold"

export interface OngoingIntervalField {
    show: boolean
    checked: boolean
    disabledReason?: string
    tooltip: string
}

/** State of the "Check ongoing period" advanced-option, keyed on alert kind — so the per-kind
 * branching lives here rather than growing inside the component as more alert types are added. */
export function ongoingIntervalField(
    config: AlertConfig | null | undefined,
    canCheck: boolean,
    excludesIncompletePeriods = false
): OngoingIntervalField {
    return {
        // Trends alerts show the toggle even when ineligible (disabled); funnels only when eligible.
        show: supportsOngoingInterval(config) && (isTrendsAlertConfig(config) || canCheck),
        checked: supportsOngoingInterval(config) && !!config.check_ongoing_interval && canCheck,
        disabledReason: canCheck
            ? undefined
            : excludesIncompletePeriods
              ? ONGOING_EXCLUDED_REASON
              : ONGOING_DISABLED_REASON,
        tooltip: isFunnelsAlertConfig(config) ? ONGOING_TOOLTIP_FUNNEL : ONGOING_TOOLTIP_TRENDS,
    }
}

/** The insight query kind an alert is built for; selects the default config type for new alerts. */
export type InsightAlertKind = 'trends' | 'hogql' | 'funnels' | 'metrics'

/** Resolve which alert kind an insight's query produces. Trends is the fallback: it's the one
 * always-on kind, so an unrecognized query gets the trends config and fails validation there. */
export function insightAlertKindForQuery(query?: Record<string, any> | null): InsightAlertKind {
    if (containsHogQLQuery(query)) {
        return 'hogql'
    }
    if (isInsightVizNode(query) && isFunnelsQuery(query.source)) {
        return 'funnels'
    }
    // Metrics insights persist a bare MetricsQuery node (no InsightVizNode wrapper).
    if (isMetricsQuery(query)) {
        return 'metrics'
    }
    return 'trends'
}

const EVALUATION_DELAY_UNSUPPORTED_REASON =
    "This insight doesn't support an evaluation delay. Set it to 0 to save the alert."

export interface EvaluationDelayField {
    show: boolean
    unsupportedReason?: string
}

/** A saved delay stays editable after its insight stops supporting one, because the API
 * rejects every save of that alert until the delay is 0. */
export function evaluationDelayField(
    insightAlertKind: InsightAlertKind,
    isNonTimeSeriesDisplay: boolean,
    savedDelay: number
): EvaluationDelayField {
    const supported = insightAlertKind === 'trends' && !isNonTimeSeriesDisplay
    return {
        show: supported || savedDelay > 0,
        unsupportedReason: supported ? undefined : EVALUATION_DELAY_UNSUPPORTED_REASON,
    }
}

export interface AlertFormLogicProps {
    alert: AlertType | null
    insightId: InsightModel['id']
    onEditSuccess: (alertId?: AlertType['id']) => void
    insightVizDataLogicProps?: InsightLogicProps
    insightInterval?: IntervalType
    /** Selects the default config type for new alerts based on the insight's query kind. */
    insightAlertKind?: InsightAlertKind
    /** Start new alerts in anomaly detection mode when opened from an anomaly-specific entrypoint. */
    defaultToAnomalyDetection?: boolean
    /** Used to prefill a human-readable name for anomaly alerts. */
    insightName?: string | null
    /** For funnel insights: whether it's a trends (historical) funnel, which alerts on the overall
     * conversion rate over time rather than a single step snapshot. Drives the preview shape. */
    insightIsTrendsFunnel?: boolean
    /** Whether the insight's date range excludes incomplete periods, which rules out checking the ongoing one. */
    insightExcludesIncompletePeriods?: boolean
}

const defaultConfigForInsight = (kind: AlertFormLogicProps['insightAlertKind']): AlertConfig => {
    if (kind === 'hogql') {
        // last_row is the default — the most common SQL alert shape is a chronological series.
        return { type: 'HogQLAlertConfig', evaluation: 'last_row' }
    }
    if (kind === 'funnels') {
        return { type: 'FunnelsAlertConfig', funnel_step: null, metric: 'conversion_from_start' }
    }
    if (kind === 'metrics') {
        return { type: 'MetricsAlertConfig', check_ongoing_interval: false }
    }
    return {
        type: 'TrendsAlertConfig',
        series_index: 0,
        check_ongoing_interval: false,
    }
}

/**
 * Hydrate alertLogic from the save response, then kick off a background refetch so pagination-aware
 * `checks` / `checks_total` (which PATCH/POST bodies omit) catch up without blocking the UI.
 * Preserves the previously loaded `checks` state so the history section doesn't flash empty.
 *
 * On create, the alertLogic instance keyed by the newly minted id has never been mounted — reading
 * `logic.values` on an unmounted logic throws a `[KEA] Can not find path …` error. Check mount state
 * first and skip the merge (there's nothing to preserve for a brand-new alert).
 */
function hydrateAlertLogicFromSaveResponse(updatedAlert: AlertType): void {
    const logic = alertLogic({ alertId: updatedAlert.id })
    const wasMounted = logic.isMounted()
    const previousAlert = wasMounted ? logic.values.alert : null
    const savedChecks = updatedAlert.checks ?? []
    const mergedAlert: AlertType = {
        ...updatedAlert,
        checks: savedChecks.length > 0 ? savedChecks : (previousAlert?.checks ?? []),
        checks_total: updatedAlert.checks_total ?? previousAlert?.checks_total,
    }

    if (wasMounted) {
        logic.actions.loadAlertSuccess(mergedAlert)
        void logic.asyncActions.loadAlert()
        return
    }

    const unmount = logic.mount()
    logic.actions.loadAlertSuccess(mergedAlert)
    // On create, mounting triggers `afterMount`, which already loads the alert in the background.
    // Avoid a duplicate refetch here and clean up the temporary mount immediately after dispatching.
    unmount()
}

function formatSaveError(error: unknown): string {
    if (error instanceof ApiError) {
        const field = error.attr?.replace(/_/g, ' ')
        const detail = error.detail ?? error.message
        return field ? `${field}: ${detail}` : detail
    }
    if (error instanceof Error) {
        return error.message
    }
    return 'Unknown error'
}

function insightIntervalToAlertInterval(interval?: IntervalType | null): AlertCalculationInterval {
    switch (interval) {
        case 'hour':
            return AlertCalculationInterval.HOURLY
        case 'week':
            return AlertCalculationInterval.WEEKLY
        case 'month':
            return AlertCalculationInterval.MONTHLY
        default:
            return AlertCalculationInterval.DAILY
    }
}

function alertToFormType(alert: AlertType, insightId: InsightModel['id']): AlertFormType {
    return {
        ...alert,
        insight: insightId,
    }
}

function defaultAlertName(props: AlertFormLogicProps, goalLines?: GoalLine[] | null): string {
    if (props.defaultToAnomalyDetection) {
        return props.insightName ? `Anomaly in ${props.insightName}` : 'Anomaly alert'
    }
    if (props.insightName) {
        return `${props.insightName} alert`
    }
    return goalLines && goalLines.length > 0 ? `Crossed ${goalLines[0].label}` : ''
}

const getThresholdBounds = (goalLines?: GoalLine[] | null): InsightsThresholdBounds => {
    if (goalLines == null || goalLines.length == 0) {
        return {}
    }

    // Simple assumption that the alert should be triggered when the first/smallest goal line is crossed
    const smallerValue = Math.min(...goalLines.map((line) => line.value))
    return { upper: smallerValue }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface alertFormLogicValues {
    insightData: Record<string, any> // insightVizDataLogic
    query: Node | null // insightVizDataLogic
    goalLines: GoalLine[] | null | undefined // trendsDataLogic
    alertForm: AlertFormType
    alertFormAllErrors: Record<string, any>
    alertFormChanged: boolean
    alertFormErrors: DeepPartialMap<AlertFormType, ValidationErrorType>
    alertFormHasErrors: boolean
    alertFormManualErrors: Record<string, any>
    alertFormSubmitAttempted: boolean
    alertFormTouched: boolean
    alertFormTouches: Record<string, boolean>
    alertFormValidationErrors: DeepPartialMap<AlertFormType, ValidationErrorType>
    clearSnoozeLoading: boolean
    funnelAlertPreview: FunnelAlertPreview | null
    hogqlAlertPreview: HogQLAlertPreview | null
    hogqlConfigPrefill: Partial<Pick<HogQLAlertConfig, 'column' | 'label_column'>> | null
    hogqlLabelColumnOptions: {
        label: string
        value: string
    }[]
    hogqlNumericColumns: string[] | null
    hogqlResultColumns: string[] | null
    hogqlSuggestedColumn: string | null
    hogqlValueColumnOptions: {
        label: string
        value: string
    }[]
    isAlertFormSubmitting: boolean
    isAlertFormValid: boolean
    metricsAlertPreview: MetricsAlertPreviewSeries | null
    metricsPreviewFailed: boolean
    metricsPreviewResponse: MetricsQueryResponse | null
    metricsPreviewResponseLoading: boolean
    showAlertFormErrors: boolean
    simulationDateFrom: string | null
    simulationRequestId: number
    simulationResult: AlertSimulationResult | null
    simulationResultLoading: boolean
    thresholdBoundsFormError: string | undefined
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface alertFormLogicActions {
    clearSimulation: () => {
        value: true
    }
    clearSimulationFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    clearSimulationSuccess: (
        simulationResult: null,
        payload?: {
            value: true
        }
    ) => {
        simulationResult: null
        payload?: {
            value: true
        }
    }
    clearSnooze: () => {
        value: true
    }
    deleteAlert: () => {
        value: true
    }
    loadMetricsPreviewResponse: () => any
    loadMetricsPreviewResponseFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadMetricsPreviewResponseSuccess: (
        metricsPreviewResponse: MetricsQueryResponse | null,
        payload?: any
    ) => {
        metricsPreviewResponse: MetricsQueryResponse | null
        payload?: any
    }
    resetAlertForm: (values?: AlertFormType) => {
        values?: AlertFormType
    }
    setAlertFormManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setAlertFormSubmitAttempted: () => {
        value: true
    }
    setAlertFormValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setAlertFormValues: (values: DeepPartial<AlertFormType>) => {
        values: DeepPartial<AlertFormType>
    }
    setClearSnoozeLoading: (loading: boolean) => {
        loading: boolean
    }
    setSimulationDateFrom: (dateFrom: string) => {
        dateFrom: string
    }
    simulateAlert: () => {
        value: true
    }
    simulateAlertFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    simulateAlertSuccess: (
        simulationResult: AlertSimulationResult | null,
        payload?: {
            value: true
        }
    ) => {
        simulationResult: AlertSimulationResult | null
        payload?: {
            value: true
        }
    }
    snoozeAlert: (snoozeUntil: string) => {
        snoozeUntil: string
    }
    submitAlertForm: () => {
        value: boolean
    }
    submitAlertFormFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitAlertFormRequest: (alertForm: AlertFormType) => {
        alertForm: AlertFormType
    }
    submitAlertFormSuccess: (alertForm: AlertFormType) => {
        alertForm: AlertFormType
    }
    touchAlertFormField: (key: string) => {
        key: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface alertFormLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        thresholdBoundsFormError: (
            alertFormSubmitAttempted: boolean,
            alertFormErrors: DeepPartialMap<AlertFormType, ValidationErrorType>
        ) => string | undefined
        hogqlAlertPreview: (
            insightData: Record<string, any>,
            arg: AlertConfig,
            arg2: InsightsThresholdBounds | null | undefined
        ) => HogQLAlertPreview | null
        funnelAlertPreview: (
            insightData: Record<string, any>,
            arg: AlertConfig,
            arg2: InsightsThresholdBounds | null | undefined,
            arg3: AlertConditionType,
            arg4: InsightThresholdType
        ) => FunnelAlertPreview | null
        metricsAlertPreview: (
            metricsPreviewResponse: MetricsQueryResponse | null,
            query: Node<Record<string, any>> | null
        ) => MetricsAlertPreviewSeries | null
        hogqlResultColumns: (insightData: Record<string, any>) => string[] | null
        hogqlNumericColumns: (insightData: Record<string, any>, hogqlResultColumns: string[] | null) => string[] | null
        hogqlSuggestedColumn: (
            hogqlResultColumns: string[] | null,
            hogqlNumericColumns: string[] | null
        ) => string | null
        hogqlConfigPrefill: (
            hogqlResultColumns: string[] | null,
            hogqlSuggestedColumn: string | null,
            arg: AlertConfig
        ) => Partial<Pick<HogQLAlertConfig, 'column' | 'label_column'>> | null
        hogqlValueColumnOptions: (
            hogqlResultColumns: string[] | null,
            hogqlNumericColumns: string[] | null
        ) => {
            label: string
            value: string
        }[]
        hogqlLabelColumnOptions: (
            hogqlResultColumns: string[] | null,
            arg: AlertConfig
        ) => {
            label: string
            value: string
        }[]
    }
}

export type alertFormLogicType = MakeLogicType<
    alertFormLogicValues,
    alertFormLogicActions,
    AlertFormLogicProps,
    alertFormLogicMeta
>

export const alertFormLogic = kea<alertFormLogicType>([
    path(['lib', 'components', 'Alerts', 'alertFormLogic']),
    props({} as AlertFormLogicProps),
    key(
        ({ alert, defaultToAnomalyDetection, insightId }) =>
            alert?.id ?? `${defaultToAnomalyDetection ? 'new-anomaly' : 'new'}-${insightId}`
    ),

    connect((props: AlertFormLogicProps) => ({
        values: [
            trendsDataLogic({ dashboardId: undefined, ...props.insightVizDataLogicProps }),
            ['goalLines'],
            insightVizDataLogic({ dashboardItemId: undefined, ...props.insightVizDataLogicProps }),
            ['insightData', 'query'],
        ],
    })),

    actions({
        deleteAlert: true,
        snoozeAlert: (snoozeUntil: string) => ({ snoozeUntil }),
        clearSnooze: true,
        simulateAlert: true,
        clearSimulation: true,
        setSimulationDateFrom: (dateFrom: string) => ({ dateFrom }),
        setAlertFormSubmitAttempted: true,
        setClearSnoozeLoading: (loading: boolean) => ({ loading }),
    }),

    reducers({
        metricsPreviewFailed: [
            false,
            {
                loadMetricsPreviewResponse: () => false,
                loadMetricsPreviewResponseFailure: () => true,
            },
        ],
        simulationDateFrom: [
            null as string | null,
            {
                setSimulationDateFrom: (_, { dateFrom }) => dateFrom,
            },
        ],
        // Counts every request and every clear, so a preview that resolves after the
        // detector settings changed can be told apart from the one the user is waiting on.
        simulationRequestId: [
            0,
            {
                simulateAlert: (state) => state + 1,
                clearSimulation: (state) => state + 1,
            },
        ],
        alertFormSubmitAttempted: [
            false,
            {
                setAlertFormSubmitAttempted: () => true,
                submitAlertFormSuccess: () => false,
            },
        ],
        clearSnoozeLoading: [
            false,
            {
                setClearSnoozeLoading: (_, { loading }) => loading,
            },
        ],
    }),

    loaders(({ props, values }) => ({
        metricsPreviewResponse: [
            null as MetricsQueryResponse | null,
            {
                loadMetricsPreviewResponse: async (): Promise<MetricsQueryResponse | null> => {
                    // Metrics insights load into their own data node, not the InsightViz one `insightData` reads.
                    if (!isMetricsQuery(values.query)) {
                        return null
                    }
                    const { display: _display, ...dataQuery } = values.query
                    return await performQuery(dataQuery)
                },
            },
        ],
        simulationResult: [
            null as AlertSimulationResult | null,
            {
                simulateAlert: async (_, breakpoint): Promise<AlertSimulationResult | null> => {
                    const detectorConfig = values.alertForm.detector_config
                    if (!detectorConfig || !props.insightId) {
                        return null
                    }
                    const requestId = values.simulationRequestId
                    const formConfig = values.alertForm.config
                    let result: AlertSimulationResult
                    try {
                        result = (await alertsSimulateCreate(String(ApiConfig.getCurrentProjectId()), {
                            insight: props.insightId,
                            detector_config: detectorConfig,
                            series_index: isTrendsAlertConfig(formConfig) ? formConfig.series_index : 0,
                            date_from:
                                values.simulationDateFrom ??
                                getDefaultSimulationRange(values.alertForm.calculation_interval),
                            // SQL insights have no series_index; the config carries the evaluated column
                            // and read direction so the preview matches what the alert will score.
                            config: formConfig,
                            evaluation_delay_intervals: values.alertForm.evaluation_delay_intervals ?? 0,
                            // A saved alert's earlier AI checks are part of what the AI detector reads.
                            alert: values.alertForm.id ?? null,
                        })) as AlertSimulationResult
                    } catch (error) {
                        if (values.simulationRequestId === requestId) {
                            throw error
                        }
                        // The settings this request ran with are gone, so its failure is not one to report.
                        breakpoint()
                        return values.simulationResult
                    }
                    // A newer preview owns the loader now: the breakpoint stops this one from settling
                    // it. After a clear there is nothing to show, because the model never saw the
                    // current settings.
                    breakpoint()
                    return values.simulationRequestId === requestId ? result : values.simulationResult
                },
                clearSimulation: () => null,
            },
        ],
    })),

    forms(({ props, values, actions, cache }) => ({
        alertForm: {
            defaults: props.alert
                ? alertToFormType(props.alert, props.insightId)
                : (() => {
                      const calculationInterval = insightIntervalToAlertInterval(props.insightInterval)
                      return {
                          id: undefined,
                          name: defaultAlertName(props, values.goalLines),
                          created_by: null,
                          created_at: '',
                          enabled: true,
                          evaluation_delay_intervals: 0,
                          config: defaultConfigForInsight(props.insightAlertKind),
                          threshold: {
                              configuration: {
                                  type: InsightThresholdType.ABSOLUTE,
                                  bounds: getThresholdBounds(values.goalLines),
                              },
                          },
                          condition: {
                              type: AlertConditionType.ABSOLUTE_VALUE,
                          },
                          subscribed_users: [],
                          checks: [],
                          calculation_interval: calculationInterval,
                          skip_weekend: false,
                          schedule_restriction: null,
                          schedule_start_time: null,
                          detector_config: props.defaultToAnomalyDetection
                              ? getDefaultAnomalyDetectorConfig(calculationInterval)
                              : null,
                          investigation_agent_enabled: false,
                          investigation_gates_notifications: false,
                          investigation_inconclusive_action: 'notify',
                          fires_per_breakdown_value: false,
                          insight: props.insightId,
                      } as AlertFormType
                  })(),
            errors: (alert: AlertFormType) =>
                getAlertFormValidationErrors(alert, {
                    isTrendsFunnel: props.insightIsTrendsFunnel,
                    excludesIncompletePeriods: props.insightExcludesIncompletePeriods,
                }),
            submit: async (alert) => {
                const entitlementCheck = blockSubmitWithoutEntitlement(alert.calculation_interval, {
                    hasHighFrequencyAlertsEntitlement: userLogic.values.hasAvailableFeature(
                        AvailableFeature.HIGH_FREQUENCY_ALERTS
                    ),
                    hasRealTimeAlertsEntitlement: userLogic.values.hasAvailableFeature(
                        AvailableFeature.REAL_TIME_ALERTS
                    ),
                })
                if (entitlementCheck.blocked) {
                    lemonToast.error(entitlementCheck.message)
                    actions.setAlertFormManualErrors({ calculation_interval: entitlementCheck.message })
                    throw new Error(entitlementCheck.message)
                }

                const payload: AlertTypeWrite = {
                    ...alert,
                    // The snooze control saves on its own, so the form's copy can be stale and would undo it.
                    snoozed_until: undefined,
                    subscribed_users: alert.subscribed_users?.map(({ id }) => id),
                    insight: props.insightId,
                    // can only skip weekends for sub-daily alerts
                    skip_weekend:
                        (alert.calculation_interval === AlertCalculationInterval.DAILY ||
                            isSubDailyAlertInterval(alert.calculation_interval)) &&
                        alert.skip_weekend,
                    // Clear an ongoing-period flag the insight or condition no longer allows, so the save isn't rejected.
                    config:
                        isTrendsAlertConfig(alert.config) || isFunnelsAlertConfig(alert.config)
                            ? {
                                  ...alert.config,
                                  check_ongoing_interval:
                                      canCheckOngoingInterval(alert, {
                                          isTrendsFunnel: props.insightIsTrendsFunnel,
                                          excludesIncompletePeriods: props.insightExcludesIncompletePeriods,
                                      }) && alert.config.check_ongoing_interval,
                              }
                            : alert.config,
                    detector_config: alert.detector_config ?? null,
                    // Investigation agent only applies to anomaly (detector-based) alerts — force off otherwise.
                    investigation_agent_enabled: alert.detector_config
                        ? (alert.investigation_agent_enabled ?? false)
                        : false,
                    // Notification gating requires the investigation agent to be on.
                    investigation_gates_notifications:
                        alert.detector_config && alert.investigation_agent_enabled
                            ? (alert.investigation_gates_notifications ?? false)
                            : false,
                    investigation_inconclusive_action: alert.investigation_inconclusive_action ?? 'notify',
                    // Each value is judged against the threshold, so an anomaly detector alert fires once for the insight.
                    fires_per_breakdown_value: !alert.detector_config && !!alert.fires_per_breakdown_value,
                    schedule_restriction:
                        (alert.schedule_restriction?.blocked_windows?.length ?? 0) > 0
                            ? alert.schedule_restriction
                            : null,
                }

                // absolute value alert can only have absolute threshold
                if (payload.condition.type === AlertConditionType.ABSOLUTE_VALUE) {
                    payload.threshold.configuration.type = InsightThresholdType.ABSOLUTE
                }
                // Funnels express relative change as a percentage of the prior period; the absolute (#)
                // unit is hidden in the funnel UI, so persist PERCENTAGE for any funnel relative condition.
                if (
                    isFunnelsAlertConfig(payload.config) &&
                    payload.condition.type !== AlertConditionType.ABSOLUTE_VALUE
                ) {
                    payload.threshold.configuration.type = InsightThresholdType.PERCENTAGE
                }

                const upsertToParent = (updatedAlert: AlertType): void => {
                    if (props.insightVizDataLogicProps) {
                        insightAlertsLogic({
                            insightId: props.insightId,
                            insightLogicProps: props.insightVizDataLogicProps,
                        }).actions.upsertAlert(updatedAlert)
                    }
                }

                // Must use alert.id (not the server-returned ID) to look up the logic instance where pending notifications were queued.
                // For new alerts alert.id is undefined, keying the logic as 'new' — using the server-returned ID would miss the queued state.
                const notifLogic = alertNotificationLogic({ alertId: alert.id })

                const flushPendingNotifications = async (savedAlertId: string): Promise<boolean> => {
                    if (notifLogic.values.pendingNotifications.length === 0) {
                        return false
                    }
                    await notifLogic.asyncActions.createPendingDestinations(savedAlertId)
                    return true
                }

                const existingAlertId = alert.id
                const isNewAlert = existingAlertId === undefined
                // The answer may be for settings the person has since changed, so ask again for the payload.
                if (
                    isNewAlert &&
                    alert.calculation_interval &&
                    notifLogic.values.pendingNotifications.some(
                        (notification) => notification.type === ALERT_NOTIFICATION_TYPE_PAGERDUTY
                    )
                ) {
                    await notifLogic.asyncActions.loadNewAlertPagerDutyAvailable({
                        calculationInterval: alert.calculation_interval,
                        investigationAgentEnabled: payload.investigation_agent_enabled ?? false,
                    })
                    if (!notifLogic.values.newAlertPagerDutyAvailable) {
                        lemonToast.error(
                            "PagerDuty isn't available for this alert yet. Remove the PagerDuty destination to save it."
                        )
                        throw new Error('PagerDuty is not available for this alert')
                    }
                }
                let updatedAlert: AlertType
                try {
                    updatedAlert = isNewAlert
                        ? await api.alerts.create(payload)
                        : await api.alerts.update(existingAlertId, payload)
                } catch (error: unknown) {
                    const cause = ownerUnavailableCause(error)
                    if (cause && existingAlertId !== undefined && !cache.takeOwnershipAfterSave) {
                        // The other edits are saved first, with the alert still disabled, so the takeover that
                        // enables it checks with the saved subscribers. The failure listener resubmits.
                        cache.takeOwnershipAfterSave = {
                            id: existingAlertId,
                            cause,
                            owner: alert.created_by ?? props.alert?.created_by ?? null,
                            resubmitted: false,
                        }
                        throw error
                    }
                    // `AlertViewSet` is a standard DRF ModelViewSet, so validation errors arrive as
                    // `{attr, detail}`. Anything else (network blip, non-ApiError thrown somehow) shouldn't
                    // be formatted with those fields or we end up with "undefined: undefined".
                    lemonToast.error(`Error saving alert: ${formatSaveError(error)}`)
                    throw error
                }

                if (isNewAlert) {
                    posthog.capture('alert creation completed', {
                        ui_version: 'redesigned',
                        detector_type: values.alertForm.detector_config?.type ?? null,
                    })
                }

                posthog.capture('alert wizard completed', {
                    action: isNewAlert ? 'created' : 'updated',
                    alert_type: 'insight',
                })

                // The alert is already persisted — any error from the local side-effects below is a
                // client-side bug, not a save failure. Capture it for investigation but don't surface it
                // as "Error saving alert" since the API returned 2xx. Regression guarded by `alertFormLogic.test.ts`.
                try {
                    const addedDestinations = await flushPendingNotifications(updatedAlert.id)
                    hydrateAlertLogicFromSaveResponse(updatedAlert)
                    upsertToParent(updatedAlert)
                    // The saved alert's destination_count predates the destinations just added.
                    if (addedDestinations && props.insightVizDataLogicProps) {
                        insightAlertsLogic({
                            insightId: props.insightId,
                            insightLogicProps: props.insightVizDataLogicProps,
                        }).actions.loadAlerts()
                    }
                    props.onEditSuccess(updatedAlert.id)
                } catch (postSaveError) {
                    posthog.captureException(postSaveError)
                }

                if (isNewAlert) {
                    lemonToast.success('Alert created.', {
                        button: {
                            label: 'View all alerts',
                            action: () => router.actions.push(urls.alerts()),
                        },
                    })
                    tryShowMCPHint('alerts.create', {
                        derivedPrompt: alert.name ? `Create an alert called ${alert.name}` : undefined,
                    })
                } else {
                    lemonToast.success('Alert saved.')
                }

                return alertToFormType(updatedAlert, props.insightId)
            },
        },
    })),

    selectors(({ props }) => ({
        thresholdBoundsFormError: [
            (s) => [s.alertFormSubmitAttempted, s.alertFormErrors],
            (
                submitAttempted: boolean,
                alertFormErrors: import('node_modules/kea-forms/lib').DeepPartialMap<
                    AlertFormType,
                    import('node_modules/kea-forms/lib').ValidationErrorType
                >
            ): string | undefined => {
                if (!submitAttempted) {
                    return undefined
                }
                const thresholdError = alertFormErrors.threshold
                return typeof thresholdError === 'string' ? thresholdError : undefined
            },
        ],
        hogqlAlertPreview: [
            // Inputs are narrowed to the fields the preview reads, so name/interval/etc. keystrokes
            // don't re-derive it (the per-row map can cover up to HOGQL_ANY_ROW_MAX_ROWS rows).
            (s) => [
                s.insightData,
                (state, logicProps) => s.alertForm(state, logicProps)?.config,
                (state, logicProps) => s.alertForm(state, logicProps)?.threshold?.configuration?.bounds,
            ],
            (
                insightData: Record<string, any> | null,
                config: AlertConfig | null | undefined,
                bounds: InsightsThresholdBounds | null | undefined
            ): HogQLAlertPreview | null =>
                props.insightAlertKind === 'hogql' ? deriveHogQLAlertPreview(insightData, config, bounds) : null,
        ],
        /** The conversion rate(s) a funnel alert would evaluate right now, with breach status; null until the result loads. */
        funnelAlertPreview: [
            (s) => [
                s.insightData,
                (state, logicProps) => s.alertForm(state, logicProps)?.config,
                (state, logicProps) => s.alertForm(state, logicProps)?.threshold?.configuration?.bounds,
                (state, logicProps) => s.alertForm(state, logicProps)?.condition?.type,
                (state, logicProps) => s.alertForm(state, logicProps)?.threshold?.configuration?.type,
            ],
            (
                insightData: Record<string, any> | null,
                config: AlertConfig | null | undefined,
                bounds: InsightsThresholdBounds | null | undefined,
                conditionType: AlertConditionType | undefined,
                thresholdType: InsightThresholdType | undefined
            ): FunnelAlertPreview | null =>
                props.insightAlertKind === 'funnels'
                    ? deriveFunnelAlertPreview(
                          insightData,
                          config,
                          bounds,
                          !!props.insightIsTrendsFunnel,
                          conditionType,
                          thresholdType
                      )
                    : null,
        ],
        metricsAlertPreview: [
            (s) => [s.metricsPreviewResponse, s.query],
            (response: MetricsQueryResponse | null, query: Node | null): MetricsAlertPreviewSeries | null =>
                isMetricsQuery(query)
                    ? deriveMetricsAlertPreviewSeries(response, query.language === 'promql' || query.language === 'sql')
                    : null,
        ],
        /** Result column names of the SQL insight, for the column pickers. */
        hogqlResultColumns: [
            (s) => [s.insightData],
            (insightData: Record<string, any>): string[] | null =>
                props.insightAlertKind === 'hogql' && Array.isArray(insightData?.columns)
                    ? insightData.columns.map(String)
                    : null,
        ],
        /** Result columns with numeric cells — the only valid picks for the evaluated column. */
        hogqlNumericColumns: [
            (s) => [s.insightData, s.hogqlResultColumns],
            (insightData: Record<string, any>, resultColumns: string[] | null): string[] | null =>
                resultColumns && Array.isArray(insightData?.result)
                    ? resultColumns.filter((_, index) => columnIsNumeric(insightData.result, index))
                    : null,
        ],
        /** Default evaluated column for the picker: the last numeric column (SQL convention puts
         * the measure last). Bolder than the backend's single-numeric fallback because the user
         * sees the prefilled pick and it's stored explicitly. Null when the picker is hidden
         * (single-column results) or nothing numeric is detectable. */
        hogqlSuggestedColumn: [
            (s) => [s.hogqlResultColumns, s.hogqlNumericColumns],
            (resultColumns: string[] | null, numericColumns: string[] | null): string | null =>
                (resultColumns?.length ?? 0) > 1 && numericColumns && numericColumns.length > 0
                    ? numericColumns[numericColumns.length - 1]
                    : null,
        ],
        /** Unset SQL config fields to materialize: the evaluated column (last numeric) and the
         * label (first column that isn't evaluated — the backend fallback). Both apply in every
         * evaluation mode: the label names the evaluated row(s) in breach messages regardless of
         * last/first/any-row. Computed together so prefilling lands in a single form write with
         * no ordering between the fields. Null when there's nothing to fill. */
        hogqlConfigPrefill: [
            (s) => [
                s.hogqlResultColumns,
                s.hogqlSuggestedColumn,
                (state, logicProps) => s.alertForm(state, logicProps)?.config,
            ],
            (
                resultColumns: string[] | null,
                suggestedColumn: string | null,
                config: AlertConfig | null | undefined
            ): Partial<Pick<HogQLAlertConfig, 'column' | 'label_column'>> | null => {
                if (!isHogQLAlertConfig(config)) {
                    return null
                }
                const patch: Partial<Pick<HogQLAlertConfig, 'column' | 'label_column'>> = {}
                if (config.column == null && suggestedColumn != null) {
                    patch.column = suggestedColumn
                }
                const evaluated = config.column ?? suggestedColumn
                if (config.label_column == null && evaluated != null) {
                    const label = resultColumns?.find((column) => column !== evaluated)
                    if (label != null) {
                        patch.label_column = label
                    }
                }
                return Object.keys(patch).length > 0 ? patch : null
            },
        ],
        /** Options for the evaluated-column picker: the numeric columns. Falls back to every
         * column when the result isn't loaded or nothing numeric was detected — an empty
         * picker would be a dead end. A stored pick missing from the options still renders
         * on the select button, but can't be re-picked. */
        hogqlValueColumnOptions: [
            (s) => [s.hogqlResultColumns, s.hogqlNumericColumns],
            (resultColumns: string[] | null, numericColumns: string[] | null): { label: string; value: string }[] => {
                const columns =
                    numericColumns === null || numericColumns.length === 0 ? (resultColumns ?? []) : numericColumns
                return columns.map((column) => ({ label: column, value: column }))
            },
        ],
        /** Options for the label-column picker: every column except the evaluated one. */
        hogqlLabelColumnOptions: [
            (s) => [s.hogqlResultColumns, (state, logicProps) => s.alertForm(state, logicProps)?.config],
            (
                resultColumns: string[] | null,
                config: AlertConfig | null | undefined
            ): { label: string; value: string }[] => {
                const evaluated = isHogQLAlertConfig(config) ? (config.column ?? null) : null
                return (resultColumns ?? [])
                    .filter((column) => column !== evaluated)
                    .map((column) => ({ label: column, value: column }))
            },
        ],
    })),

    listeners(({ props, values, actions, cache }) => {
        const discardSimulation = (): void => {
            actions.clearSimulation()
            getParentLogic()?.actions.clearSimulationAnomalyPoints()
        }
        const getParentLogic = (): ReturnType<typeof insightAlertsLogic.build> | undefined => {
            if (props.insightVizDataLogicProps) {
                return insightAlertsLogic({
                    insightId: props.insightId,
                    insightLogicProps: props.insightVizDataLogicProps,
                })
            }
            return undefined
        }

        const updateAlertsPageList = (updatedAlert: AlertType): void => {
            if (alertsLogic.isMounted()) {
                alertsLogic.actions.updateAlertInList(updatedAlert)
            }
        }

        return {
            deleteAlert: async () => {
                if (!values.alertForm.id) {
                    throw new Error("Cannot delete alert that doesn't exist")
                }
                await api.alerts.delete(values.alertForm.id)
                lemonToast.success('Alert deleted.')
                const parent = getParentLogic()
                if (parent) {
                    parent.actions.removeAlert(values.alertForm.id)
                    parent.actions.loadAlerts()
                }
                props.onEditSuccess(undefined)
            },
            snoozeAlert: async ({ snoozeUntil }) => {
                if (!values.alertForm.id) {
                    throw new Error("Cannot snooze alert that doesn't exist")
                }
                const resolvedSnoozeUntil = resolveSnoozeUntil(snoozeUntil)
                try {
                    const updatedAlert = (await alertsPartialUpdate(
                        String(ApiConfig.getCurrentTeamId()),
                        values.alertForm.id,
                        { snoozed_until: resolvedSnoozeUntil }
                    )) as unknown as AlertType
                    hydrateAlertLogicFromSaveResponse(updatedAlert)
                    const parent = getParentLogic()
                    if (parent) {
                        parent.actions.upsertAlert(updatedAlert)
                        parent.actions.loadAlerts()
                    }
                    updateAlertsPageList(updatedAlert)
                    const snoozedUntilLabel = formatDate(
                        dayjs(updatedAlert.snoozed_until ?? resolvedSnoozeUntil),
                        'MMM D, HH:mm'
                    )
                    lemonToast.success(`Alert snoozed until ${snoozedUntilLabel}.`)
                } catch (error) {
                    lemonToast.error("We couldn't snooze this alert. Please try again.")
                    posthog.captureException(error, {
                        action: 'snooze alert',
                        alertId: values.alertForm.id,
                    })
                }
            },
            clearSnooze: async () => {
                if (!values.alertForm.id) {
                    throw new Error("Cannot resolve alert that doesn't exist")
                }
                actions.setClearSnoozeLoading(true)
                try {
                    const updatedAlert: AlertType = await api.alerts.update(values.alertForm.id, {
                        snoozed_until: null,
                    })
                    hydrateAlertLogicFromSaveResponse(updatedAlert)
                    const parent = getParentLogic()
                    if (parent) {
                        parent.actions.upsertAlert(updatedAlert)
                        parent.actions.loadAlerts()
                    }
                    updateAlertsPageList(updatedAlert)
                    lemonToast.success('Alert unsnoozed.')
                } catch (error) {
                    lemonToast.error("We couldn't unsnooze this alert. Please try again.")
                    posthog.captureException(error, {
                        action: 'clear alert snooze',
                        alertId: values.alertForm.id,
                    })
                } finally {
                    actions.setClearSnoozeLoading(false)
                }
            },
            submitAlertFormFailure: () => {
                const pendingTakeover = cache.takeOwnershipAfterSave
                if (!pendingTakeover) {
                    return
                }
                if (pendingTakeover.resubmitted) {
                    // The save that was to precede the takeover failed, so put the switch back as the user left it.
                    cache.takeOwnershipAfterSave = undefined
                    actions.setAlertFormValue('enabled', true)
                    return
                }
                pendingTakeover.resubmitted = true
                actions.setAlertFormValue('enabled', false)
                actions.submitAlertForm()
            },
            submitAlertForm: () => {
                actions.setAlertFormSubmitAttempted()
                const validationErrors = Object.values(values.alertFormValidationErrors).filter(
                    (error): error is string => typeof error === 'string'
                )
                if (validationErrors.length > 0) {
                    const message = validationErrors.map((error) => error.replace(/[.!?]+$/, '')).join('. ')
                    lemonToast.error(`Couldn't save alert: ${message}`)
                }
            },
            loadMetricsPreviewResponseSuccess: () => {
                const { condition, threshold } = values.alertForm
                const bounds = threshold?.configuration?.bounds
                const untouched =
                    condition?.type === AlertConditionType.ABSOLUTE_VALUE &&
                    threshold?.configuration?.type === InsightThresholdType.ABSOLUTE &&
                    bounds?.lower == null &&
                    bounds?.upper == null
                if (props.alert || !untouched) {
                    return
                }
                const p95 = metricsPreviewP95(values.metricsAlertPreview)
                if (p95 != null) {
                    actions.setAlertFormValue('threshold', {
                        configuration: { type: InsightThresholdType.ABSOLUTE, bounds: { upper: p95 } },
                    })
                }
            },
            submitAlertFormSuccess: async () => {
                const pendingTakeover = cache.takeOwnershipAfterSave
                if (pendingTakeover) {
                    cache.takeOwnershipAfterSave = undefined
                    void openTakeOwnershipDialog({
                        resourceLabel: 'alert',
                        resourceId: pendingTakeover.id,
                        owner: pendingTakeover.owner,
                        cause: pendingTakeover.cause,
                        takeOwnership: async () => {
                            await alertsTakeOwnershipCreate(String(getCurrentTeamId()), pendingTakeover.id)
                        },
                    }).then((taken) => {
                        if (taken) {
                            getParentLogic()?.actions.loadAlerts()
                        }
                    })
                }
                // Background sync to pick up any server-side changes
                getParentLogic()?.actions.loadAlerts()
            },
            simulateAlertSuccess: ({ simulationResult }) => {
                // simulateAlert returns null early for threshold alerts (no API call),
                // so null here means nothing actually ran — skip the event.
                if (simulationResult) {
                    const detectorConfig = values.alertForm.detector_config
                    const isBreakdown = Boolean(
                        simulationResult.breakdown_results && simulationResult.breakdown_results.length > 0
                    )
                    const totalPoints = isBreakdown
                        ? (simulationResult.breakdown_results?.reduce((sum, br) => sum + br.total_points, 0) ?? 0)
                        : simulationResult.total_points
                    const anomalyCount = isBreakdown
                        ? (simulationResult.breakdown_results?.reduce((sum, br) => sum + br.anomaly_count, 0) ?? 0)
                        : simulationResult.anomaly_count
                    posthog.capture('alert simulation run', {
                        success: true,
                        evaluation_delay_intervals: values.alertForm.evaluation_delay_intervals ?? 0,
                        detector_type: detectorConfig?.type ?? null,
                        ensemble_operator: detectorConfig?.type === 'ensemble' ? detectorConfig.operator : null,
                        date_from:
                            values.simulationDateFrom ??
                            getDefaultSimulationRange(values.alertForm.calculation_interval),
                        anomaly_count: anomalyCount,
                        total_points: totalPoints,
                        is_breakdown: isBreakdown,
                    })
                }

                const parent = getParentLogic()
                if (!parent || !simulationResult) {
                    return
                }

                let anomalyPoints: AnomalyPoint[]

                if (simulationResult.breakdown_results && simulationResult.breakdown_results.length > 0) {
                    // For breakdowns, create anomaly points per breakdown value.
                    // Each breakdown result maps to a chart series by its position in the results array.
                    anomalyPoints = simulationResult.breakdown_results.flatMap((br, seriesIndex) =>
                        br.triggered_indices.map((idx) => ({
                            index: idx,
                            date: br.dates[idx] ?? '',
                            score: br.scores[idx] ?? null,
                            seriesIndex,
                        }))
                    )
                } else {
                    const formConfig = values.alertForm.config
                    const seriesIndex = isTrendsAlertConfig(formConfig) ? formConfig.series_index : 0
                    anomalyPoints = simulationResult.triggered_indices.map((idx) => ({
                        index: idx,
                        date: simulationResult.dates[idx] ?? '',
                        score: simulationResult.scores[idx] ?? null,
                        seriesIndex,
                    }))
                }

                parent.actions.setSimulationAnomalyPoints(anomalyPoints)
            },
            setSimulationDateFrom: () => {
                // A preview is only valid for the range it ran over, whether it has finished or not.
                discardSimulation()
            },
            setAlertFormValue: ({ name }) => {
                const field = Array.isArray(name) ? name[0] : name
                // The evaluated series or column, and the detector settings, are inputs to the
                // preview, so an edit to either leaves nothing the chart can honestly show.
                if (field === 'config' || field === 'detector_config' || field === 'evaluation_delay_intervals') {
                    discardSimulation()
                }
            },
            simulateAlertFailure: ({ error }) => {
                const detectorConfig = values.alertForm.detector_config
                posthog.capture('alert simulation run', {
                    success: false,
                    detector_type: detectorConfig?.type ?? null,
                    ensemble_operator: detectorConfig?.type === 'ensemble' ? detectorConfig.operator : null,
                    date_from:
                        values.simulationDateFrom ?? getDefaultSimulationRange(values.alertForm.calculation_interval),
                    error: error ?? 'Unknown error',
                })
                lemonToast.error(`Simulation failed: ${error || 'Unknown error'}`)
            },
        }
    }),

    afterMount(({ props, actions }) => {
        if (props.insightAlertKind === 'metrics') {
            actions.loadMetricsPreviewResponse()
        }
    }),
    subscriptions(({ props, values, actions }) =>
        // Create-only: prefilling an existing alert would dirty the form on passive open and,
        // if the query result shape drifted since save, silently rewrite a stored column. New
        // alerts have nothing to clobber. A subscription (not a listener) because the suggestion
        // derives from another logic's loader — there is no single action to listen to. Never
        // fires for single-column results (picker hidden there); those stay implicit so they
        // keep working on column renames.
        props.insightAlertKind !== 'hogql' || props.alert
            ? {}
            : {
                  // Materialize the suggested picks into the form, so the pickers show the actual
                  // choice and the saved config is explicit.
                  hogqlConfigPrefill: (patch: Partial<Pick<HogQLAlertConfig, 'column' | 'label_column'>> | null) => {
                      const config = values.alertForm?.config
                      if (patch != null && isHogQLAlertConfig(config)) {
                          actions.setAlertFormValue('config', { ...config, ...patch })
                      }
                  },
              }
    ),
])
