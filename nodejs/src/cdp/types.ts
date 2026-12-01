import { DateTime } from 'luxon'

import { VMState } from '@posthog/hogvm'

import { CyclotronInputType, CyclotronInvocationQueueParametersType } from '~/cdp/schema/cyclotron'
import { HogFlow } from '~/cdp/schema/hogflow'

import {
    ClickHouseTimestamp,
    ElementPropertyFilter,
    EventPropertyFilter,
    HogQLPropertyFilter,
    PersonPropertyFilter,
    Team,
} from '../types'
import type { PendingWake } from './services/cyclotron-v2/types'
import type { QueuedSend } from './services/hogflows/transactional-email'
import type { HogErrorClass } from './utils/hog-error-classification'
import type { RebuildableInputsSource } from './utils/rebuildable-inputs'

export type HogBytecode = any[]

export interface HogFunctionFilterBase {
    id: string | null
    name?: string | null
    order?: number
    properties?: (EventPropertyFilter | PersonPropertyFilter | ElementPropertyFilter | HogQLPropertyFilter)[]
}

export interface HogFunctionFilterEvent extends HogFunctionFilterBase {
    type: 'events'
    bytecode?: HogBytecode
}

export interface HogFunctionFilterAction extends HogFunctionFilterBase {
    type: 'actions'
    bytecode?: HogBytecode
}

export type HogFunctionFilter = HogFunctionFilterEvent | HogFunctionFilterAction

export type HogFunctionMasking = {
    ttl: number | null
    hash: string
    bytecode: HogBytecode
    threshold: number | null
}

export type HogFunctionFilterDataWarehouse = {
    table_name?: string
}

export interface HogFunctionFilters {
    source?: 'events' | 'internal-events' | 'person-updates' | 'data-warehouse-table' | 'data-warehouse-view'
    events?: HogFunctionFilterEvent[]
    actions?: HogFunctionFilterAction[]
    data_warehouse?: HogFunctionFilterDataWarehouse[]
    properties?: Record<string, any>[]
    filter_test_accounts?: boolean
    bytecode?: HogBytecode
    bytecode_error?: string
    bytecode_contract?: string
}

export type GroupType = {
    id: string
    type: string
    index: number
    url: string
    properties: Record<string, any>
}

export type CyclotronPerson = {
    id: string
    properties: Record<string, any>
    name: string
    url: string
    distinct_id?: string
}

export type HogFunctionInvocationGlobals = {
    project: {
        id: number
        name: string
        url: string
    }
    source?: {
        id?: string
        name: string
        url: string
    }
    event: {
        uuid: string
        event: string
        distinct_id: string
        properties: Record<string, unknown>
        elements_chain: string
        timestamp: string
        captured_at?: string | null

        url: string
    }
    person?: CyclotronPerson
    groups?: Record<string, GroupType>

    request?: {
        method: string
        headers: Record<string, string | undefined>
        query: Record<string, string | undefined>
        ip?: string
        body: Record<string, any>
        stringBody: string
    }

    unsubscribe_url?: string
    unsubscribe_url_one_click?: string

    actions?: HogFunctionInvocationActionVariables
    variables?: Record<string, any>
}

export type HogFunctionInvocationActionVariables = {
    [key: string]: { result: any; error?: any }
}

export type HogFunctionInvocationGlobalsWithInputs = HogFunctionInvocationGlobals & {
    inputs: Record<string, any>
}

export type HogFunctionFilterGlobals = {
    event: string
    uuid: string
    timestamp: string
    elements_chain: string
    elements_chain_href: string
    elements_chain_texts: string[]
    elements_chain_ids: string[]
    elements_chain_elements: string[]
    properties: Record<string, any>
    distinct_id: string

    person: {
        id: string
        properties: Record<string, any>
    } | null
    pdi: {
        distinct_id: string
        person_id: string
        person: {
            id: string
            properties: Record<string, any>
        }
    } | null

    $group_0: string | null
    $group_1: string | null
    $group_2: string | null
    $group_3: string | null
    $group_4: string | null

    group_0: {
        properties: Record<string, any>
    }
    group_1: {
        properties: Record<string, any>
    }
    group_2: {
        properties: Record<string, any>
    }
    group_3: {
        properties: Record<string, any>
    }
    group_4: {
        properties: Record<string, any>
    }

    variables: Record<string, any> | undefined
    cohort_ids?: number[]
}

export type MetricLogSource = 'hog_function' | 'hog_flow' | 'legacy_plugin'

export type LogEntryLevel = 'debug' | 'info' | 'warn' | 'error'

export type MinimalLogEntry = {
    timestamp: DateTime
    level: LogEntryLevel
    message: string
}

export type LogEntry = MinimalLogEntry & {
    team_id: number
    log_source: MetricLogSource
    log_source_id: string
    instance_id: string
}

export type LogEntrySerialized = Omit<LogEntry, 'timestamp'> & {
    timestamp: ClickHouseTimestamp
}

export type MinimalAppMetric = {
    team_id: number
    app_source_id: string
    instance_id?: string
    metric_kind: 'failure' | 'success' | 'other' | 'email' | 'sms' | 'push' | 'billing' | 'fetch'
    metric_name:
        | 'early_exit'
        | 'canceled'
        | 'triggered'
        | 'trigger_failed'
        | 'succeeded'
        | 'failed'
        | 'filtered'
        | 'disabled_temporarily'
        | 'disabled_permanently'
        | 'rate_limited'
        | 'masked'
        | 'audience_truncated'
        | 'filtering_failed'
        | 'inputs_failed'
        | 'missing_credential'
        | 'missing_addon'
        | 'fetch'
        | 'billable_invocation'
        | 'dropped'
        | 'budget_skipped'
        | 'email_queued'
        | 'email_sent'
        | 'email_delivered'
        | 'email_failed'
        | 'email_opened'
        | 'email_link_clicked'
        | 'email_link_clicked_by_link'
        | 'email_opened_by_person'
        | 'email_clicked_by_person'
        | 'email_bounced'
        | 'email_bounced_hard'
        | 'email_bounced_transient'
        | 'email_bounced_undetermined'
        | 'email_bounce_prevented'
        | 'message_frequency_capped'
        | 'message_frequency_cap_held'
        | 'message_frequency_cap_hold_ended'
        | 'email_suppressed'
        | 'email_opted_out'
        | 'email_missing_recipient'
        | 'email_suspended'
        | 'email_paused'
        | 'email_blocked'
        | 'email_unsubscribed'
        | 'email_untracked'
        | 'email_sending_limit_delayed'
        | 'email_sending_limit_delayed_over_1h'
        | 'email_sandbox_sent'
        | 'email_sandbox_failed'
        | 'email_sandbox_blocked'
        | 'email_sandbox_delivered'
        | 'email_sandbox_bounced'
        | 'email_sandbox_complained'
        | 'push_sent'
        | 'push_failed'
        | 'push_skipped'
        | 'push_opened'
        | 'quota_limited'
        | 'conversion'
        | 'conversion_by_start'
        | 'exited_workflow_changed'
        | 'redirected_workflow_changed'
    count: number
    timestamp?: DateTime
    app_source_version?: { id: string; version: number }
    prometheus_metric_name?: 'email_sender_unverified'
}

export type AppMetricType = MinimalAppMetric & {
    timestamp: ClickHouseTimestamp
    app_source: MetricLogSource
}

export type DeadLetterStep = 'parse' | 'lookup' | 'filter' | 'inputs' | 'process'

export type InvocationBuildFailure = {
    sourceId: string
    sourceKind: 'hog_function' | 'hog_flow'
    step: DeadLetterStep
    error: string
    errorClass?: HogErrorClass
}

export interface HogFunctionTiming {
    kind: 'hog' | 'async_function'
    duration_ms: number
}

export const CYCLOTRON_INVOCATION_JOB_QUEUES = [
    'hog',
    'hogoverflow',
    'hogdlq',
    'hogflow',
    'email',
    'emailsandbox',
] as const
export type CyclotronJobQueueKind = (typeof CYCLOTRON_INVOCATION_JOB_QUEUES)[number]

type QueueTraits =
    | { drainedByEmailWorker: true; fairDequeue: true }
    | { drainedByEmailWorker: false; fairDequeue: boolean }

export const QUEUE_TRAITS = {
    hog: { drainedByEmailWorker: false, fairDequeue: false },
    hogoverflow: { drainedByEmailWorker: false, fairDequeue: false },
    hogdlq: { drainedByEmailWorker: false, fairDequeue: false },
    hogflow: { drainedByEmailWorker: false, fairDequeue: false },
    email: { drainedByEmailWorker: true, fairDequeue: true },
    emailsandbox: { drainedByEmailWorker: false, fairDequeue: false },
} as const satisfies Record<CyclotronJobQueueKind, QueueTraits>

export type EmailQueueKind = {
    [Q in CyclotronJobQueueKind]: (typeof QUEUE_TRAITS)[Q]['drainedByEmailWorker'] extends true ? Q : never
}[CyclotronJobQueueKind]

export const EMAIL_QUEUES = CYCLOTRON_INVOCATION_JOB_QUEUES.filter(
    (queue): queue is EmailQueueKind => QUEUE_TRAITS[queue].drainedByEmailWorker
)
export const FAIR_DEQUEUE_QUEUES = CYCLOTRON_INVOCATION_JOB_QUEUES.filter((queue) => QUEUE_TRAITS[queue].fairDequeue)

export const CYCLOTRON_QUEUE_ROLES = { emailQueues: EMAIL_QUEUES, fairDequeueQueues: FAIR_DEQUEUE_QUEUES }

export function isEmailQueue(queue: string): queue is EmailQueueKind {
    return (EMAIL_QUEUES as readonly string[]).includes(queue)
}

type FieldsLeftAfterSealing = Pick<CyclotronJobInvocation, 'teamId' | 'functionId' | 'queue' | 'queueMetadata'>

export function emailQueueFor(_invocation: FieldsLeftAfterSealing): EmailQueueKind {
    return 'email'
}

export function queueToStore(invocation: CyclotronJobInvocation): CyclotronJobQueueKind {
    return isEmailQueue(invocation.queue) ? emailQueueFor(invocation) : invocation.queue
}

export const DEAD_LETTER_QUEUE = 'hogdlq' satisfies CyclotronJobQueueKind

export const CYCLOTRON_JOB_QUEUE_SOURCES = ['postgres', 'postgres-v2', 'kafka'] as const
export type CyclotronJobQueueSource = (typeof CYCLOTRON_JOB_QUEUE_SOURCES)[number]

export type CyclotronJobInvocation = {
    id: string
    teamId: Team['id']
    functionId: string
    parentRunId?: string | null
    state: Record<string, any> | null
    queue: CyclotronJobQueueKind
    queueParameters?: CyclotronInvocationQueueParametersType | null
    queuePriority: number
    queueScheduledAt?: DateTime
    queueCreatedAt?: DateTime
    queueDueAt?: DateTime
    queueMetadata?: Record<string, any> | null
    queueSource?: CyclotronJobQueueSource
    queueLockId?: string
    cancelRequestedAt?: DateTime
    sealed?: string
    stateUnreadable?: true
    pendingWake?: PendingWake
}

export type CyclotronJobInvocationResult<T extends CyclotronJobInvocation = CyclotronJobInvocation> = {
    invocation: T
    finished: boolean
    skipped?: boolean
    deliveredToRecipient?: boolean
    emailSendResult?: { status: 'accepted' | 'skipped' | 'failed'; reason?: string }
    parked?: boolean
    canceled?: boolean
    error?: any
    logs: MinimalLogEntry[]
    metrics: MinimalAppMetric[]
    capturedPostHogEvents: HogFunctionCapturedEvent[]
    warehouseWebhookPayloads: WarehouseWebhookPayload[]
    messageAssets: MessageAssetRow[]
    conversionWatchers: ConversionWatcherRow[]
    execResult?: unknown
}

export type PinnedConversionGoal = {
    properties?: any[]
    events?: any[][]
}

export type ConversionWatcherRow = {
    id: string
    team_id: number
    function_id: string
    run_id: string
    parent_run_id: string | null
    distinct_id: string | null
    person_id: string | null
    flow_version: number | null
    goal: PinnedConversionGoal
    created_at: Date
    expires_at: Date
}

export type CyclotronJobInvocationHogFunctionContext = {
    globals: HogFunctionInvocationGlobalsWithInputs
    vmState?: VMState
    timings: HogFunctionTiming[]
    attempts: number
    rerunAttempts?: number
    firstScheduledAt?: string
    actionId?: string
    sensitive?: boolean
    trackingEnabled?: boolean
    clickTrackingEnabled?: boolean
    actionStepCount?: number
    customerTaskIdempotencyVersion?: 1
    send?: QueuedSend
    scheduledAt?: string
    acceptedAt?: string
    renderedWorkflowVersion?: number
    inputsSource?: RebuildableInputsSource
    inputsOmitted?: true
}

export type SandboxEmailOutcome = {
    outcome: 'accepted' | 'skipped' | 'failed'
    reason?: string
    messageId?: string
    retries?: number
}

export type WorkflowStepResumeStatus = 'completed' | 'failed' | 'cancelled'

export type CyclotronJobInvocationHogFunction = CyclotronJobInvocation & {
    state: CyclotronJobInvocationHogFunctionContext
    hogFunction: HogFunctionType
}

export type CyclotronJobInvocationHogFlow = CyclotronJobInvocation & {
    state?: HogFlowInvocationContext
    hogFlow: HogFlow
    person?: CyclotronPerson
    groups?: HogFunctionInvocationGlobals['groups']
    filterGlobals: HogFunctionFilterGlobals
    refreshPerson?: () => Promise<{ person?: CyclotronPerson; filterGlobals: HogFunctionFilterGlobals }>
    loadPersonProperties?: (
        keys: string[]
    ) => Promise<{ person?: CyclotronPerson; filterGlobals: HogFunctionFilterGlobals }>
}

export type MessageOptOutRecord = {
    identifier: string
    categoryId: string
}

export type HogFlowInvocationContext = {
    event: HogFunctionInvocationGlobals['event']
    personId?: string
    accountAudience?: boolean
    personIdRepointed?: boolean
    personIdRepointVersion?: number
    flowVersion?: number
    messageOptOuts?: MessageOptOutRecord[]
    sensitive?: boolean
    triggerMetricPending?: boolean
    acceptedAt?: string
    actionStepCount: number
    customerTaskIdempotencyVersion?: 1
    currentAction?: {
        id: string
        startedAtTimestamp: number
        delayUntilAt?: string
        delayUntilUnresolved?: boolean
        cohortLookupAttempts?: number
        renderTimeoutAttempts?: number
        cohortLookupFailed?: boolean
        hogFunctionState?: CyclotronJobInvocationHogFunctionContext
        eventMatched?: boolean
        eventMatchedEvent?: string
        eventMatchedEventUuid?: string
        eventMatchedEventTimestamp?: string
        rekeyWake?: boolean
        anchorWake?: boolean
        recheckWake?: boolean
        parkedMaxWaitDuration?: string
        parkedConditionHash?: string
        routingOnlyReschedule?: boolean
        awaitingResume?: {
            key: string
            deadlineAt: string
            dispatch: Record<string, unknown>
            label?: string
            parkedAt?: string
        }
        resumeResult?: { key: string; status: WorkflowStepResumeStatus; result?: Record<string, unknown> }
        frequencyCapHoldDeadlineAt?: string
        sandboxEmail?: SandboxEmailOutcome
        sandboxEmailRetries?: number
        sandboxEmailUncertainSends?: number
    }
    conversionMatched?: boolean
    cohortTriggerConfirmed?: boolean
    conversionCounted?: boolean
    variables?: Record<string, any>
    send?: QueuedSend
    senderKind?: 'email_sandbox'
    scheduledAt?: string
    statusAt?: string
    rerunAttempts?: number
    firstScheduledAt?: string
}

export type HogFunctionInputSchemaType = {
    type:
        | 'string'
        | 'number'
        | 'boolean'
        | 'dictionary'
        | 'choice'
        | 'json'
        | 'integration'
        | 'integration_multi'
        | 'integration_field'
        | 'email'
        | 'native_email'
        | 'posthog_assignee'
        | 'posthog_ticket_tags'
        | 'posthog_business_hours'
        | 'push_subscription'
        | 'non_failure_status_codes'
        | 'customer_analytics_account_properties'
        | 'customer_analytics_account_relationships'
        | 'task_model'
        | 'task_repository'
        | 'task_mcp_installations'
        | 'signals_scout'
        | 'posthog_survey'
        | 'replay_vision_scan'
        | 'task_skills'
    key: string
    label?: string
    choices?: { value: string; label: string }[]
    searchable?: boolean
    required?: boolean
    default?: any
    secret?: boolean
    hidden?: boolean
    description?: string
    integration?: string
    integration_key?: string
    requires_field?: string
    integration_field?: string
    platform?: 'android' | 'ios'
    requiredScopes?: string
    templating?: boolean | 'hog' | 'liquid'
}

export type HogFunctionTypeType =
    | 'destination'
    | 'transformation'
    | 'transformation_log'
    | 'internal_destination'
    | 'source_webhook'
    | 'warehouse_source_webhook'
    | 'site_destination'
    | 'legacy_destination'

export const RERUNNABLE_HOG_FUNCTION_TYPES = new Set<HogFunctionTypeType>(['destination', 'internal_destination'])

export interface HogFunctionMappingType {
    name?: string | null
    inputs_schema?: HogFunctionInputSchemaType[]
    inputs?: Record<string, CyclotronInputType> | null
    filters?: HogFunctionFilters | null
}

export type HogFunctionType = {
    id: string
    type: HogFunctionTypeType
    team_id: number
    name: string
    enabled: boolean
    deleted: boolean
    hog: string
    bytecode: HogBytecode
    inputs_schema?: HogFunctionInputSchemaType[]
    inputs?: Record<string, CyclotronInputType | null>
    encrypted_inputs?: Record<string, CyclotronInputType>
    filters?: HogFunctionFilters | null
    mappings?: HogFunctionMappingType[] | null
    masking?: HogFunctionMasking | null
    template_id?: string
    execution_order?: number
    created_at: string
    updated_at: string
    metadata?: Record<string, any>
    batch_export_id?: string | null
}

export type HogFunctionMappingTemplate = HogFunctionMappingType & {
    name: string
    include_by_default?: boolean
    use_all_events_by_default?: boolean
}

export type HogFunctionTemplate = {
    status: 'stable' | 'alpha' | 'beta' | 'deprecated' | 'coming_soon' | 'hidden'
    free: boolean
    type: HogFunctionTypeType
    id: string
    name: string
    description: string
    code: string
    inputs_schema: HogFunctionInputSchemaType[]
    category: string[]
    filters?: HogFunctionFilters
    mappings?: HogFunctionMappingType[]
    mapping_templates?: HogFunctionMappingTemplate[]
    masking?: HogFunctionMasking
    icon_url?: string
    code_language: 'javascript' | 'hog'
}

export type HogFunctionTemplateCompiled = HogFunctionTemplate & {
    bytecode: HogBytecode
}

export type DBHogFunctionTemplate = {
    id: string
    template_id: string
    sha: string
    name: string
    inputs_schema: HogFunctionInputSchemaType[]
    bytecode: HogBytecode
    type: HogFunctionTypeType
    free: boolean
}

export type IntegrationType = {
    id: number
    team_id: number
    kind: 'slack' | 'email' | 'email_sandbox' | 'oauth' | 'firebase' | 'apns' | 'posthog'
    config: Record<string, any>
    sensitive_config: Record<string, any>
}

export type HogFunctionCapturedEvent = {
    team_id: number
    event: string
    distinct_id: string
    timestamp: string
    properties: Record<string, any>
}

export type WarehouseWebhookPayload = {
    team_id: number
    schema_id: string
    payload: Record<string, any>
}

export type MessageAssetRow = {
    team_id: number
    function_kind: 'hog_flow' | 'hog_function'
    function_id: string
    parent_run_id: string
    invocation_id: string
    action_id: string
    kind: 'email' | 'push'
    distinct_id: string
    person_id: string
    recipient: string
    subject: string
    status: 'sent'
    sent_at: string
    version: string
    is_deleted: 0 | 1
    html: string
}

export type Response = {
    status: number
    data: any
    content: string
    headers: Record<string, any>
}

export type NativeTemplate = Omit<HogFunctionTemplate, 'code' | 'code_language'> & {
    perform: (
        request: (
            url: string,
            options: {
                method?: 'POST' | 'GET' | 'PATCH' | 'PUT' | 'DELETE'
                headers: Record<string, any>
                json?: any
                body?: string | URLSearchParams
                throwHttpErrors?: boolean
                searchParams?: Record<string, any>
            }
        ) => Promise<Response>,
        inputs: Record<string, any>
    ) => Promise<any> | any
}
