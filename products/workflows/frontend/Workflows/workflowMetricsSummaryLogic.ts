import { MakeLogicType, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { combineUrl } from 'kea-router'

import { getColorVar } from 'lib/colors'
import {
    AppMetricsTimeSeriesResponse,
    AppMetricsTotalsRequest,
    appMetricsLogic,
    loadAppMetricsTotals,
    type AppMetricsTotalsResponse,
} from 'lib/components/AppMetrics/appMetricsLogic'
import { dayjs } from 'lib/dayjs'
import { buildHogInvocationsSearchParams } from 'scenes/hog-functions/invocations/hogInvocationsLogic'
import { urls } from 'scenes/urls'

import { defaultDataTableColumns } from '~/queries/nodes/DataTable/utils'
import { DataTableNode, EventsQuery, NodeKind } from '~/queries/schema/schema-general'
import { ActivityTab, LogEntryLevel, PropertyFilterType, PropertyOperator } from '~/types'

import type { AppMetricsCommonParams } from '../../../../frontend/src/lib/components/AppMetrics/appMetricsLogic'
import type { Dayjs } from '../../../../frontend/src/lib/dayjs'
import type { TeamPublicType, TeamType } from '../../../../frontend/src/types'
import { type EmailStepAction, isEmailStep } from './hogflows/steps/email/emailStepVariants'
import { isPushAction } from './hogflows/steps/types'
import type { HogFlow } from './hogflows/types'
import { workflowLogic } from './workflowLogic'

const CONVERSION_EVENT = '$workflows_conversion'

export const CONVERSION_BY_START_RECORDED_SINCE = '2026-11-13T00:00:00Z'

export function conversionRateQuery(
    dateFrom: Dayjs,
    dateTo: Dayjs
): Pick<AppMetricsTotalsRequest, 'dateFrom' | 'dateTo' | 'metricName'> {
    if (dateFrom.isBefore(dayjs.utc(CONVERSION_BY_START_RECORDED_SINCE))) {
        return { dateFrom: dateFrom.toISOString(), dateTo: dateTo.toISOString(), metricName: ['conversion'] }
    }
    return {
        dateFrom: dayjs.utc(dateFrom).startOf('hour').toISOString(),
        dateTo: dayjs.utc(dateTo).add(1, 'hour').subtract(1, 'millisecond').startOf('hour').toISOString(),
        metricName: ['conversion_by_start'],
    }
}

const RUN_LEVEL_INSTANCE_ID = ''

const EMAIL_LINK_METRIC_NAME = 'email_link_clicked_by_link'
const LINK_INSTANCE_SEPARATOR = '|'

const EMAIL_LINK_TOTALS_LIMIT = 1000

const EMAIL_LINK_URL_MAX_LENGTH = 200

export type EmailLinkRow = {
    linkIndex: string
    url: string
    clicks: number
    truncated: boolean
    duplicateUrl: boolean
}

export function parseEmailLinkTotals(totalsResponse: AppMetricsTotalsResponse): Record<string, EmailLinkRow[]> {
    const byActionId: Record<string, EmailLinkRow[]> = {}

    Object.values(totalsResponse).forEach(({ total, breakdowns }) => {
        const instanceId = breakdowns[0]
        if (!instanceId) {
            return
        }
        const separatorIndex = instanceId.indexOf(LINK_INSTANCE_SEPARATOR)
        const indexEnd = instanceId.indexOf(LINK_INSTANCE_SEPARATOR, separatorIndex + 1)
        if (separatorIndex === -1 || indexEnd === -1) {
            return
        }
        const actionId = instanceId.slice(0, separatorIndex)
        const url = instanceId.slice(indexEnd + 1)
        if (!actionId || !url) {
            return
        }
        byActionId[actionId] = byActionId[actionId] || []
        byActionId[actionId].push({
            linkIndex: instanceId.slice(separatorIndex + 1, indexEnd),
            url,
            clicks: total,
            truncated: url.length >= EMAIL_LINK_URL_MAX_LENGTH,
            duplicateUrl: false,
        })
    })

    Object.values(byActionId).forEach((rows) => {
        const urlCounts = new Map<string, number>()
        rows.forEach((row) => urlCounts.set(row.url, (urlCounts.get(row.url) ?? 0) + 1))
        rows.forEach((row) => {
            row.duplicateUrl = (urlCounts.get(row.url) ?? 0) > 1
        })
        rows.sort((a, b) => b.clicks - a.clicks)
    })
    return byActionId
}

export type WorkflowSummaryMetric = 'started' | 'in_progress' | 'persons_messaged' | 'completed' | 'converted'
export type EmailMetric =
    | 'email_sent'
    | 'email_delivered'
    | 'email_failed'
    | 'email_opened'
    | 'email_link_clicked'
    | 'email_bounced'
    | 'email_bounce_prevented'
    | 'email_missing_recipient'
    | 'email_blocked'
    | 'email_untracked'
    | 'email_suspended'
    | 'email_paused'
    | 'message_frequency_capped'

export type EmailMetricName =
    | EmailMetric
    | 'email_bounced_hard'
    | 'email_bounced_transient'
    | 'email_bounced_undetermined'
    | 'email_sandbox_blocked'

export type PushMetric = 'push_sent' | 'push_skipped' | 'push_failed' | 'push_opened'

export type PushMetricRow = {
    id: string
    push: string
    sent: number
    skipped: number
    failed: number
    opened: number
}

export type EmailMetricRow = {
    id: string
    email: string
    delivered: number
    sent: number
    opened: number
    linkClicked: number
    bounced: number
    bouncedHard: number
    bouncedSoft: number
    bouncedUnknown: number
    bouncePrevented: number
    missingRecipient: number
    frequencyCapped: number
    markedAsSpam: number
    sandboxBlocked: number
    untracked: number
    trackedSends: number
    removed: boolean
}

export const METRIC_COLORS: Record<string, string> = {
    'Workflows in progress': getColorVar('warning'),
    'Workflows started': getColorVar('success'),
    'Emails sent': getColorVar('blue'),
    'Push notifications sent': getColorVar('data-color-3'),
    'Messages sent': getColorVar('blue'),
    'Workflows completed': getColorVar('warning'),
    'Workflows converted': getColorVar('purple'),
    Sent: getColorVar('data-color-1'),
    Delivered: getColorVar('data-color-2'),
    Failed: getColorVar('danger'),
    Opened: getColorVar('data-color-4'),
    'Link clicked': getColorVar('data-color-5'),
    Bounced: getColorVar('data-color-6'),
    'Bounce prevented': getColorVar('data-color-7'),
    'No email address': getColorVar('data-color-13'),
    'Frequency capped': getColorVar('data-color-8'),
    'Marked as spam': getColorVar('data-color-9'),
    Untracked: getColorVar('data-color-10'),
    Suspended: getColorVar('data-color-11'),
    Paused: getColorVar('data-color-12'),
    Skipped: getColorVar('data-color-2'),
    Success: getColorVar('success'),
    Failure: getColorVar('danger'),
    'Rate Limited': getColorVar('warning'),
    Triggered: getColorVar('blue'),
}

export const METRICS_BAD_WHEN_RISING = new Set<string>([
    'Failed',
    'Bounced',
    'Bounce prevented',
    'No email address',
    'Frequency capped',
    'Marked as spam',
    'Suspended',
    'Paused',
    'Skipped',
    'Failure',
    'Rate Limited',
])

export const WORKFLOW_SUMMARY_METRICS: Record<
    WorkflowSummaryMetric,
    {
        name: string
        description: string
        color: string
        metricNames: string[]
    }
> = {
    in_progress: {
        name: 'Workflows in progress',
        description: 'Total number of workflow runs currently in progress',
        color: METRIC_COLORS['Workflows in progress'],
        metricNames: ['in_progress'],
    },
    started: {
        name: 'Workflows started',
        description: 'Total number of workflow runs started',
        color: METRIC_COLORS['Workflows started'],
        metricNames: ['triggered'],
    },
    persons_messaged: {
        name: 'Emails sent',
        description: 'Total number of emails attempted to be sent by this workflow',
        color: METRIC_COLORS['Emails sent'],
        metricNames: ['email_sent'],
    },
    completed: {
        name: 'Workflows completed',
        description:
            'Total number of workflow runs that finished — whether they reached the end of the workflow or exited early (for example, by meeting the conversion goal on an exit-on-conversion workflow). This may include runs that began before the selected date range but finished within it.',
        color: METRIC_COLORS['Workflows completed'],
        metricNames: ['succeeded'],
    },
    converted: {
        name: 'Workflows converted',
        description:
            'Total number of conversions recorded for this workflow. A conversion is counted when a person matches the workflow’s conversion goal (property- or event-based), regardless of whether the workflow is set to exit on conversion.',
        color: METRIC_COLORS['Workflows converted'],
        metricNames: ['conversion'],
    },
}

export const WORKFLOW_EMAIL_METRICS: Record<
    EmailMetric,
    { name: string; description: string; color: string; metricNames: string[] }
> = {
    email_sent: {
        name: 'Sent',
        description: 'Total number of emails sent to recipients',
        color: METRIC_COLORS['Sent'],
        metricNames: ['email_sent'],
    },
    email_delivered: {
        name: 'Delivered',
        description:
            "Total number of emails that were successfully delivered to the recipient's inbox. This is confirmed by the recipient's mail server accepting the email.",
        color: METRIC_COLORS['Delivered'],
        metricNames: ['email_delivered'],
    },
    email_failed: {
        name: 'Failed',
        description:
            'Total number of emails that could not be sent. This covers a failed call to the email provider, a template that did not render, a message the provider rejected for containing a virus, and a misconfigured email step, such as a sender that no longer exists or a domain that is not verified.',
        color: METRIC_COLORS['Failed'],
        metricNames: ['email_failed'],
    },
    email_opened: {
        name: 'Opened',
        description:
            'Total number of emails opened. Untracked sends can never record an open, so compare opens against sent minus untracked.',
        color: METRIC_COLORS['Opened'],
        metricNames: ['email_opened'],
    },
    email_link_clicked: {
        name: 'Link clicked',
        description:
            'Total number of times links in emails were clicked. Untracked sends can never record a click, so compare clicks against sent minus untracked.',
        color: METRIC_COLORS['Link clicked'],
        metricNames: ['email_link_clicked'],
    },
    email_bounced: {
        name: 'Bounced',
        description: 'Total number of emails that bounced',
        color: METRIC_COLORS['Bounced'],
        metricNames: ['email_bounced'],
    },
    email_bounce_prevented: {
        name: 'Bounce prevented',
        description:
            'Total number of emails that were not sent because pre-send validation predicted a hard bounce: the address was malformed or its domain has no mail servers. These sends are skipped before they can hurt deliverability and are not billed.',
        color: METRIC_COLORS['Bounce prevented'],
        metricNames: ['email_bounce_prevented'],
    },
    email_missing_recipient: {
        name: 'No email address',
        description:
            'Total number of emails that were not sent because the recipient had no email address, for example a person without an email property. Add a filter so only people with an email address reach the step. These sends are not billed.',
        color: METRIC_COLORS['No email address'],
        metricNames: ['email_missing_recipient'],
    },
    message_frequency_capped: {
        name: 'Frequency capped',
        description:
            'Total number of emails that were not sent because the person already got the most marketing messages the project allows in the cap window. When the project holds capped emails, an email counts here only if no slot opened before the hold ended. The workflow moves on to the next step. Change the cap under Project settings > Workflows > Frequency cap.',
        color: METRIC_COLORS['Frequency capped'],
        metricNames: ['message_frequency_capped'],
    },
    email_blocked: {
        name: 'Marked as spam',
        description:
            'Total number of emails recipients reported as spam, counted from mailbox provider feedback reports. Gmail does not send these reports, so a Gmail user marking an email as spam is not counted here, and no metric shows whether a message landed in the spam folder.',
        color: METRIC_COLORS['Marked as spam'],
        metricNames: ['email_blocked'],
    },
    email_untracked: {
        name: 'Untracked',
        description:
            'Total number of emails sent without open/click tracking, because tracking was turned off on the step or the recipient has not consented. These sends can never record opens or clicks, so subtract them from sent when judging engagement.',
        color: METRIC_COLORS['Untracked'],
        metricNames: ['email_untracked'],
    },
    email_suspended: {
        name: 'Suspended',
        description:
            'Total number of emails that were not sent because email sending is suspended for this project. Contact support to get sending re-enabled.',
        color: METRIC_COLORS['Suspended'],
        metricNames: ['email_suspended'],
    },
    email_paused: {
        name: 'Paused',
        description:
            "Total number of emails that were not sent because this workflow's email is paused. Sending pauses automatically when a workflow's spam complaint or hard bounce rate gets high enough to hurt delivery. Clean up the audience, then resume sending from this workflow's page.",
        color: METRIC_COLORS['Paused'],
        metricNames: ['email_paused'],
    },
}

export const WORKFLOW_PUSH_METRICS: Record<
    PushMetric,
    { name: string; description: string; color: string; metricNames: string[] }
> = {
    push_sent: {
        name: 'Sent',
        description:
            'Total number of push notifications accepted by the provider (FCM or APNs) for delivery. The provider accepting a notification does not guarantee the device displayed it.',
        color: METRIC_COLORS['Sent'],
        metricNames: ['push_sent'],
    },
    push_skipped: {
        name: 'Skipped',
        description:
            'Total number of recipients skipped because they had no registered device token, or their token was reported dead by the provider (for example, the app was uninstalled) and removed.',
        color: METRIC_COLORS['Skipped'],
        metricNames: ['push_skipped'],
    },
    push_failed: {
        name: 'Failed',
        description:
            'Total number of push notifications that could not be sent — for example invalid credentials, a rejected payload, or a provider outage after retries.',
        color: METRIC_COLORS['Failed'],
        metricNames: ['push_failed'],
    },
    push_opened: {
        name: 'Opened',
        description:
            'Total number of push notifications a recipient opened, captured by the mobile SDK when the user taps the notification. Requires the SDK open-tracking integration in your app.',
        color: METRIC_COLORS['Opened'],
        metricNames: ['push_opened'],
    },
}

export const EMAIL_METRIC_INVOCATION_FILTERS: Partial<
    Record<EmailMetricName, { search: string; levels: LogEntryLevel[] }>
> = {
    email_bounced: { search: 'bounce', levels: ['WARN', 'ERROR'] },
    email_bounced_hard: { search: 'Permanent bounce', levels: ['ERROR'] },
    email_bounced_transient: { search: 'Transient bounce', levels: ['WARN'] },
    email_bounced_undetermined: { search: 'Undetermined bounce', levels: ['WARN'] },
    email_bounce_prevented: { search: 'Skipping send', levels: ['INFO'] },
    email_missing_recipient: { search: 'has no email address', levels: ['WARN'] },
    message_frequency_capped: { search: 'reached the frequency cap', levels: ['INFO'] },
    email_blocked: { search: 'Complaint', levels: ['WARN', 'ERROR'] },
    email_suspended: { search: 'for this project', levels: ['WARN'] },
    email_paused: { search: 'Skipping send', levels: ['ERROR'] },
}

export function buildEmailMetricInvocationSearchParams(
    metricKey: EmailMetricName,
    dateFrom: string,
    dateTo: string
): Record<string, string> | null {
    const filter = EMAIL_METRIC_INVOCATION_FILTERS[metricKey]
    if (!filter) {
        return null
    }
    return buildHogInvocationsSearchParams({
        date_from: dateFrom,
        date_to: dateTo,
        search: filter.search,
        log_levels: filter.levels,
    })
}

const SUMMARY_METRIC_KEYS = (Object.keys(WORKFLOW_SUMMARY_METRICS) as WorkflowSummaryMetric[]).filter(
    (key) => key !== 'in_progress'
)

const EMAIL_METRICS: EmailMetricName[] = [
    'email_sent',
    'email_delivered',
    'email_opened',
    'email_failed',
    'email_link_clicked',
    'email_bounced',
    'email_bounced_hard',
    'email_bounced_transient',
    'email_bounced_undetermined',
    'email_bounce_prevented',
    'email_missing_recipient',
    'email_blocked',
    'email_untracked',
    'email_suspended',
    'email_paused',
    'message_frequency_capped',
    'email_sandbox_blocked',
]

export const SANDBOX_EMAIL_METRICS: Record<string, EmailMetricName> = {
    email_sandbox_sent: 'email_sent',
    email_sandbox_delivered: 'email_delivered',
    email_sandbox_failed: 'email_failed',
    email_sandbox_bounced: 'email_bounced',
    email_sandbox_complained: 'email_blocked',
}

const EMAIL_SENT_METRIC_NAMES = [
    'email_sent',
    ...Object.keys(SANDBOX_EMAIL_METRICS).filter((name) => SANDBOX_EMAIL_METRICS[name] === 'email_sent'),
]

const PUSH_METRICS: PushMetric[] = ['push_sent', 'push_skipped', 'push_failed', 'push_opened']
const MESSAGE_TOTALS_LIMIT = 10_000

export interface WorkflowMetricsSummaryLogicProps {
    logicKey: string
    id: string
    appSourceId?: string
    overview?: boolean
    defaultRange?: Pick<AppMetricsCommonParams, 'dateFrom' | 'dateTo' | 'interval'>
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowMetricsSummaryLogicValues {
    appMetricsTrends: AppMetricsTimeSeriesResponse | null // appMetricsLogic
    appMetricsTrendsLoading: boolean // appMetricsLogic
    completedLoading: boolean // appMetricsLogic
    completedTrends: AppMetricsTimeSeriesResponse | null // appMetricsLogic
    currentTeam: TeamPublicType | TeamType | null // appMetricsLogic
    getCompletedSingleTrendSeries: (name: string, previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null // appMetricsLogic
    getDateRangeAbsolute: () => {
        dateFrom: Dayjs
        dateTo: Dayjs
        diffMs: number
    } // appMetricsLogic
    getSingleTrendSeries: (name: string, previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null // appMetricsLogic
    params: Partial<AppMetricsCommonParams> // appMetricsLogic
    originalWorkflow: HogFlow | null // workflowLogic
    workflow: HogFlow // workflowLogic
    conversionRate: number
    conversionStats: {
        conversions: number
        started: number
    }
    conversionStatsFailed: boolean
    conversionStatsLoading: boolean
    convertedUsersUrl: string
    emailActions: EmailStepAction[]
    emailLinkTotalsByActionId: Record<string, EmailLinkRow[]>
    emailLinkTotalsByActionIdLoading: boolean
    emailMetricsRows: EmailMetricRow[]
    emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>
    emailTotalsByActionIdLoading: boolean
    getSentSummarySeries: (previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null
    hasConversionGoal: boolean
    inProgressTotal: number
    inProgressTotalLoading: boolean
    loading: boolean
    messageTotalsFailed: boolean
    messagingChannels: {
        hasEmail: boolean
        hasPush: boolean
    }
    metricNameBySummaryMetric: Record<WorkflowSummaryMetric, string>
    pushActions: ({
        config: {
            inputs: Record<
                string,
                {
                    bytecode?: any
                    order?: number | undefined
                    secret?: boolean | undefined
                    templating?: 'hog' | 'liquid' | undefined
                    value: any
                }
            >
            message_category_id?: string | undefined
            message_category_type?: 'marketing' | 'transactional' | undefined
            sensitive?: boolean | undefined
            template_id: 'template-native-push'
            template_uuid?: string | undefined
        }
        created_at?: number | undefined
        description: string
        filters?:
            | {
                  actions?: any[] | undefined
                  events?: any[] | undefined
                  properties?: any[] | undefined
              }
            | null
            | undefined
        id: string
        name: string
        on_error?: 'abort' | 'continue' | null | undefined
        output_variable?:
            | {
                  key: string
                  label?: string | null | undefined
                  result_path?: string | null | undefined
                  spread?: boolean | null | undefined
              }
            | {
                  key: string
                  label?: string | null | undefined
                  result_path?: string | null | undefined
                  spread?: boolean | null | undefined
              }[]
            | null
            | undefined
        type: 'function_push'
        updated_at?: number | undefined
    } & Record<string, unknown>)[]
    pushMetricsRows: PushMetricRow[]
    pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>
    pushTotalsByActionIdLoading: boolean
    sentSummaryLabel: string
    sourceWorkflow: HogFlow
    summaryMetricKeys: WorkflowSummaryMetric[]
    workflowSummaryTrends: AppMetricsTimeSeriesResponse | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowMetricsSummaryLogicActions {
    loadAppMetricsTrendsSuccess: (
        appMetricsTrends: AppMetricsTimeSeriesResponse,
        payload?:
            | {
                  value: true
              }
            | undefined
    ) => {
        appMetricsTrends: AppMetricsTimeSeriesResponse
        payload?: {
            value: true
        }
    } // appMetricsLogic
    setParams: (params: Partial<AppMetricsCommonParams>) => {
        params: Partial<AppMetricsCommonParams>
    } // appMetricsLogic
    loadConversionStats: (_: any) => any
    loadConversionStatsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadConversionStatsSuccess: (
        conversionStats: {
            conversions: number
            started: number
        },
        payload?: any
    ) => {
        conversionStats: {
            conversions: number
            started: number
        }
        payload?: any
    }
    loadEmailLinkTotals: (_: any) => any
    loadEmailLinkTotalsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadEmailLinkTotalsSuccess: (
        emailLinkTotalsByActionId: Record<string, EmailLinkRow[]>,
        payload?: any
    ) => {
        emailLinkTotalsByActionId: Record<string, EmailLinkRow[]>
        payload?: any
    }
    loadEmailTotals: (_: any) => any
    loadEmailTotalsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadEmailTotalsSuccess: (
        emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>,
        payload?: any
    ) => {
        emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>
        payload?: any
    }
    loadInProgressTotal: (_: any) => any
    loadInProgressTotalFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadInProgressTotalSuccess: (
        inProgressTotal: number,
        payload?: any
    ) => {
        inProgressTotal: number
        payload?: any
    }
    loadPushTotals: (_: any) => any
    loadPushTotalsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadPushTotalsSuccess: (
        pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>,
        payload?: any
    ) => {
        pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>
        payload?: any
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowMetricsSummaryLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        sourceWorkflow: (workflow: HogFlow, originalWorkflow: HogFlow | null, arg: boolean | undefined) => HogFlow
        loading: (appMetricsTrendsLoading: boolean, completedLoading: boolean) => boolean
        emailActions: (sourceWorkflow: HogFlow) => EmailStepAction[]
        pushActions: (sourceWorkflow: HogFlow) => ({
            config: {
                inputs: Record<
                    string,
                    {
                        bytecode?: any
                        order?: number | undefined
                        secret?: boolean | undefined
                        templating?: 'hog' | 'liquid' | undefined
                        value: any
                    }
                >
                message_category_id?: string | undefined
                message_category_type?: 'marketing' | 'transactional' | undefined
                sensitive?: boolean | undefined
                template_id: 'template-native-push'
                template_uuid?: string | undefined
            }
            created_at?: number | undefined
            description: string
            filters?:
                | {
                      actions?: any[] | undefined
                      events?: any[] | undefined
                      properties?: any[] | undefined
                  }
                | null
                | undefined
            id: string
            name: string
            on_error?: 'abort' | 'continue' | null | undefined
            output_variable?:
                | {
                      key: string
                      label?: string | null | undefined
                      result_path?: string | null | undefined
                      spread?: boolean | null | undefined
                  }
                | {
                      key: string
                      label?: string | null | undefined
                      result_path?: string | null | undefined
                      spread?: boolean | null | undefined
                  }[]
                | null
                | undefined
            type: 'function_push'
            updated_at?: number | undefined
        } & Record<string, unknown>)[]
        messagingChannels: (
            sourceWorkflow: HogFlow,
            appMetricsTrends: AppMetricsTimeSeriesResponse | null
        ) => {
            hasEmail: boolean
            hasPush: boolean
        }
        sentSummaryLabel: (messagingChannels: { hasEmail: boolean; hasPush: boolean }) => string
        getSentSummarySeries: (
            getSingleTrendSeries: (name: string, previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null, // appMetricsLogic
            messagingChannels: {
                hasEmail: boolean
                hasPush: boolean
            }
        ) => (previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null
        metricNameBySummaryMetric: (
            appMetricsTrends: AppMetricsTimeSeriesResponse | null
        ) => Record<WorkflowSummaryMetric, string>
        conversionRate: (conversionStats: { conversions: number; started: number }) => number
        hasConversionGoal: (sourceWorkflow: HogFlow) => boolean
        convertedUsersUrl: (
            getDateRangeAbsolute: () => {
                dateFrom: Dayjs
                dateTo: Dayjs
                diffMs: number
            }, // appMetricsLogic
            arg: string
        ) => string
        workflowSummaryTrends: (
            appMetricsTrends: AppMetricsTimeSeriesResponse | null,
            completedTrends: AppMetricsTimeSeriesResponse | null,
            metricNameBySummaryMetric: Record<WorkflowSummaryMetric, string>,
            getCompletedSingleTrendSeries: (
                name: string,
                previousPeriod?: boolean
            ) => AppMetricsTimeSeriesResponse | null, // appMetricsLogic
            getSentSummarySeries: (previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null,
            sentSummaryLabel: string
        ) => AppMetricsTimeSeriesResponse | null
        emailMetricsRows: (
            emailActions: EmailStepAction[],
            emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>
        ) => EmailMetricRow[]
        pushMetricsRows: (
            pushActions: ({
                config: {
                    inputs: Record<
                        string,
                        {
                            bytecode?: any
                            order?: number | undefined
                            secret?: boolean | undefined
                            templating?: 'hog' | 'liquid' | undefined
                            value: any
                        }
                    >
                    message_category_id?: string | undefined
                    message_category_type?: 'marketing' | 'transactional' | undefined
                    sensitive?: boolean | undefined
                    template_id: 'template-native-push'
                    template_uuid?: string | undefined
                }
                created_at?: number | undefined
                description: string
                filters?:
                    | {
                          actions?: any[] | undefined
                          events?: any[] | undefined
                          properties?: any[] | undefined
                      }
                    | null
                    | undefined
                id: string
                name: string
                on_error?: 'abort' | 'continue' | null | undefined
                output_variable?:
                    | {
                          key: string
                          label?: string | null | undefined
                          result_path?: string | null | undefined
                          spread?: boolean | null | undefined
                      }
                    | {
                          key: string
                          label?: string | null | undefined
                          result_path?: string | null | undefined
                          spread?: boolean | null | undefined
                      }[]
                    | null
                    | undefined
                type: 'function_push'
                updated_at?: number | undefined
            } & Record<string, unknown>)[],
            pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>
        ) => PushMetricRow[]
    }
}

export type workflowMetricsSummaryLogicType = MakeLogicType<
    workflowMetricsSummaryLogicValues,
    workflowMetricsSummaryLogicActions,
    WorkflowMetricsSummaryLogicProps,
    workflowMetricsSummaryLogicMeta
>

export const workflowMetricsSummaryLogic = kea<workflowMetricsSummaryLogicType>([
    path(['products', 'workflows', 'frontend', 'Workflows', 'workflowMetricsSummaryLogic']),
    props({} as WorkflowMetricsSummaryLogicProps),
    key(({ logicKey }: WorkflowMetricsSummaryLogicProps) => logicKey),
    connect((props: WorkflowMetricsSummaryLogicProps) => ({
        values: [
            workflowLogic,
            ['workflow', 'originalWorkflow'],
            appMetricsLogic({ logicKey: props.logicKey }),
            [
                'appMetricsTrendsLoading',
                'appMetricsTrends',
                'getSingleTrendSeries',
                'params',
                'currentTeam',
                'getDateRangeAbsolute',
            ],
            appMetricsLogic({
                logicKey: completedLogicKey(props),
                loadOnMount: !props.overview,
                loadOnChanges: !props.overview,
                defaultParams: props.defaultRange,
                forceParams: {
                    appSource: 'hog_flow',
                    appSourceId: props.appSourceId ?? props.id,
                    instanceId: RUN_LEVEL_INSTANCE_ID,
                    metricName: 'succeeded',
                    breakdownBy: 'metric_name' as const,
                },
            }),
            [
                'appMetricsTrendsLoading as completedLoading',
                'appMetricsTrends as completedTrends',
                'getSingleTrendSeries as getCompletedSingleTrendSeries',
            ],
        ],
        actions: [appMetricsLogic({ logicKey: props.logicKey }), ['setParams', 'loadAppMetricsTrendsSuccess']],
    })),
    loaders(({ values }) => ({
        emailTotalsByActionId: [
            {} as Record<string, Partial<Record<EmailMetricName, number>>>,
            {
                loadEmailTotals: async (_, breakpoint) => {
                    await breakpoint(10)
                    const dateRange = values.getDateRangeAbsolute()
                    const request: AppMetricsTotalsRequest = {
                        appSource: values.params.appSource,
                        appSourceId: values.params.appSourceId,
                        breakdownBy: ['instance_id', 'metric_name'],
                        metricName: [...EMAIL_METRICS, ...Object.keys(SANDBOX_EMAIL_METRICS)],
                        limit: MESSAGE_TOTALS_LIMIT,
                        dateFrom: dateRange.dateFrom.toISOString(),
                        dateTo: dateRange.dateTo.toISOString(),
                    }

                    const totalsResponse = await loadAppMetricsTotals(request, values.currentTeam?.timezone ?? 'UTC')
                    await breakpoint(10)

                    return mapEmailMetricsToActions(totalsResponse)
                },
            },
        ],
        emailLinkTotalsByActionId: [
            {} as Record<string, EmailLinkRow[]>,
            {
                loadEmailLinkTotals: async (_, breakpoint) => {
                    await breakpoint(10)
                    const dateRange = values.getDateRangeAbsolute()
                    const request: AppMetricsTotalsRequest = {
                        appSource: values.params.appSource,
                        appSourceId: values.params.appSourceId,
                        breakdownBy: ['instance_id'],
                        metricName: [EMAIL_LINK_METRIC_NAME],
                        limit: EMAIL_LINK_TOTALS_LIMIT,
                        dateFrom: dateRange.dateFrom.toISOString(),
                        dateTo: dateRange.dateTo.toISOString(),
                    }

                    const totalsResponse = await loadAppMetricsTotals(request, values.currentTeam?.timezone ?? 'UTC')
                    await breakpoint(10)

                    return parseEmailLinkTotals(totalsResponse)
                },
            },
        ],
        pushTotalsByActionId: [
            {} as Record<string, Partial<Record<PushMetric, number>>>,
            {
                loadPushTotals: async (_, breakpoint) => {
                    await breakpoint(10)
                    const dateRange = values.getDateRangeAbsolute()
                    const request: AppMetricsTotalsRequest = {
                        appSource: values.params.appSource,
                        appSourceId: values.params.appSourceId,
                        breakdownBy: ['instance_id', 'metric_name'],
                        metricName: [...PUSH_METRICS],
                        limit: MESSAGE_TOTALS_LIMIT,
                        dateFrom: dateRange.dateFrom.toISOString(),
                        dateTo: dateRange.dateTo.toISOString(),
                    }

                    const totalsResponse = await loadAppMetricsTotals(request, values.currentTeam?.timezone ?? 'UTC')
                    await breakpoint(10)

                    return mapPushMetricsToActions(totalsResponse)
                },
            },
        ],
        conversionStats: [
            { conversions: 0, started: 0 } as {
                conversions: number
                started: number
            },
            {
                loadConversionStats: async (_, breakpoint) => {
                    await breakpoint(10)
                    const timezone = values.currentTeam?.timezone ?? 'UTC'
                    const dateRange = values.getDateRangeAbsolute()
                    const baseRequest: AppMetricsTotalsRequest = {
                        appSource: values.params.appSource,
                        appSourceId: values.params.appSourceId,
                        breakdownBy: ['metric_name'],
                        ...conversionRateQuery(dateRange.dateFrom, dateRange.dateTo),
                    }
                    const [conversionResponse, startedResponse] = await Promise.all([
                        loadAppMetricsTotals(baseRequest, timezone),
                        loadAppMetricsTotals({ ...baseRequest, metricName: ['triggered'] }, timezone),
                    ])
                    await breakpoint(10)

                    const conversions = Object.values(conversionResponse).reduce((sum, r) => sum + r.total, 0)
                    const started = Object.values(startedResponse).reduce((sum, r) => sum + r.total, 0)
                    return { conversions, started }
                },
            },
        ],
        inProgressTotal: [
            0,
            {
                loadInProgressTotal: async (_, breakpoint) => {
                    await breakpoint(10)
                    const timezone = values.currentTeam?.timezone ?? 'UTC'
                    const dateFrom = dayjs().tz(timezone).subtract(30, 'day').toISOString()
                    const request: AppMetricsTotalsRequest = {
                        appSource: values.params.appSource,
                        appSourceId: values.params.appSourceId,
                        breakdownBy: ['metric_name'],
                        metricName: ['triggered'],
                        dateFrom,
                        dateTo: dayjs().tz(timezone).toISOString(),
                    }
                    const triggeredResponse = await loadAppMetricsTotals(request, timezone)
                    await breakpoint(10)

                    const completedRequest: AppMetricsTotalsRequest = {
                        ...request,
                        instanceId: RUN_LEVEL_INSTANCE_ID,
                        metricName: ['succeeded'],
                    }
                    const completedResponse = await loadAppMetricsTotals(completedRequest, timezone)
                    await breakpoint(10)

                    const triggered = Object.values(triggeredResponse).reduce((sum, r) => sum + r.total, 0)
                    const completed = Object.values(completedResponse).reduce((sum, r) => sum + r.total, 0)
                    return Math.max(0, triggered - completed)
                },
            },
        ],
    })),
    reducers({
        messageTotalsFailed: [
            false,
            {
                loadEmailTotalsFailure: () => true,
                loadPushTotalsFailure: () => true,
                loadEmailTotals: () => false,
                loadPushTotals: () => false,
            },
        ],
        conversionStatsFailed: [
            false,
            {
                loadConversionStatsFailure: () => true,
                loadConversionStats: () => false,
            },
        ],
    }),
    selectors({
        sourceWorkflow: [
            (s) => [s.workflow, s.originalWorkflow, (_, p: WorkflowMetricsSummaryLogicProps) => p.overview],
            (workflow: HogFlow, originalWorkflow: HogFlow | null, overview: boolean | undefined): HogFlow =>
                overview && originalWorkflow ? originalWorkflow : workflow,
        ],

        loading: [
            (s) => [s.appMetricsTrendsLoading, s.completedLoading],
            (appMetricsTrendsLoading: boolean, completedLoading: boolean) =>
                appMetricsTrendsLoading || completedLoading,
        ],

        emailActions: [
            (s) => [s.sourceWorkflow],
            (workflow: import('./hogflows/types').HogFlow) => workflow.actions.filter(isEmailStep),
        ],

        pushActions: [
            (s) => [s.sourceWorkflow],
            (workflow: import('./hogflows/types').HogFlow) => workflow.actions.filter(isPushAction),
        ],

        messagingChannels: [
            (s) => [s.sourceWorkflow, s.appMetricsTrends],
            (
                workflow: import('./hogflows/types').HogFlow,
                appMetricsTrends: AppMetricsTimeSeriesResponse | null
            ): { hasEmail: boolean; hasPush: boolean } => {
                const observed = detectMessagingChannels(appMetricsTrends)
                return {
                    hasEmail: workflow.actions.some(isEmailStep) || observed.hasEmail,
                    hasPush: workflow.actions.some(isPushAction) || observed.hasPush,
                }
            },
        ],

        sentSummaryLabel: [
            (s) => [s.messagingChannels],
            (messagingChannels: { hasEmail: boolean; hasPush: boolean }): string => channelSentLabel(messagingChannels),
        ],

        getSentSummarySeries: [
            (s) => [s.getSingleTrendSeries, s.messagingChannels],
            (
                getSingleTrendSeries: (name: string, previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null,
                messagingChannels: { hasEmail: boolean; hasPush: boolean }
            ) =>
                (previousPeriod: boolean = false): AppMetricsTimeSeriesResponse | null =>
                    buildSentSummarySeries(getSingleTrendSeries, messagingChannels, previousPeriod),
        ],

        metricNameBySummaryMetric: [
            (s) => [s.appMetricsTrends],
            (appMetricsTrends: AppMetricsTimeSeriesResponse | null): Record<WorkflowSummaryMetric, string> =>
                SUMMARY_METRIC_KEYS.reduce(
                    (acc, metricKey) => {
                        const metric = WORKFLOW_SUMMARY_METRICS[metricKey]
                        acc[metricKey] =
                            metric.metricNames.find((name) =>
                                appMetricsTrends?.series.some((series: { name: string }) => series.name === name)
                            ) ?? metric.metricNames[0]
                        return acc
                    },
                    {} as Record<WorkflowSummaryMetric, string>
                ),
        ],

        summaryMetricKeys: [() => [], (): WorkflowSummaryMetric[] => SUMMARY_METRIC_KEYS],

        conversionRate: [
            (s) => [s.conversionStats],
            ({ conversions, started }): number => (started > 0 ? conversions / started : 0),
        ],

        hasConversionGoal: [
            (s) => [s.sourceWorkflow],
            (workflow: import('./hogflows/types').HogFlow): boolean => {
                const filters = workflow.conversion?.filters
                const hasPropertyGoal = Array.isArray(filters) && filters.length > 0
                const hasEventGoal = (workflow.conversion?.events?.length ?? 0) > 0
                return hasPropertyGoal || hasEventGoal
            },
        ],

        convertedUsersUrl: [
            (s) => [s.getDateRangeAbsolute, (_, p: WorkflowMetricsSummaryLogicProps) => p.id],
            (
                getDateRangeAbsolute: () => {
                    dateFrom: import('lib/dayjs').Dayjs
                    dateTo: import('lib/dayjs').Dayjs
                    diffMs: number
                },
                id: string
            ): string => {
                const { dateFrom, dateTo } = getDateRangeAbsolute()
                const source: EventsQuery = {
                    kind: NodeKind.EventsQuery,
                    select: defaultDataTableColumns(NodeKind.EventsQuery),
                    orderBy: ['timestamp DESC'],
                    event: CONVERSION_EVENT,
                    after: dateFrom.toISOString(),
                    before: dateTo.toISOString(),
                    properties: [
                        {
                            type: PropertyFilterType.Event,
                            key: '$workflow_id',
                            operator: PropertyOperator.Exact,
                            value: id,
                        },
                    ],
                }
                const query: DataTableNode = {
                    kind: NodeKind.DataTableNode,
                    full: true,
                    source,
                    propertiesViaUrl: true,
                    showSavedQueries: true,
                    showPersistentColumnConfigurator: true,
                }
                return combineUrl(urls.activity(ActivityTab.ExploreEvents), {}, { q: query }).url
            },
        ],
    }),

    selectors({
        workflowSummaryTrends: [
            (s) => [
                s.appMetricsTrends,
                s.completedTrends,
                s.metricNameBySummaryMetric,
                s.getCompletedSingleTrendSeries,
                s.getSentSummarySeries,
                s.sentSummaryLabel,
            ],
            (
                appMetricsTrends: AppMetricsTimeSeriesResponse | null,
                completedTrends: AppMetricsTimeSeriesResponse | null,
                metricNameBySummaryMetric: Record<WorkflowSummaryMetric, string>,
                getCompletedSingleTrendSeries: (
                    name: string,
                    previousPeriod?: boolean
                ) => AppMetricsTimeSeriesResponse | null,
                getSentSummarySeries: (previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null,
                sentSummaryLabel: string
            ): AppMetricsTimeSeriesResponse | null => {
                const source = appMetricsTrends ?? completedTrends
                if (!source) {
                    return null
                }

                const labels = source.labels
                const zero = (): number[] => Array.from({ length: labels.length }, () => 0)
                const seriesFor = (metricName: string): number[] =>
                    appMetricsTrends?.series.find((x: { name: string }) => x.name === metricName)?.values ?? zero()
                const completedValues = getCompletedSingleTrendSeries('succeeded')?.series[0]?.values ?? zero()

                return {
                    ...source,
                    series: SUMMARY_METRIC_KEYS.flatMap((summaryMetric) => {
                        if (summaryMetric === 'completed') {
                            return [{ name: WORKFLOW_SUMMARY_METRICS.completed.name, values: completedValues }]
                        }

                        if (summaryMetric === 'persons_messaged') {
                            return getSentSummarySeries()?.series ?? [{ name: sentSummaryLabel, values: zero() }]
                        }

                        return [
                            {
                                name: WORKFLOW_SUMMARY_METRICS[summaryMetric].name,
                                values: seriesFor(metricNameBySummaryMetric[summaryMetric]),
                            },
                        ]
                    }),
                }
            },
        ],

        emailMetricsRows: [
            (s) => [s.emailActions, s.emailTotalsByActionId],
            (
                emailActions: EmailStepAction[],
                emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>
            ): EmailMetricRow[] => buildEmailMetricRows(emailActions, emailTotalsByActionId),
        ],

        pushMetricsRows: [
            (s) => [s.pushActions, s.pushTotalsByActionId],
            (
                pushActions: ({
                    config: {
                        inputs: Record<
                            string,
                            {
                                bytecode?: any
                                order?: number | undefined
                                secret?: boolean | undefined
                                templating?: 'hog' | 'liquid' | undefined
                                value: any
                            }
                        >
                        message_category_id?: string | undefined
                        message_category_type?: 'marketing' | 'transactional' | undefined
                        template_id: 'template-native-push'
                        template_uuid?: string | undefined
                    }
                    created_at?: number | undefined
                    description: string
                    filters?:
                        | {
                              actions?: any[] | undefined
                              events?: any[] | undefined
                              properties?: any[] | undefined
                          }
                        | null
                        | undefined
                    id: string
                    name: string
                    on_error?: 'abort' | 'continue' | null | undefined
                    output_variable?:
                        | {
                              key: string
                              label?: string | null | undefined
                              result_path?: string | null | undefined
                              spread?: boolean | null | undefined
                          }
                        | {
                              key: string
                              label?: string | null | undefined
                              result_path?: string | null | undefined
                              spread?: boolean | null | undefined
                          }[]
                        | null
                        | undefined
                    type: 'function_push'
                    updated_at?: number | undefined
                } & Record<string, unknown>)[],
                pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>
            ): PushMetricRow[] => buildPushMetricRows(pushActions, pushTotalsByActionId),
        ],
    }),

    afterMount(({ actions, props }) => {
        actions.loadEmailTotals({})
        actions.loadPushTotals({})
        actions.loadConversionStats({})
        if (!props.overview) {
            actions.loadEmailLinkTotals({})
            actions.loadInProgressTotal({})
        }
    }),

    listeners(({ actions, values, props }) => ({
        setParams: () => {
            actions.loadEmailTotals({})
            actions.loadPushTotals({})
            actions.loadConversionStats({})
            if (props.overview) {
                return
            }
            appMetricsLogic({ logicKey: completedLogicKey(props) }).actions.setParams({
                interval: values.params.interval,
                dateFrom: values.params.dateFrom,
                dateTo: values.params.dateTo,
            })
            actions.loadEmailLinkTotals({})
        },
    })),
])

function completedLogicKey(props: WorkflowMetricsSummaryLogicProps): string {
    return `workflow-completed-${props.overview ? 'overview-' : ''}${props.appSourceId ?? props.id}`
}

function subtractSeriesValues(minuend: number[] | undefined, subtrahend: number[] | undefined, size: number): number[] {
    return Array.from({ length: size }, (_, index) => Math.max(0, (minuend?.[index] ?? 0) - (subtrahend?.[index] ?? 0)))
}

export function buildSentSummarySeries(
    getSingleTrendSeries: (name: string, previousPeriod?: boolean) => AppMetricsTimeSeriesResponse | null,
    messagingChannels: { hasEmail: boolean; hasPush: boolean },
    previousPeriod?: boolean
): AppMetricsTimeSeriesResponse | null {
    const emailSeries = sumSeries(
        EMAIL_SENT_METRIC_NAMES.map((name) => getSingleTrendSeries(name, previousPeriod)),
        'Emails sent'
    )
    const pushSeries = withDisplayName(getSingleTrendSeries('push_sent', previousPeriod), 'Push notifications sent')
    if (!messagingChannels.hasEmail || !messagingChannels.hasPush) {
        return messagingChannels.hasPush ? pushSeries : emailSeries
    }
    const source = emailSeries ?? pushSeries
    if (!source) {
        return null
    }
    return {
        ...source,
        series: [
            { name: 'Emails sent', values: emailSeries?.series[0]?.values ?? [] },
            { name: 'Push notifications sent', values: pushSeries?.series[0]?.values ?? [] },
        ],
    }
}

export function withDisplayName(
    series: AppMetricsTimeSeriesResponse | null,
    displayName: string
): AppMetricsTimeSeriesResponse | null {
    if (!series) {
        return null
    }

    return {
        ...series,
        series: series.series.map((item) => ({
            ...item,
            name: displayName,
        })),
    }
}

export function sumSeries(
    parts: (AppMetricsTimeSeriesResponse | null)[],
    displayName: string
): AppMetricsTimeSeriesResponse | null {
    const present = parts.filter((part): part is AppMetricsTimeSeriesResponse => !!part)
    if (present.length === 0) {
        return null
    }
    const source = present[0]
    return {
        ...source,
        series: [
            {
                name: displayName,
                values: source.labels.map((_, index) =>
                    present.reduce((sum, part) => sum + (part.series[0]?.values[index] ?? 0), 0)
                ),
            },
        ],
    }
}

export function estimateDeliveries(sent: number[], bounced: number[]): number[] {
    const values = sent.map((count, index) => count - (bounced[index] ?? 0))
    let debt = 0
    for (let index = values.length - 1; index >= 0; index--) {
        const net = values[index] - debt
        values[index] = Math.max(0, net)
        debt = Math.max(0, -net)
    }
    for (let index = 0; debt > 0 && index < values.length; index++) {
        const taken = Math.min(values[index], debt)
        values[index] -= taken
        debt -= taken
    }
    return values
}

export function subtractSeries(
    minuendSeries: AppMetricsTimeSeriesResponse | null,
    subtrahendSeries: AppMetricsTimeSeriesResponse | null,
    displayName: string
): AppMetricsTimeSeriesResponse | null {
    const source = minuendSeries ?? subtrahendSeries
    if (!source) {
        return null
    }

    const labels = source.labels

    return {
        ...source,
        series: [
            {
                name: displayName,
                values: subtractSeriesValues(
                    minuendSeries?.series[0]?.values,
                    subtrahendSeries?.series[0]?.values,
                    labels.length
                ),
            },
        ],
    }
}

export function detectMessagingChannels(appMetricsTrends: AppMetricsTimeSeriesResponse | null): {
    hasEmail: boolean
    hasPush: boolean
} {
    return {
        hasEmail: !!appMetricsTrends?.series.some((x: { name: string }) => EMAIL_SENT_METRIC_NAMES.includes(x.name)),
        hasPush: !!appMetricsTrends?.series.some((x: { name: string }) => x.name === 'push_sent'),
    }
}

export function channelSentLabel({ hasEmail, hasPush }: { hasEmail: boolean; hasPush: boolean }): string {
    return hasEmail && hasPush ? 'Messages sent' : hasPush ? 'Push notifications sent' : 'Emails sent'
}

type EmailTotals = Partial<Record<EmailMetricName, number>>

function deliveredCount(totals: EmailTotals): number {
    return totals.email_delivered ?? Math.max(0, (totals.email_sent ?? 0) - (totals.email_bounced ?? 0))
}

export function buildEmailMetricRows(
    emailActions: { id: string; name: string }[],
    emailTotalsByActionId: Record<string, Partial<Record<EmailMetricName, number>>>
): EmailMetricRow[] {
    const currentRows = emailActions.map((action) =>
        toEmailMetricRow(action.id, action.name, emailTotalsByActionId[action.id] || {}, false)
    )
    const currentIds = new Set(emailActions.map((action) => action.id))
    const removedRows = Object.entries(emailTotalsByActionId)
        .filter(([actionId, totals]) => !currentIds.has(actionId) && hasEmailOnlyTotals(totals))
        .map(([actionId, totals]) => toEmailMetricRow(actionId, 'Removed email', totals, true))
    return [...currentRows, ...removedRows]
}

function hasEmailOnlyTotals(totals: Partial<Record<EmailMetricName, number>>): boolean {
    return Object.entries(totals).some(([metricName, total]) => metricName !== 'message_frequency_capped' && total > 0)
}

function toEmailMetricRow(
    id: string,
    email: string,
    totals: Partial<Record<EmailMetricName, number>>,
    removed: boolean
): EmailMetricRow {
    const sent = totals.email_sent ?? 0
    const bounced = totals.email_bounced ?? 0
    const markedAsSpam = totals.email_blocked ?? 0
    const untracked = totals.email_untracked ?? 0
    return {
        id,
        email,
        delivered: deliveredCount(totals),
        sent,
        opened: totals.email_opened ?? 0,
        linkClicked: totals.email_link_clicked ?? 0,
        bounced,
        bouncedHard: totals.email_bounced_hard ?? 0,
        bouncedSoft: totals.email_bounced_transient ?? 0,
        bouncedUnknown: totals.email_bounced_undetermined ?? 0,
        bouncePrevented: totals.email_bounce_prevented ?? 0,
        missingRecipient: totals.email_missing_recipient ?? 0,
        frequencyCapped: totals.message_frequency_capped ?? 0,
        markedAsSpam,
        sandboxBlocked: totals.email_sandbox_blocked ?? 0,
        untracked,
        trackedSends: Math.max(0, sent - untracked),
        removed,
    }
}

export function buildPushMetricRows(
    pushActions: { id: string; name: string }[],
    pushTotalsByActionId: Record<string, Partial<Record<PushMetric, number>>>
): PushMetricRow[] {
    return pushActions.map((action) => {
        const totals = pushTotalsByActionId[action.id] || {}
        return {
            id: action.id,
            push: action.name,
            sent: totals.push_sent ?? 0,
            skipped: totals.push_skipped ?? 0,
            failed: totals.push_failed ?? 0,
            opened: totals.push_opened ?? 0,
        }
    })
}

function mapEmailMetricsToActions(totalsResponse: AppMetricsTotalsResponse): Record<string, EmailTotals> {
    const bySender = new Map<string, { own: EmailTotals; sandbox: EmailTotals }>()

    Object.values(totalsResponse).forEach(({ total, breakdowns }) => {
        const [instanceId, recordedName] = breakdowns
        const metricName = SANDBOX_EMAIL_METRICS[recordedName] ?? recordedName
        if (!instanceId || !isEmailMetric(metricName)) {
            return
        }

        const senders = bySender.get(instanceId) ?? { own: {}, sandbox: {} }
        bySender.set(instanceId, senders)
        const totals = senders[recordedName in SANDBOX_EMAIL_METRICS ? 'sandbox' : 'own']
        totals[metricName] = (totals[metricName] ?? 0) + total
    })

    return Object.fromEntries(
        [...bySender].map(([instanceId, senders]) => [instanceId, combineSenders(senders.own, senders.sandbox)])
    )
}

function combineSenders(...senders: EmailTotals[]): EmailTotals {
    const combined: EmailTotals = {}
    senders.forEach((totals) =>
        Object.entries(totals).forEach(([name, value]) => {
            combined[name as EmailMetricName] = (combined[name as EmailMetricName] ?? 0) + (value ?? 0)
        })
    )
    combined.email_delivered = senders.reduce((sum, totals) => sum + deliveredCount(totals), 0)
    return combined
}

function isEmailMetric(metricName: string): metricName is EmailMetricName {
    return EMAIL_METRICS.includes(metricName as EmailMetricName)
}

function mapPushMetricsToActions(
    totalsResponse: AppMetricsTotalsResponse
): Record<string, Partial<Record<PushMetric, number>>> {
    const result: Record<string, Partial<Record<PushMetric, number>>> = {}

    Object.values(totalsResponse).forEach(({ total, breakdowns }) => {
        const [instanceId, metricName] = breakdowns
        if (!instanceId || !isPushMetric(metricName)) {
            return
        }

        result[instanceId] = result[instanceId] || {}
        result[instanceId][metricName] = total
    })

    return result
}

function isPushMetric(metricName: string): metricName is PushMetric {
    return PUSH_METRICS.includes(metricName as PushMetric)
}
