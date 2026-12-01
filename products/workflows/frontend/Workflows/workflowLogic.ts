import {
    MakeLogicType,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
} from 'kea'
import { DeepPartialMap, ValidationErrorType, forms } from 'kea-forms'
import type { DeepPartial, FieldName } from 'kea-forms'
import { lazyLoaders, loaders } from 'kea-loaders'
import { beforeUnload, router } from 'kea-router'
import { subscriptions } from 'kea-subscriptions'
import posthog from 'posthog-js'

import { LemonDialog } from '@posthog/lemon-ui'

import api, { ApiConfig, ApiError } from 'lib/api'
import { CyclotronJobInputsValidation } from 'lib/components/CyclotronJob/CyclotronJobInputsValidation'
import { tryShowMCPHint } from 'lib/components/MCPHint/mcpHintLogic'
import { SetupTaskId, globalSetupLogic } from 'lib/components/ProductSetup'
import { FEATURE_FLAGS } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { type FeatureFlagsSet, featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { objectsEqual } from 'lib/utils/objects'
import { sanitizeInputs } from 'scenes/hog-functions/configuration/hogFunctionConfigurationLogic'
import { selectedSenderIds } from 'scenes/hog-functions/email-templater/emailSenderFields'
import { emailTemplaterLogic, latestEmailEditSaved } from 'scenes/hog-functions/email-templater/emailTemplaterLogic'
import type { EmailFieldErrors, EmailTemplateFrom } from 'scenes/hog-functions/email-templater/types'
import { projectLogic } from 'scenes/projectLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { AccessControlLevel, AccessControlResourceType, HogFunctionTemplateType, IntegrationType } from '~/types'

import { integrationsList } from 'products/integrations/frontend/generated/api'
import type { IntegrationConfigApi } from 'products/integrations/frontend/generated/api.schemas'
import { messagingCategoriesRetrieve, messagingTemplatesRetrieve } from 'products/messaging/frontend/generated/api'
import type { MessageTemplateApi } from 'products/messaging/frontend/generated/api.schemas'
import { resourceEditedLogic } from 'products/notifications/frontend/resourceEditedLogic'
import {
    hogFlowsCreate,
    hogFlowsPublishCreate,
    hogFlowsRunCreate,
    hogFlowsSchedulesCreate,
    hogFlowsSchedulesDestroy,
} from 'products/workflows/frontend/generated/api'
import type { EmailDraftRequestApi } from 'products/workflows/frontend/generated/api.schemas'

import type { ResourceEditedEvent, UserBasicType, UserType } from '../../../../frontend/src/types'
import {
    confirmCreateAsBroadcast,
    loadBroadcastConversionCandidates,
    moveWorkflowsToBroadcasts,
    movedToBroadcastsMessage,
} from '../Broadcasts/broadcastLifecycle'
import { canEditInWizard, isBroadcastShaped } from '../Broadcasts/broadcastsLogic'
import { loadEntrySource, saveEntrySource } from '../Broadcasts/broadcastUsage'
import { isVerifiedEmailSender, resolveDefaultEmailSender } from '../Channels/defaultEmailSender'
import {
    draftUsesSandboxSender,
    fetchStoredWorkflow,
    isLiveOnSandboxSender,
    readySandboxSender,
} from '../Channels/sandboxSender'
import {
    AiEmailDraftResult,
    aiEmailDraftFailureMessage,
    captureAiEmailDraft,
    parseEmailDraftSource,
    requestAiEmailDraft,
} from '../MessageAudience/aiEmailDraft'
import type { AiEmailDraftStatusProps } from '../MessageAudience/AiEmailDraftStatus'
import { loadEmailBrand } from '../MessageAudience/emailBrand'
import { parseMessageDraftPrefill } from '../MessageAudience/messageDrafts'
import { SENSITIVE_REASON } from '../TemplateLibrary/templateWorkflowDisabledReason'
import { confirmEnableOnSandboxSender } from './confirmEnableOnSandboxSender'
import {
    EmailSendingPause,
    emailSendingPause,
    openResumeEmailSendingDialog,
    requestResumeEmailSending,
} from './emailSending'
import { getRegisteredTriggerTypes, getTriggerDisplayType } from './hogflows/registry/triggers/triggerTypeRegistry'
import {
    DEFAULT_STATE,
    isOneTimeSchedule,
    ONE_TIME_RRULE,
    parseRRuleToState,
    stateToRRule,
} from './hogflows/steps/components/rrule-helpers'
import type { ScheduleState } from './hogflows/steps/components/rrule-helpers'
import { getTeamUtmDefaults } from './hogflows/steps/components/utmDefaults'
import {
    type EmailStepAction,
    hasOwnSender,
    isEmailStep,
    needsSandboxSender,
    sandboxSenderAllowed,
} from './hogflows/steps/email/emailStepVariants'
import { getTemplatingError } from './hogflows/steps/templatingError'
import { HogFlowActionSchema, isFunctionAction, isTriggerFunction } from './hogflows/steps/types'
import {
    type HogFlow,
    type HogFlowAction,
    HogFlowActionValidationResult,
    type HogFlowEdge,
    type HogFlowSchedule,
} from './hogflows/types'
import { openPublishConfirmDialog } from './PublishImpactDialog'
import { ResourceSaveQueue } from './resourceSaveQueue'
import { hasEditAccess } from './workflowAccess'
import { workflowStartPath } from './workflowBuilderProgress'
import { prepareWorkflowDuplicate } from './workflowDuplication'
import {
    prefilledEmailContent,
    prefilledWorkflow,
    templatePrefilledWorkflow,
    withEmailBrand,
    withEmailSender,
    withSandboxSender,
    withPrefilledEmail,
} from './workflowEmailPrefill'
import { workflowSceneLogic } from './workflowSceneLogic'
import { workflowsLogic } from './workflowsLogic'
import { parseWorkflowTriggerPrefill } from './workflowTriggerPrefill'

export interface WorkflowLogicProps {
    id?: string
    templateId?: string
    editTemplateId?: string
    triggerPrefill?: string
    emailPrefill?: string
    messageTemplateId?: string
    draftSource?: string
    entrySource?: string
    entryAttemptId?: string
}

function reportWorkflowName(props: WorkflowLogicProps, workflow: HogFlow): void {
    if (props.id && props.id !== 'new') {
        workflowSceneLogic.findMounted({ id: props.id })?.actions.setWorkflowName(workflow.name)
    }
}

export function workflowLogicKey(props: WorkflowLogicProps): string {
    return `workflow-${props.id || 'new'}-${props.templateId || 'default'}-${props.editTemplateId || 'default'}-${props.triggerPrefill || 'default'}-${props.emailPrefill || 'default'}-${props.messageTemplateId || 'default'}`
}

export const TRIGGER_NODE_ID = 'trigger_node'
export const EXIT_NODE_ID = 'exit_node'

export type TriggerAction = Extract<HogFlowAction, { type: 'trigger' }>

function getEventTriggerTiles(config: TriggerAction['config']): string[] {
    if (config.type !== 'event' && config.type !== 'internal-event') {
        return [getTriggerDisplayType(config)]
    }
    const { filters } = config
    const events: unknown[] = Array.isArray(filters?.events) ? filters.events : []
    if (events.length < 2) {
        return [getTriggerDisplayType(config)]
    }
    return events.map((event) => {
        const singleEventConfig = { ...config, filters: { ...filters, events: [event] } }
        return getTriggerDisplayType(singleEventConfig)
    })
}

function withTriggerConfig(workflow: HogFlow, config: TriggerAction['config']): HogFlow {
    const templateTriggerConfig = workflow.actions.find((action) => action.type === 'trigger')?.config
    const templateTile = templateTriggerConfig ? getTriggerDisplayType(templateTriggerConfig) : null
    const keepsTriggerType = getEventTriggerTiles(config).every((tile) => tile === templateTile)
    return {
        ...workflow,
        trigger_masking: keepsTriggerType ? workflow.trigger_masking : null,
        trigger: config,
        actions: workflow.actions.map((action) => (action.type === 'trigger' ? { ...action, config } : action)),
    }
}

export const NEW_WORKFLOW: HogFlow = {
    id: 'new',
    name: 'New workflow',
    actions: [
        {
            id: TRIGGER_NODE_ID,
            type: 'trigger',
            name: 'Trigger',
            description: 'User performs an action to start the workflow.',
            created_at: 0,
            updated_at: 0,
            config: {
                type: 'event',
                filters: {},
            },
        },
        {
            id: EXIT_NODE_ID,
            type: 'exit',
            name: 'Exit',
            description: 'User moved through the workflow without errors.',
            config: {
                reason: 'Default exit',
            },
            created_at: 0,
            updated_at: 0,
        },
    ],
    edges: [
        {
            from: TRIGGER_NODE_ID,
            to: EXIT_NODE_ID,
            type: 'continue',
        },
    ],
    conversion: { filters: [] },
    exit_condition: 'exit_only_at_end',
    version: 1,
    status: 'draft',
    team_id: -1,
    created_at: '',
    updated_at: '',
}

export const PERSON_DEPENDENT_ACTION_TYPES = new Set(['wait_until_condition', 'random_cohort_branch'])

export const ROW_SCOPED_TRIGGER_TYPES = new Set(['data-warehouse-table', 'data-warehouse-view', 'internal-event'])

type EmailTemplateCopy = {
    template: MessageTemplateApi | null
    outcome: 'copied' | 'sensitive' | 'not_transactional' | 'marketing_category' | 'load_failed'
}

async function loadEmailTemplate(templateId: string | undefined): Promise<MessageTemplateApi | null> {
    if (!templateId) {
        return null
    }
    const { template, outcome } = await readEmailTemplateCopy(templateId)
    // pinned: analytics event name
    posthog.capture('workflow email template link opened', { template_id: templateId, outcome })
    return template
}

async function readEmailTemplateCopy(templateId: string): Promise<EmailTemplateCopy> {
    try {
        const projectId = String(ApiConfig.getCurrentTeamId())
        const template = await messagingTemplatesRetrieve(projectId, templateId)
        if (template.sensitive) {
            lemonToast.warning(`The workflow opens without the email. ${SENSITIVE_REASON}`)
            return { template: null, outcome: 'sensitive' }
        }
        if (!template.transactional_hog_flow_id || !template.content?.email) {
            return { template: null, outcome: 'not_transactional' }
        }
        const category = template.message_category
            ? await messagingCategoriesRetrieve(projectId, template.message_category)
            : null
        if (category?.category_type === 'marketing') {
            lemonToast.warning(
                'The workflow opens without the email. Move the template to a transactional category to copy it.'
            )
            return { template: null, outcome: 'marketing_category' }
        }
        return { template, outcome: 'copied' }
    } catch {
        lemonToast.warning("Couldn't load the email template. Add an email step to the workflow yourself.")
        return { template: null, outcome: 'load_failed' }
    }
}

async function loadEmailSenders(): Promise<IntegrationConfigApi[]> {
    const teamId = String(ApiConfig.getCurrentTeamId())
    const senders: IntegrationConfigApi[] = []
    let hasNext = true
    while (hasNext) {
        const page = await integrationsList(teamId, { kind: 'email', limit: 100, offset: senders.length })
        senders.push(...page.results)
        hasNext = !!page.next && page.results.length > 0
    }
    return senders
}

async function withDefaultEmailSender(workflow: HogFlow): Promise<HogFlow> {
    try {
        const team = teamLogic.findMounted()?.values.currentTeam
        const workflowsConfig = team && 'workflows_config' in team ? team.workflows_config : null
        const integrations = await loadEmailSenders()
        const sender = resolveDefaultEmailSender(integrations, workflowsConfig?.default_email_integration_id)
        if (!sender) {
            const teamUtmDefaults = getTeamUtmDefaults(workflowsConfig)
            const needsSender =
                !hasOwnSender(integrations) &&
                sandboxSenderAllowed(workflow, false) &&
                workflow.actions.some((action) => needsSandboxSender(action, true, teamUtmDefaults))
            return needsSender && (await readySandboxSender(String(ApiConfig.getCurrentTeamId()), 'first_run'))
                ? withSandboxSender(workflow, teamUtmDefaults)
                : workflow
        }
        const result = withEmailSender(workflow, sender.integrationId)
        if (result.filled) {
            // pinned: analytics event name
            posthog.capture('email sender preselected', { surface: 'workflow', reason: sender.reason })
        }
        return result.workflow
    } catch {
        return workflow
    }
}

export function sanitizeWorkflow(
    workflow: HogFlow,
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
): HogFlow {
    workflow.actions.forEach((action) => {
        if (isFunctionAction(action) || isTriggerFunction(action)) {
            const inputs = action.config.inputs
            const template = hogFunctionTemplatesById[action.config.template_id]
            if (template) {
                action.config.inputs = sanitizeInputs({
                    inputs_schema: template.inputs_schema,
                    inputs: inputs,
                })
            }
        }
    })
    return workflow
}

export function withStagedDraft(workflow: HogFlow): HogFlow {
    if (!workflow.draft) {
        return workflow
    }
    const { draft, draft_updated_at, ...rest } = workflow
    return { ...rest, ...draft } as HogFlow
}

const WORKFLOW_CONTENT_FIELDS = [
    'actions',
    'edges',
    'trigger',
    'trigger_masking',
    'conversion',
    'exit_condition',
    'email_sending_rate_limit',
    'abort_action',
    'variables',
] as const

const WORKFLOW_EDITABLE_FIELDS = [...WORKFLOW_CONTENT_FIELDS, 'name', 'description', 'tags'] as const

function pickWorkflowEdits(workflow: HogFlow): Partial<HogFlow> {
    const result: Record<string, unknown> = {}
    for (const field of WORKFLOW_EDITABLE_FIELDS) {
        result[field] = workflow[field]
    }
    return result as Partial<HogFlow>
}

function aiEmailDraftToRequest(
    props: WorkflowLogicProps,
    alreadyRequested: boolean,
    workflow: HogFlow
): EmailDraftRequestApi | null {
    const draftSource = parseEmailDraftSource(props.draftSource)
    const isNewWorkflow = !props.id || props.id === 'new'
    return draftSource && !alreadyRequested && isNewWorkflow && prefilledEmailContent(workflow) ? draftSource : null
}

function editsKeptOverReload(
    baseBeforeExternalEdit: HogFlow | null,
    local: HogFlow,
    loaded: HogFlow
): Partial<HogFlow> {
    return baseBeforeExternalEdit ? rebaseWorkflowEdits(withStagedDraft(baseBeforeExternalEdit), local, loaded) : {}
}

function rebaseWorkflowEdits(base: HogFlow, local: HogFlow, remote: HogFlow): Partial<HogFlow> {
    const result: Record<string, unknown> = rebaseStepsWithEdges(base, local, remote)
    for (const field of WORKFLOW_EDITABLE_FIELDS) {
        if (field === 'actions' || field === 'edges' || objectsEqual(local[field], base[field])) {
            continue
        }
        result[field] = local[field]
    }
    return result as Partial<HogFlow>
}

function rebaseStepsWithEdges(
    base: HogFlow,
    local: HogFlow,
    remote: HogFlow
): Pick<Partial<HogFlow>, 'actions' | 'edges'> {
    const editedById = editedStepsById(base, local)
    const reshapedLocally = !hasSameShape(base, local)
    if (!reshapedLocally && editedById.size === 0) {
        return {}
    }
    const editsFitServerGraph = [...editedById.keys()].every((id) => stepFitsBothGraphs(id, local, remote))
    if (!reshapedLocally && editsFitServerGraph) {
        return { actions: remote.actions.map((action) => editedById.get(action.id) ?? action) }
    }
    const remoteById = new Map(remote.actions.map((action) => [action.id, action]))
    return {
        actions: local.actions.map((action) =>
            !editedById.has(action.id) && stepFitsBothGraphs(action.id, local, remote)
                ? (remoteById.get(action.id) ?? action)
                : action
        ),
        edges: local.edges,
    }
}

function stepFitsBothGraphs(actionId: string, local: HogFlow, remote: HogFlow): boolean {
    if (!remote.actions.some((action) => action.id === actionId)) {
        return false
    }
    const localEdges = outgoingEdges(local, actionId)
    const remoteEdges = outgoingEdges(remote, actionId)
    const branchConfigIndexesEdges = [...localEdges, ...remoteEdges].some((edge) => edge.type === 'branch')
    return !branchConfigIndexesEdges || objectsEqual(localEdges, remoteEdges)
}

function outgoingEdges(workflow: HogFlow, actionId: string): HogFlow['edges'] {
    return workflow.edges.filter((edge) => edge.from === actionId)
}

function editedStepsById(base: HogFlow, local: HogFlow): Map<string, HogFlowAction> {
    const baseById = new Map(base.actions.map((action) => [action.id, action]))
    return new Map(
        local.actions
            .filter((action) => !objectsEqual(action, baseById.get(action.id)))
            .map((action) => [action.id, action])
    )
}

function hasSameShape(base: HogFlow, local: HogFlow): boolean {
    return objectsEqual(base.actions.map(stepId), local.actions.map(stepId)) && objectsEqual(base.edges, local.edges)
}

function stepId(action: HogFlowAction): string {
    return action.id
}

interface SaveContext {
    initiatedByAutoSave: boolean
    pendingSchedule: { rrule: string; starts_at: string; timezone?: string } | null | false
    scheduleId: string | undefined
    moveToBroadcastIds: string[]
    movedToBroadcasts?: number
    keepsFormEdits: boolean
    editVersion: number
    stepsNeedingWork: string[]
}

function keepQueuedSavesCurrent(queuedSaves: SaveContext[], fromVersion: number, toVersion: number): void {
    for (const queued of queuedSaves) {
        if (queued.editVersion === fromVersion) {
            queued.editVersion = toVersion
        }
    }
}

interface ScheduleEdits {
    scheduleState: ScheduleState
    scheduleStartsAt: string | null
    scheduleTimezone: string
    isScheduleRepeating: boolean
    scheduleConfigSources: { picker: boolean; natural_language: boolean }
}

function omitWorkflowContent(workflow: HogFlow): Partial<HogFlow> {
    const result: Record<string, unknown> = { ...workflow }
    for (const field of WORKFLOW_CONTENT_FIELDS) {
        delete result[field]
    }
    return result as Partial<HogFlow>
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    integrations: IntegrationType[] | null // integrationsLogic
    currentProjectId: number | null // projectLogic
    user: UserType | null // userLogic
    actionValidationErrorsById: Record<string, HogFlowActionValidationResult | null>
    actionsWithErrors: HogFlowAction[]
    addingSchedule: boolean
    aiEmailDraft: AiEmailDraftResult | null
    aiEmailDraftApplied: boolean
    aiEmailDraftLoading: boolean
    aiEmailDraftStatus: AiEmailDraftStatusProps | null
    autoSaveBlockedByValidation: boolean
    autoSaveEnabled: boolean
    awaitsSenderFix: boolean
    checkingSandboxSender: boolean
    currentSchedule: HogFlowSchedule | null
    discardDisabledReason: string | undefined
    draftActionPending: 'discard' | 'publish' | null
    edgesByActionId: Record<string, HogFlowEdge[]>
    emailSendingPause: EmailSendingPause
    externallyEdited: boolean
    hasStagedDraft: boolean
    hasUnsavedChanges: boolean
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
    hogFunctionTemplatesByIdLoading: boolean
    isAutoSave: boolean
    isAutoSavePending: boolean
    isRowScopedTrigger: boolean
    isScheduleRepeating: boolean
    isSyncingExternalEdit: boolean
    isViewOnly: boolean
    isWorkflowSubmitting: boolean
    isWorkflowValid: boolean
    keepsLocalEditsOnExternalEdit: boolean
    lastSavedAt: string | null
    logicProps: WorkflowLogicProps
    manualTriggerDisabledReason: string | undefined
    originalWorkflow: HogFlow | null
    originalWorkflowLoading: boolean
    pendingSchedule:
        | {
              rrule: string
              starts_at: string
              timezone?: string
          }
        | false
        | null
    publishDisabledReason: string | undefined
    resumeEmailSendingPending: boolean
    saveAttemptedActionIds: string[] | null
    saveBaseUpdatedAt: string | null
    scheduleConfigSources: {
        natural_language: boolean
        picker: boolean
    }
    scheduleStartsAt: string | null
    scheduleState: ScheduleState
    scheduleTimezone: string
    schedules: HogFlowSchedule[]
    selectedScheduleId: string | null
    showDraftActions: boolean
    showWorkflowErrors: boolean
    statusToggleDisabledReason: string | undefined
    triggerAction: TriggerAction | null
    workflow: HogFlow
    workflowAllErrors: Record<string, any>
    workflowChanged: boolean
    workflowEditVersion: number
    workflowErrors: DeepPartialMap<HogFlow, ValidationErrorType>
    workflowHasActionErrors: boolean
    workflowHasErrors: boolean
    workflowLoading: boolean
    workflowManualErrors: Record<string, any>
    workflowSanitized: HogFlow
    workflowTouched: boolean
    workflowTouches: Record<string, boolean>
    workflowUserAccessLevel: AccessControlLevel | null
    workflowValidationErrors: DeepPartialMap<HogFlow, ValidationErrorType>
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowLogicActions {
    resourceEdited: (event: ResourceEditedEvent) => {
        event: ResourceEditedEvent
    } // resourceEditedLogic
    archiveWorkflow: (workflow: HogFlow) => {
        workflow: HogFlow
    } // workflowsLogic
    addSchedule: () => {
        value: true
    }
    autoSaveWorkflow: () => {
        value: true
    }
    clearAutoSavePending: () => {
        value: true
    }
    confirmDiscardDraft: () => {
        value: true
    }
    confirmPublishDraft: (
        confirmToken: string,
        sandboxSenderWarned: boolean
    ) => {
        confirmToken: string
        sandboxSenderWarned: boolean
    }
    confirmResumeEmailSending: () => {
        value: true
    }
    deleteSchedule: (scheduleId: string) => {
        scheduleId: string
    }
    deleteScheduleFailure: (scheduleId: string) => {
        scheduleId: string
    }
    discardChanges: () => {
        value: true
    }
    discardDraft: () => {
        value: true
    }
    duplicate: () => {
        value: true
    }
    enableBlocked: () => {
        value: true
    }
    keepMyWorkflowVersion: () => {
        value: true
    }
    leaveConfirmed: () => {
        value: true
    }
    loadAiEmailDraft: (request: EmailDraftRequestApi) => EmailDraftRequestApi
    loadAiEmailDraftFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadAiEmailDraftSuccess: (
        aiEmailDraft: AiEmailDraftResult,
        payload?: EmailDraftRequestApi
    ) => {
        aiEmailDraft: AiEmailDraftResult
        payload?: EmailDraftRequestApi
    }
    loadHogFunctionTemplatesById: () => any
    loadHogFunctionTemplatesByIdFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadHogFunctionTemplatesByIdSuccess: (
        hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
        payload?: any
    ) => {
        hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
        payload?: any
    }
    loadMissingHogFunctionTemplates: (templateIds: string[]) => string[]
    loadMissingHogFunctionTemplatesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadMissingHogFunctionTemplatesSuccess: (
        hogFunctionTemplatesById: {
            [x: string]: HogFunctionTemplateType
        },
        payload?: string[]
    ) => {
        hogFunctionTemplatesById: {
            [x: string]: HogFunctionTemplateType
        }
        payload?: string[]
    }
    loadWorkflow: () => any
    loadWorkflowFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadWorkflowSuccess: (
        originalWorkflow:
            | HogFlow
            | {
                  abort_action?: string | undefined
                  actions: (
                      | {
                            config: {
                                conditions: {
                                    filters: {
                                        actions?: any[] | undefined
                                        events?: any[] | undefined
                                        properties?:
                                            | {
                                                  type: 'AND' | 'OR'
                                                  values: {
                                                      type: 'AND' | 'OR'
                                                      values: any[]
                                                  }[]
                                              }
                                            | any[]
                                            | undefined
                                    }
                                    name?: string | undefined
                                }[]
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
                            type: 'conditional_branch'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                delay_duration?: string | undefined
                                delay_until?:
                                    | {
                                          bytecode?: any
                                          bytecode_error?: string | undefined
                                          expression: string
                                          fallback_timezone?: string | null | undefined
                                          offset?: string | undefined
                                          timezone?: string | null | undefined
                                          use_person_timezone?: boolean | undefined
                                      }
                                    | undefined
                                max_delay_duration?: string | undefined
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
                            type: 'delay'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                inputs: {
                                    email: {
                                        templating?: 'hog' | 'liquid' | undefined
                                        value: {
                                            design?: any
                                            html?: string | undefined
                                            preheader?: string | undefined
                                            subject?: string | undefined
                                            text?: string | undefined
                                            to?:
                                                | {
                                                      email: string
                                                      name?: string | undefined
                                                  }
                                                | undefined
                                        }
                                    }
                                }
                                message_category_id?: string | null | undefined
                                message_category_type?: 'marketing' | 'transactional' | null | undefined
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
                            type: 'email_sandbox'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                reason?: string | undefined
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
                            type: 'exit'
                            updated_at?: number | undefined
                        }
                      | {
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
                                mappings?:
                                    | {
                                          disabled?: boolean | undefined
                                          filters?: any
                                          inputs?:
                                              | Record<
                                                    string,
                                                    {
                                                        bytecode?: any
                                                        order?: number | undefined
                                                        secret?: boolean | undefined
                                                        templating?: 'hog' | 'liquid' | undefined
                                                        value: any
                                                    }
                                                >
                                              | null
                                              | undefined
                                          inputs_schema?:
                                              | {
                                                    choices?:
                                                        | {
                                                              label: string
                                                              value: string
                                                          }[]
                                                        | undefined
                                                    default?: any
                                                    description?: string | undefined
                                                    hidden?: boolean | undefined
                                                    integration?: string | undefined
                                                    integration_field?: string | undefined
                                                    integration_key?: string | undefined
                                                    key: string
                                                    label: string
                                                    required?: boolean | undefined
                                                    requiredScopes?: string | undefined
                                                    requires_field?: string | undefined
                                                    secret?: boolean | undefined
                                                    templating?: boolean | undefined
                                                    type:
                                                        | 'boolean'
                                                        | 'choice'
                                                        | 'customer_analytics_account_properties'
                                                        | 'customer_analytics_account_relationships'
                                                        | 'dictionary'
                                                        | 'email'
                                                        | 'integration'
                                                        | 'integration_field'
                                                        | 'integration_multi'
                                                        | 'json'
                                                        | 'native_email'
                                                        | 'non_failure_status_codes'
                                                        | 'number'
                                                        | 'posthog_assignee'
                                                        | 'posthog_business_hours'
                                                        | 'posthog_survey'
                                                        | 'posthog_ticket_tags'
                                                        | 'replay_vision_scan'
                                                        | 'signals_scout'
                                                        | 'string'
                                                        | 'task_mcp_installations'
                                                        | 'task_model'
                                                        | 'task_repository'
                                                        | 'task_skills'
                                                }[]
                                              | undefined
                                          name: string
                                      }[]
                                    | undefined
                                template_id: string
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
                            type: 'function'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                click_tracking_enabled?: boolean | undefined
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
                                message_category_id?: string | null | undefined
                                message_category_type?: 'marketing' | 'transactional' | undefined
                                run_link_tag_enabled?: boolean | undefined
                                sensitive?: boolean | undefined
                                skip_frequency_cap?: boolean | undefined
                                template_id: 'template-email'
                                template_uuid?: string | undefined
                                tracking_enabled?: boolean | undefined
                                utm_params?:
                                    | {
                                          utm_campaign?: string | undefined
                                          utm_content?: string | undefined
                                          utm_medium?: string | undefined
                                          utm_source?: string | undefined
                                      }
                                    | undefined
                                utm_params_from_default?:
                                    | ('utm_campaign' | 'utm_content' | 'utm_medium' | 'utm_source')[]
                                    | undefined
                                utm_tags_enabled?: boolean | undefined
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
                            type: 'function_email'
                            updated_at?: number | undefined
                        }
                      | {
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
                        }
                      | {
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
                                template_id: 'template-twilio'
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
                            type: 'function_sms'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                cohorts: {
                                    name?: string | undefined
                                    percentage: number
                                }[]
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
                            type: 'random_cohort_branch'
                            updated_at?: number | undefined
                        }
                      | {
                            config:
                                | {
                                      type: 'api'
                                  }
                                | {
                                      type: 'schedule'
                                  }
                                | {
                                      filters: {
                                          all_roles_unassigned?: boolean | undefined
                                          assigned_to_user_ids?: number[] | undefined
                                          assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                                          audience_type?: 'accounts' | 'persons' | undefined
                                          properties: any[]
                                          tag_names?: string[] | undefined
                                      }
                                      type: 'batch'
                                  }
                                | {
                                      filters: {
                                          actions?: any[] | undefined
                                          events?: any[] | undefined
                                          filter_test_accounts?: boolean | undefined
                                          properties?: any[] | undefined
                                      }
                                      type: 'event'
                                  }
                                | {
                                      filters: {
                                          events: any[]
                                          properties?: any[] | undefined
                                          source: 'internal-events'
                                      }
                                      type: 'internal-event'
                                  }
                                | {
                                      cohort_id: number | null
                                      transition: 'entered' | 'left'
                                      type: 'cohort'
                                  }
                                | {
                                      filters: {
                                          properties?: any[] | undefined
                                      }
                                      key_property?: string | undefined
                                      table_name: string
                                      type: 'data-warehouse-table'
                                  }
                                | {
                                      filters: {
                                          properties?: any[] | undefined
                                      }
                                      key_property?: string | undefined
                                      table_name: string
                                      type: 'data-warehouse-view'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'manual'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'tracking_pixel'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'webhook'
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
                            type: 'trigger'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                condition: {
                                    filters?:
                                        | {
                                              actions?: any[] | undefined
                                              events?: any[] | undefined
                                              properties?: any[] | undefined
                                          }
                                        | null
                                        | undefined
                                    name?: string | undefined
                                }
                                events?:
                                    | {
                                          filters?:
                                              | {
                                                    actions?: any[] | undefined
                                                    events?: any[] | undefined
                                                    properties?: any[] | undefined
                                                }
                                              | null
                                              | undefined
                                          name?: string | undefined
                                      }[]
                                    | undefined
                                max_wait_duration: string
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
                            type: 'wait_until_condition'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                day:
                                    | (
                                          | 'friday'
                                          | 'monday'
                                          | 'saturday'
                                          | 'sunday'
                                          | 'thursday'
                                          | 'tuesday'
                                          | 'wednesday'
                                      )[]
                                    | 'any'
                                    | 'weekday'
                                    | 'weekend'
                                fallback_timezone?: string | null | undefined
                                time: [string, string] | 'any'
                                timezone: string | null
                                use_person_timezone?: boolean | undefined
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
                            type: 'wait_until_time_window'
                            updated_at?: number | undefined
                        }
                  )[]
                  conversion?:
                      | {
                            bytecode?: (number | string)[] | undefined
                            events?:
                                | {
                                      filters?: any
                                      name?: string | undefined
                                  }[]
                                | undefined
                            filters: any
                            window?: string | undefined
                        }
                      | undefined
                  created_at: string
                  created_by?: UserBasicType | null
                  description?: string | undefined
                  edges: {
                      from: string
                      index?: number | undefined
                      to: string
                      type: 'branch' | 'continue'
                  }[]
                  email_sending_rate_limit?:
                      | {
                            count: number
                            period: 'hour' | 'minute'
                        }
                      | null
                      | undefined
                  exit_condition:
                      | 'exit_on_conversion'
                      | 'exit_on_trigger_not_matched'
                      | 'exit_on_trigger_not_matched_or_conversion'
                      | 'exit_only_at_end'
                  id: string
                  image_url?: string | null | undefined
                  name: string
                  scope?: 'global' | 'organization' | 'team' | null | undefined
                  status: 'draft'
                  tags: string[]
                  team_id: number
                  trigger?:
                      | {
                            type: 'api'
                        }
                      | {
                            type: 'schedule'
                        }
                      | {
                            filters: {
                                all_roles_unassigned?: boolean | undefined
                                assigned_to_user_ids?: number[] | undefined
                                assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                                audience_type?: 'accounts' | 'persons' | undefined
                                properties: any[]
                                tag_names?: string[] | undefined
                            }
                            type: 'batch'
                        }
                      | {
                            filters: {
                                actions?: any[] | undefined
                                events?: any[] | undefined
                                filter_test_accounts?: boolean | undefined
                                properties?: any[] | undefined
                            }
                            type: 'event'
                        }
                      | {
                            filters: {
                                events: any[]
                                properties?: any[] | undefined
                                source: 'internal-events'
                            }
                            type: 'internal-event'
                        }
                      | {
                            cohort_id: number | null
                            transition: 'entered' | 'left'
                            type: 'cohort'
                        }
                      | {
                            filters: {
                                properties?: any[] | undefined
                            }
                            key_property?: string | undefined
                            table_name: string
                            type: 'data-warehouse-table'
                        }
                      | {
                            filters: {
                                properties?: any[] | undefined
                            }
                            key_property?: string | undefined
                            table_name: string
                            type: 'data-warehouse-view'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'manual'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'tracking_pixel'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'webhook'
                        }
                      | undefined
                  trigger_masking?:
                      | {
                            bytecode: (number | string)[]
                            hash: string
                            threshold: number | null
                            ttl: number | null
                        }
                      | null
                      | undefined
                  updated_at: string
                  variables?:
                      | {
                            choices?:
                                | {
                                      label: string
                                      value: string
                                  }[]
                                | undefined
                            default?: any
                            description?: string | undefined
                            hidden?: boolean | undefined
                            integration?: string | undefined
                            integration_field?: string | undefined
                            integration_key?: string | undefined
                            key: string
                            label: string
                            required?: boolean | undefined
                            requiredScopes?: string | undefined
                            requires_field?: string | undefined
                            secret?: boolean | undefined
                            templating?: boolean | undefined
                            type:
                                | 'boolean'
                                | 'choice'
                                | 'customer_analytics_account_properties'
                                | 'customer_analytics_account_relationships'
                                | 'dictionary'
                                | 'email'
                                | 'integration'
                                | 'integration_field'
                                | 'integration_multi'
                                | 'json'
                                | 'native_email'
                                | 'non_failure_status_codes'
                                | 'number'
                                | 'posthog_assignee'
                                | 'posthog_business_hours'
                                | 'posthog_survey'
                                | 'posthog_ticket_tags'
                                | 'replay_vision_scan'
                                | 'signals_scout'
                                | 'string'
                                | 'task_mcp_installations'
                                | 'task_model'
                                | 'task_repository'
                                | 'task_skills'
                        }[]
                      | null
                      | undefined
                  version: number
              },
        payload?: any
    ) => {
        originalWorkflow:
            | HogFlow
            | {
                  abort_action?: string | undefined
                  actions: (
                      | {
                            config: {
                                conditions: {
                                    filters: {
                                        actions?: any[] | undefined
                                        events?: any[] | undefined
                                        properties?:
                                            | {
                                                  type: 'AND' | 'OR'
                                                  values: {
                                                      type: 'AND' | 'OR'
                                                      values: any[]
                                                  }[]
                                              }
                                            | any[]
                                            | undefined
                                    }
                                    name?: string | undefined
                                }[]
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
                            type: 'conditional_branch'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                delay_duration?: string | undefined
                                delay_until?:
                                    | {
                                          bytecode?: any
                                          bytecode_error?: string | undefined
                                          expression: string
                                          fallback_timezone?: string | null | undefined
                                          offset?: string | undefined
                                          timezone?: string | null | undefined
                                          use_person_timezone?: boolean | undefined
                                      }
                                    | undefined
                                max_delay_duration?: string | undefined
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
                            type: 'delay'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                inputs: {
                                    email: {
                                        templating?: 'hog' | 'liquid' | undefined
                                        value: {
                                            design?: any
                                            html?: string | undefined
                                            preheader?: string | undefined
                                            subject?: string | undefined
                                            text?: string | undefined
                                            to?:
                                                | {
                                                      email: string
                                                      name?: string | undefined
                                                  }
                                                | undefined
                                        }
                                    }
                                }
                                message_category_id?: string | null | undefined
                                message_category_type?: 'marketing' | 'transactional' | null | undefined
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
                            type: 'email_sandbox'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                reason?: string | undefined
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
                            type: 'exit'
                            updated_at?: number | undefined
                        }
                      | {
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
                                mappings?:
                                    | {
                                          disabled?: boolean | undefined
                                          filters?: any
                                          inputs?:
                                              | Record<
                                                    string,
                                                    {
                                                        bytecode?: any
                                                        order?: number | undefined
                                                        secret?: boolean | undefined
                                                        templating?: 'hog' | 'liquid' | undefined
                                                        value: any
                                                    }
                                                >
                                              | null
                                              | undefined
                                          inputs_schema?:
                                              | {
                                                    choices?:
                                                        | {
                                                              label: string
                                                              value: string
                                                          }[]
                                                        | undefined
                                                    default?: any
                                                    description?: string | undefined
                                                    hidden?: boolean | undefined
                                                    integration?: string | undefined
                                                    integration_field?: string | undefined
                                                    integration_key?: string | undefined
                                                    key: string
                                                    label: string
                                                    required?: boolean | undefined
                                                    requiredScopes?: string | undefined
                                                    requires_field?: string | undefined
                                                    secret?: boolean | undefined
                                                    templating?: boolean | undefined
                                                    type:
                                                        | 'boolean'
                                                        | 'choice'
                                                        | 'customer_analytics_account_properties'
                                                        | 'customer_analytics_account_relationships'
                                                        | 'dictionary'
                                                        | 'email'
                                                        | 'integration'
                                                        | 'integration_field'
                                                        | 'integration_multi'
                                                        | 'json'
                                                        | 'native_email'
                                                        | 'non_failure_status_codes'
                                                        | 'number'
                                                        | 'posthog_assignee'
                                                        | 'posthog_business_hours'
                                                        | 'posthog_survey'
                                                        | 'posthog_ticket_tags'
                                                        | 'replay_vision_scan'
                                                        | 'signals_scout'
                                                        | 'string'
                                                        | 'task_mcp_installations'
                                                        | 'task_model'
                                                        | 'task_repository'
                                                        | 'task_skills'
                                                }[]
                                              | undefined
                                          name: string
                                      }[]
                                    | undefined
                                template_id: string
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
                            type: 'function'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                click_tracking_enabled?: boolean | undefined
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
                                message_category_id?: string | null | undefined
                                message_category_type?: 'marketing' | 'transactional' | undefined
                                run_link_tag_enabled?: boolean | undefined
                                sensitive?: boolean | undefined
                                skip_frequency_cap?: boolean | undefined
                                template_id: 'template-email'
                                template_uuid?: string | undefined
                                tracking_enabled?: boolean | undefined
                                utm_params?:
                                    | {
                                          utm_campaign?: string | undefined
                                          utm_content?: string | undefined
                                          utm_medium?: string | undefined
                                          utm_source?: string | undefined
                                      }
                                    | undefined
                                utm_params_from_default?:
                                    | ('utm_campaign' | 'utm_content' | 'utm_medium' | 'utm_source')[]
                                    | undefined
                                utm_tags_enabled?: boolean | undefined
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
                            type: 'function_email'
                            updated_at?: number | undefined
                        }
                      | {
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
                        }
                      | {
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
                                template_id: 'template-twilio'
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
                            type: 'function_sms'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                cohorts: {
                                    name?: string | undefined
                                    percentage: number
                                }[]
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
                            type: 'random_cohort_branch'
                            updated_at?: number | undefined
                        }
                      | {
                            config:
                                | {
                                      type: 'api'
                                  }
                                | {
                                      type: 'schedule'
                                  }
                                | {
                                      filters: {
                                          all_roles_unassigned?: boolean | undefined
                                          assigned_to_user_ids?: number[] | undefined
                                          assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                                          audience_type?: 'accounts' | 'persons' | undefined
                                          properties: any[]
                                          tag_names?: string[] | undefined
                                      }
                                      type: 'batch'
                                  }
                                | {
                                      filters: {
                                          actions?: any[] | undefined
                                          events?: any[] | undefined
                                          filter_test_accounts?: boolean | undefined
                                          properties?: any[] | undefined
                                      }
                                      type: 'event'
                                  }
                                | {
                                      filters: {
                                          events: any[]
                                          properties?: any[] | undefined
                                          source: 'internal-events'
                                      }
                                      type: 'internal-event'
                                  }
                                | {
                                      cohort_id: number | null
                                      transition: 'entered' | 'left'
                                      type: 'cohort'
                                  }
                                | {
                                      filters: {
                                          properties?: any[] | undefined
                                      }
                                      key_property?: string | undefined
                                      table_name: string
                                      type: 'data-warehouse-table'
                                  }
                                | {
                                      filters: {
                                          properties?: any[] | undefined
                                      }
                                      key_property?: string | undefined
                                      table_name: string
                                      type: 'data-warehouse-view'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'manual'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'tracking_pixel'
                                  }
                                | {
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
                                      template_id: string
                                      template_uuid?: string | undefined
                                      type: 'webhook'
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
                            type: 'trigger'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                condition: {
                                    filters?:
                                        | {
                                              actions?: any[] | undefined
                                              events?: any[] | undefined
                                              properties?: any[] | undefined
                                          }
                                        | null
                                        | undefined
                                    name?: string | undefined
                                }
                                events?:
                                    | {
                                          filters?:
                                              | {
                                                    actions?: any[] | undefined
                                                    events?: any[] | undefined
                                                    properties?: any[] | undefined
                                                }
                                              | null
                                              | undefined
                                          name?: string | undefined
                                      }[]
                                    | undefined
                                max_wait_duration: string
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
                            type: 'wait_until_condition'
                            updated_at?: number | undefined
                        }
                      | {
                            config: {
                                day:
                                    | (
                                          | 'friday'
                                          | 'monday'
                                          | 'saturday'
                                          | 'sunday'
                                          | 'thursday'
                                          | 'tuesday'
                                          | 'wednesday'
                                      )[]
                                    | 'any'
                                    | 'weekday'
                                    | 'weekend'
                                fallback_timezone?: string | null | undefined
                                time: [string, string] | 'any'
                                timezone: string | null
                                use_person_timezone?: boolean | undefined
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
                            type: 'wait_until_time_window'
                            updated_at?: number | undefined
                        }
                  )[]
                  conversion?:
                      | {
                            bytecode?: (number | string)[] | undefined
                            events?:
                                | {
                                      filters?: any
                                      name?: string | undefined
                                  }[]
                                | undefined
                            filters: any
                            window?: string | undefined
                        }
                      | undefined
                  created_at: string
                  created_by?: UserBasicType | null
                  description?: string | undefined
                  edges: {
                      from: string
                      index?: number | undefined
                      to: string
                      type: 'branch' | 'continue'
                  }[]
                  email_sending_rate_limit?:
                      | {
                            count: number
                            period: 'hour' | 'minute'
                        }
                      | null
                      | undefined
                  exit_condition:
                      | 'exit_on_conversion'
                      | 'exit_on_trigger_not_matched'
                      | 'exit_on_trigger_not_matched_or_conversion'
                      | 'exit_only_at_end'
                  id: string
                  image_url?: string | null | undefined
                  name: string
                  scope?: 'global' | 'organization' | 'team' | null | undefined
                  status: 'draft'
                  tags: string[]
                  team_id: number
                  trigger?:
                      | {
                            type: 'api'
                        }
                      | {
                            type: 'schedule'
                        }
                      | {
                            filters: {
                                all_roles_unassigned?: boolean | undefined
                                assigned_to_user_ids?: number[] | undefined
                                assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                                audience_type?: 'accounts' | 'persons' | undefined
                                properties: any[]
                                tag_names?: string[] | undefined
                            }
                            type: 'batch'
                        }
                      | {
                            filters: {
                                actions?: any[] | undefined
                                events?: any[] | undefined
                                filter_test_accounts?: boolean | undefined
                                properties?: any[] | undefined
                            }
                            type: 'event'
                        }
                      | {
                            filters: {
                                events: any[]
                                properties?: any[] | undefined
                                source: 'internal-events'
                            }
                            type: 'internal-event'
                        }
                      | {
                            cohort_id: number | null
                            transition: 'entered' | 'left'
                            type: 'cohort'
                        }
                      | {
                            filters: {
                                properties?: any[] | undefined
                            }
                            key_property?: string | undefined
                            table_name: string
                            type: 'data-warehouse-table'
                        }
                      | {
                            filters: {
                                properties?: any[] | undefined
                            }
                            key_property?: string | undefined
                            table_name: string
                            type: 'data-warehouse-view'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'manual'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'tracking_pixel'
                        }
                      | {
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
                            template_id: string
                            template_uuid?: string | undefined
                            type: 'webhook'
                        }
                      | undefined
                  trigger_masking?:
                      | {
                            bytecode: (number | string)[]
                            hash: string
                            threshold: number | null
                            ttl: number | null
                        }
                      | null
                      | undefined
                  updated_at: string
                  variables?:
                      | {
                            choices?:
                                | {
                                      label: string
                                      value: string
                                  }[]
                                | undefined
                            default?: any
                            description?: string | undefined
                            hidden?: boolean | undefined
                            integration?: string | undefined
                            integration_field?: string | undefined
                            integration_key?: string | undefined
                            key: string
                            label: string
                            required?: boolean | undefined
                            requiredScopes?: string | undefined
                            requires_field?: string | undefined
                            secret?: boolean | undefined
                            templating?: boolean | undefined
                            type:
                                | 'boolean'
                                | 'choice'
                                | 'customer_analytics_account_properties'
                                | 'customer_analytics_account_relationships'
                                | 'dictionary'
                                | 'email'
                                | 'integration'
                                | 'integration_field'
                                | 'integration_multi'
                                | 'json'
                                | 'native_email'
                                | 'non_failure_status_codes'
                                | 'number'
                                | 'posthog_assignee'
                                | 'posthog_business_hours'
                                | 'posthog_survey'
                                | 'posthog_ticket_tags'
                                | 'replay_vision_scan'
                                | 'signals_scout'
                                | 'string'
                                | 'task_mcp_installations'
                                | 'task_model'
                                | 'task_repository'
                                | 'task_skills'
                        }[]
                      | null
                      | undefined
                  version: number
              }
        payload?: any
    }
    markAiEmailDraftApplied: () => {
        value: true
    }
    markAutoSave: (isAutoSave: boolean) => {
        isAutoSave: boolean
    }
    markSaveAttempted: (actionIds: string[]) => {
        actionIds: string[]
    }
    partialSetWorkflowActionConfig: (
        actionId: string,
        config: Partial<HogFlowAction['config']>
    ) => {
        actionId: string
        config: Partial<
            | {
                  cohorts: {
                      name?: string | undefined
                      percentage: number
                  }[]
              }
            | {
                  conditions: {
                      filters: {
                          actions?: any[] | undefined
                          events?: any[] | undefined
                          properties?:
                              | {
                                    type: 'AND' | 'OR'
                                    values: {
                                        type: 'AND' | 'OR'
                                        values: any[]
                                    }[]
                                }
                              | any[]
                              | undefined
                      }
                      name?: string | undefined
                  }[]
              }
            | {
                  reason?: string | undefined
              }
            | {
                  type: 'api'
              }
            | {
                  type: 'schedule'
              }
            | {
                  filters: {
                      all_roles_unassigned?: boolean | undefined
                      assigned_to_user_ids?: number[] | undefined
                      assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                      audience_type?: 'accounts' | 'persons' | undefined
                      properties: any[]
                      tag_names?: string[] | undefined
                  }
                  type: 'batch'
              }
            | {
                  filters: {
                      actions?: any[] | undefined
                      events?: any[] | undefined
                      filter_test_accounts?: boolean | undefined
                      properties?: any[] | undefined
                  }
                  type: 'event'
              }
            | {
                  filters: {
                      events: any[]
                      properties?: any[] | undefined
                      source: 'internal-events'
                  }
                  type: 'internal-event'
              }
            | {
                  condition: {
                      filters?:
                          | {
                                actions?: any[] | undefined
                                events?: any[] | undefined
                                properties?: any[] | undefined
                            }
                          | null
                          | undefined
                      name?: string | undefined
                  }
                  events?:
                      | {
                            filters?:
                                | {
                                      actions?: any[] | undefined
                                      events?: any[] | undefined
                                      properties?: any[] | undefined
                                  }
                                | null
                                | undefined
                            name?: string | undefined
                        }[]
                      | undefined
                  max_wait_duration: string
              }
            | {
                  delay_duration?: string | undefined
                  delay_until?:
                      | {
                            bytecode?: any
                            bytecode_error?: string | undefined
                            expression: string
                            fallback_timezone?: string | null | undefined
                            offset?: string | undefined
                            timezone?: string | null | undefined
                            use_person_timezone?: boolean | undefined
                        }
                      | undefined
                  max_delay_duration?: string | undefined
              }
            | {
                  inputs: {
                      email: {
                          templating?: 'hog' | 'liquid' | undefined
                          value: {
                              design?: any
                              html?: string | undefined
                              preheader?: string | undefined
                              subject?: string | undefined
                              text?: string | undefined
                              to?:
                                  | {
                                        email: string
                                        name?: string | undefined
                                    }
                                  | undefined
                          }
                      }
                  }
                  message_category_id?: string | null | undefined
                  message_category_type?: 'marketing' | 'transactional' | null | undefined
              }
            | {
                  cohort_id: number | null
                  transition: 'entered' | 'left'
                  type: 'cohort'
              }
            | {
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
                  mappings?:
                      | {
                            disabled?: boolean | undefined
                            filters?: any
                            inputs?:
                                | Record<
                                      string,
                                      {
                                          bytecode?: any
                                          order?: number | undefined
                                          secret?: boolean | undefined
                                          templating?: 'hog' | 'liquid' | undefined
                                          value: any
                                      }
                                  >
                                | null
                                | undefined
                            inputs_schema?:
                                | {
                                      choices?:
                                          | {
                                                label: string
                                                value: string
                                            }[]
                                          | undefined
                                      default?: any
                                      description?: string | undefined
                                      hidden?: boolean | undefined
                                      integration?: string | undefined
                                      integration_field?: string | undefined
                                      integration_key?: string | undefined
                                      key: string
                                      label: string
                                      required?: boolean | undefined
                                      requiredScopes?: string | undefined
                                      requires_field?: string | undefined
                                      secret?: boolean | undefined
                                      templating?: boolean | undefined
                                      type:
                                          | 'boolean'
                                          | 'choice'
                                          | 'customer_analytics_account_properties'
                                          | 'customer_analytics_account_relationships'
                                          | 'dictionary'
                                          | 'email'
                                          | 'integration'
                                          | 'integration_field'
                                          | 'integration_multi'
                                          | 'json'
                                          | 'native_email'
                                          | 'non_failure_status_codes'
                                          | 'number'
                                          | 'posthog_assignee'
                                          | 'posthog_business_hours'
                                          | 'posthog_survey'
                                          | 'posthog_ticket_tags'
                                          | 'replay_vision_scan'
                                          | 'signals_scout'
                                          | 'string'
                                          | 'task_mcp_installations'
                                          | 'task_model'
                                          | 'task_repository'
                                          | 'task_skills'
                                  }[]
                                | undefined
                            name: string
                        }[]
                      | undefined
                  template_id: string
                  template_uuid?: string | undefined
              }
            | {
                  filters: {
                      properties?: any[] | undefined
                  }
                  key_property?: string | undefined
                  table_name: string
                  type: 'data-warehouse-table'
              }
            | {
                  filters: {
                      properties?: any[] | undefined
                  }
                  key_property?: string | undefined
                  table_name: string
                  type: 'data-warehouse-view'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'manual'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'tracking_pixel'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'webhook'
              }
            | {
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
                  template_id: 'template-twilio'
                  template_uuid?: string | undefined
              }
            | {
                  day:
                      | ('friday' | 'monday' | 'saturday' | 'sunday' | 'thursday' | 'tuesday' | 'wednesday')[]
                      | 'any'
                      | 'weekday'
                      | 'weekend'
                  fallback_timezone?: string | null | undefined
                  time: [string, string] | 'any'
                  timezone: string | null
                  use_person_timezone?: boolean | undefined
              }
            | {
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
            | {
                  click_tracking_enabled?: boolean | undefined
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
                  message_category_id?: string | null | undefined
                  message_category_type?: 'marketing' | 'transactional' | undefined
                  run_link_tag_enabled?: boolean | undefined
                  sensitive?: boolean | undefined
                  skip_frequency_cap?: boolean | undefined
                  template_id: 'template-email'
                  template_uuid?: string | undefined
                  tracking_enabled?: boolean | undefined
                  utm_params?:
                      | {
                            utm_campaign?: string | undefined
                            utm_content?: string | undefined
                            utm_medium?: string | undefined
                            utm_source?: string | undefined
                        }
                      | undefined
                  utm_params_from_default?: ('utm_campaign' | 'utm_content' | 'utm_medium' | 'utm_source')[] | undefined
                  utm_tags_enabled?: boolean | undefined
              }
        >
    }
    publishDraft: () => {
        value: true
    }
    replayDeferredResourceEdited: () => {
        value: true
    }
    resetWorkflow: (values?: HogFlow) => {
        values?: HogFlow
    }
    restoreScheduleEdits: (edits: ScheduleEdits) => {
        edits: ScheduleEdits
    }
    resumeEmailSending: () => {
        value: true
    }
    saveWorkflow: (updates: HogFlow) => HogFlow
    saveWorkflowFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    saveWorkflowPartial: (
        workflow: Partial<HogFlow>,
        sandboxSenderConfirmed?: boolean,
        sandboxSenderWarned?: boolean
    ) => {
        sandboxSenderConfirmed: boolean
        sandboxSenderWarned: boolean
        workflow: Partial<HogFlow>
    }
    saveWorkflowSuccess: (
        originalWorkflow: HogFlow,
        payload?: HogFlow
    ) => {
        originalWorkflow: HogFlow
        payload?: HogFlow
    }
    selectSchedule: (schedule: HogFlowSchedule) => {
        schedule: HogFlowSchedule
    }
    setAddingSchedule: (adding: boolean) => {
        adding: boolean
    }
    setAutoSaveEnabled: (enabled: boolean) => {
        enabled: boolean
    }
    setCheckingSandboxSender: (checking: boolean) => {
        checking: boolean
    }
    setDraftActionPending: (pending: 'discard' | 'publish' | null) => {
        pending: 'discard' | 'publish' | null
    }
    setExternallyEdited: (externallyEdited: boolean) => {
        externallyEdited: boolean
    }
    setResumeEmailSendingPending: (pending: boolean) => {
        pending: boolean
    }
    setSaveBaseUpdatedAt: (updatedAt: string | null) => {
        updatedAt: string | null
    }
    setScheduleRepeating: (repeating: boolean) => {
        repeating: boolean
    }
    setScheduleStartsAt: (startsAt: string | null) => {
        startsAt: string | null
    }
    setScheduleStartsAtFromPicker: (pickerDate: string | null) => {
        pickerDate: string | null
    }
    setScheduleState: (
        scheduleState: ScheduleState,
        source?: 'natural_language' | 'picker'
    ) => {
        scheduleState: ScheduleState
        source: 'natural_language' | 'picker'
    }
    setScheduleTimezone: (
        timezone: string,
        previousTimezone?: string
    ) => {
        previousTimezone: string | undefined
        timezone: string
    }
    setSchedules: (schedules: HogFlowSchedule[]) => {
        schedules: HogFlowSchedule[]
    }
    setSyncingExternalEdit: (syncing: boolean) => {
        syncing: boolean
    }
    setWorkflowAction: (
        actionId: string,
        action: HogFlowAction
    ) => {
        action: HogFlowAction
        actionId: string
    }
    setWorkflowActionConfig: (
        actionId: string,
        config: HogFlowAction['config']
    ) => {
        actionId: string
        config:
            | {
                  cohorts: {
                      name?: string | undefined
                      percentage: number
                  }[]
              }
            | {
                  conditions: {
                      filters: {
                          actions?: any[] | undefined
                          events?: any[] | undefined
                          properties?:
                              | {
                                    type: 'AND' | 'OR'
                                    values: {
                                        type: 'AND' | 'OR'
                                        values: any[]
                                    }[]
                                }
                              | any[]
                              | undefined
                      }
                      name?: string | undefined
                  }[]
              }
            | {
                  reason?: string | undefined
              }
            | {
                  type: 'api'
              }
            | {
                  type: 'schedule'
              }
            | {
                  filters: {
                      all_roles_unassigned?: boolean | undefined
                      assigned_to_user_ids?: number[] | undefined
                      assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                      audience_type?: 'accounts' | 'persons' | undefined
                      properties: any[]
                      tag_names?: string[] | undefined
                  }
                  type: 'batch'
              }
            | {
                  filters: {
                      actions?: any[] | undefined
                      events?: any[] | undefined
                      filter_test_accounts?: boolean | undefined
                      properties?: any[] | undefined
                  }
                  type: 'event'
              }
            | {
                  filters: {
                      events: any[]
                      properties?: any[] | undefined
                      source: 'internal-events'
                  }
                  type: 'internal-event'
              }
            | {
                  condition: {
                      filters?:
                          | {
                                actions?: any[] | undefined
                                events?: any[] | undefined
                                properties?: any[] | undefined
                            }
                          | null
                          | undefined
                      name?: string | undefined
                  }
                  events?:
                      | {
                            filters?:
                                | {
                                      actions?: any[] | undefined
                                      events?: any[] | undefined
                                      properties?: any[] | undefined
                                  }
                                | null
                                | undefined
                            name?: string | undefined
                        }[]
                      | undefined
                  max_wait_duration: string
              }
            | {
                  delay_duration?: string | undefined
                  delay_until?:
                      | {
                            bytecode?: any
                            bytecode_error?: string | undefined
                            expression: string
                            fallback_timezone?: string | null | undefined
                            offset?: string | undefined
                            timezone?: string | null | undefined
                            use_person_timezone?: boolean | undefined
                        }
                      | undefined
                  max_delay_duration?: string | undefined
              }
            | {
                  inputs: {
                      email: {
                          templating?: 'hog' | 'liquid' | undefined
                          value: {
                              design?: any
                              html?: string | undefined
                              preheader?: string | undefined
                              subject?: string | undefined
                              text?: string | undefined
                              to?:
                                  | {
                                        email: string
                                        name?: string | undefined
                                    }
                                  | undefined
                          }
                      }
                  }
                  message_category_id?: string | null | undefined
                  message_category_type?: 'marketing' | 'transactional' | null | undefined
              }
            | {
                  cohort_id: number | null
                  transition: 'entered' | 'left'
                  type: 'cohort'
              }
            | {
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
                  mappings?:
                      | {
                            disabled?: boolean | undefined
                            filters?: any
                            inputs?:
                                | Record<
                                      string,
                                      {
                                          bytecode?: any
                                          order?: number | undefined
                                          secret?: boolean | undefined
                                          templating?: 'hog' | 'liquid' | undefined
                                          value: any
                                      }
                                  >
                                | null
                                | undefined
                            inputs_schema?:
                                | {
                                      choices?:
                                          | {
                                                label: string
                                                value: string
                                            }[]
                                          | undefined
                                      default?: any
                                      description?: string | undefined
                                      hidden?: boolean | undefined
                                      integration?: string | undefined
                                      integration_field?: string | undefined
                                      integration_key?: string | undefined
                                      key: string
                                      label: string
                                      required?: boolean | undefined
                                      requiredScopes?: string | undefined
                                      requires_field?: string | undefined
                                      secret?: boolean | undefined
                                      templating?: boolean | undefined
                                      type:
                                          | 'boolean'
                                          | 'choice'
                                          | 'customer_analytics_account_properties'
                                          | 'customer_analytics_account_relationships'
                                          | 'dictionary'
                                          | 'email'
                                          | 'integration'
                                          | 'integration_field'
                                          | 'integration_multi'
                                          | 'json'
                                          | 'native_email'
                                          | 'non_failure_status_codes'
                                          | 'number'
                                          | 'posthog_assignee'
                                          | 'posthog_business_hours'
                                          | 'posthog_survey'
                                          | 'posthog_ticket_tags'
                                          | 'replay_vision_scan'
                                          | 'signals_scout'
                                          | 'string'
                                          | 'task_mcp_installations'
                                          | 'task_model'
                                          | 'task_repository'
                                          | 'task_skills'
                                  }[]
                                | undefined
                            name: string
                        }[]
                      | undefined
                  template_id: string
                  template_uuid?: string | undefined
              }
            | {
                  filters: {
                      properties?: any[] | undefined
                  }
                  key_property?: string | undefined
                  table_name: string
                  type: 'data-warehouse-table'
              }
            | {
                  filters: {
                      properties?: any[] | undefined
                  }
                  key_property?: string | undefined
                  table_name: string
                  type: 'data-warehouse-view'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'manual'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'tracking_pixel'
              }
            | {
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
                  template_id: string
                  template_uuid?: string | undefined
                  type: 'webhook'
              }
            | {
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
                  template_id: 'template-twilio'
                  template_uuid?: string | undefined
              }
            | {
                  day:
                      | ('friday' | 'monday' | 'saturday' | 'sunday' | 'thursday' | 'tuesday' | 'wednesday')[]
                      | 'any'
                      | 'weekday'
                      | 'weekend'
                  fallback_timezone?: string | null | undefined
                  time: [string, string] | 'any'
                  timezone: string | null
                  use_person_timezone?: boolean | undefined
              }
            | {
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
            | {
                  click_tracking_enabled?: boolean | undefined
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
                  message_category_id?: string | null | undefined
                  message_category_type?: 'marketing' | 'transactional' | undefined
                  run_link_tag_enabled?: boolean | undefined
                  sensitive?: boolean | undefined
                  skip_frequency_cap?: boolean | undefined
                  template_id: 'template-email'
                  template_uuid?: string | undefined
                  tracking_enabled?: boolean | undefined
                  utm_params?:
                      | {
                            utm_campaign?: string | undefined
                            utm_content?: string | undefined
                            utm_medium?: string | undefined
                            utm_source?: string | undefined
                        }
                      | undefined
                  utm_params_from_default?: ('utm_campaign' | 'utm_content' | 'utm_medium' | 'utm_source')[] | undefined
                  utm_tags_enabled?: boolean | undefined
              }
    }
    setWorkflowActionEdges: (
        actionId: string,
        edges: HogFlow['edges']
    ) => {
        actionId: string
        edges: {
            from: string
            index?: number | undefined
            to: string
            type: 'branch' | 'continue'
        }[]
    }
    setWorkflowInfo: (workflow: Partial<HogFlow>) => {
        workflow: Partial<HogFlow>
    }
    setWorkflowManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setWorkflowValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setWorkflowValues: (values: DeepPartial<HogFlow>) => {
        values: DeepPartial<HogFlow>
    }
    submitWorkflow: () => {
        value: boolean
    }
    submitWorkflowFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitWorkflowRequest: (workflow: HogFlow) => {
        workflow: HogFlow
    }
    submitWorkflowSuccess: (workflow: HogFlow) => {
        workflow: HogFlow
    }
    touchWorkflowField: (key: string) => {
        key: string
    }
    triggerBatchWorkflow: (
        variables: Record<string, any>,
        filters: Extract<
            HogFlowAction['config'],
            {
                type: 'batch'
            }
        >['filters']
    ) => {
        filters: {
            all_roles_unassigned?: boolean | undefined
            assigned_to_user_ids?: number[] | undefined
            assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
            audience_type?: 'accounts' | 'persons' | undefined
            properties: any[]
            tag_names?: string[] | undefined
        }
        variables: Record<string, any>
    }
    triggerManualWorkflow: (variables: Record<string, any>) => {
        variables: Record<string, any>
    }
    workflowCreated: (workflowId: string) => {
        workflowId: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface workflowLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        aiEmailDraftStatus: (
            aiEmailDraftLoading: boolean,
            aiEmailDraftApplied: boolean,
            aiEmailDraft: AiEmailDraftResult | null
        ) => AiEmailDraftStatusProps | null
        logicProps: (arg: WorkflowLogicProps) => WorkflowLogicProps
        workflowUserAccessLevel: (originalWorkflow: HogFlow | null) => AccessControlLevel | null
        isViewOnly: (workflowUserAccessLevel: AccessControlLevel | null) => boolean
        currentSchedule: (schedules: HogFlowSchedule[], selectedScheduleId: string | null) => HogFlowSchedule | null
        pendingSchedule: (
            currentSchedule: HogFlowSchedule | null,
            scheduleState: ScheduleState,
            scheduleStartsAt: string | null,
            scheduleTimezone: string,
            isScheduleRepeating: boolean
        ) =>
            | {
                  rrule: string
                  starts_at: string
                  timezone?: string
              }
            | false
            | null
        hasUnsavedChanges: (
            workflowChanged: boolean,
            pendingSchedule:
                | {
                      rrule: string
                      starts_at: string
                      timezone?: string
                  }
                | false
                | null
        ) => boolean
        workflowLoading: (originalWorkflowLoading: boolean) => boolean
        edgesByActionId: (workflow: HogFlow) => Record<string, HogFlowEdge[]>
        actionValidationErrorsById: (
            workflow: HogFlow,
            hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
            hogFunctionTemplatesByIdLoading: boolean,
            scheduleStartsAt: string | null,
            saveAttemptedActionIds: string[] | null,
            integrations: IntegrationType[] | null
        ) => Record<string, HogFlowActionValidationResult | null>
        actionsWithErrors: (
            workflow: HogFlow,
            actionValidationErrorsById: Record<string, HogFlowActionValidationResult | null>
        ) => HogFlowAction[]
        workflowHasActionErrors: (actionsWithErrors: HogFlowAction[]) => boolean
        autoSaveBlockedByValidation: (workflow: HogFlow) => boolean
        awaitsSenderFix: (workflow: HogFlow, integrations: IntegrationType[] | null) => boolean
        keepsLocalEditsOnExternalEdit: (featureFlags: FeatureFlagsSet) => boolean
        triggerAction: (workflow: HogFlow) => TriggerAction | null
        isRowScopedTrigger: (
            triggerAction:
                | ({
                      config:
                          | {
                                type: 'api'
                            }
                          | {
                                type: 'schedule'
                            }
                          | {
                                filters: {
                                    all_roles_unassigned?: boolean | undefined
                                    assigned_to_user_ids?: number[] | undefined
                                    assignment_status?: 'all' | 'assigned' | 'unassigned' | undefined
                                    audience_type?: 'accounts' | 'persons' | undefined
                                    properties: any[]
                                    tag_names?: string[] | undefined
                                }
                                type: 'batch'
                            }
                          | {
                                filters: {
                                    actions?: any[] | undefined
                                    events?: any[] | undefined
                                    filter_test_accounts?: boolean | undefined
                                    properties?: any[] | undefined
                                }
                                type: 'event'
                            }
                          | {
                                filters: {
                                    events: any[]
                                    properties?: any[] | undefined
                                    source: 'internal-events'
                                }
                                type: 'internal-event'
                            }
                          | {
                                cohort_id: number | null
                                transition: 'entered' | 'left'
                                type: 'cohort'
                            }
                          | {
                                filters: {
                                    properties?: any[] | undefined
                                }
                                key_property?: string | undefined
                                table_name: string
                                type: 'data-warehouse-table'
                            }
                          | {
                                filters: {
                                    properties?: any[] | undefined
                                }
                                key_property?: string | undefined
                                table_name: string
                                type: 'data-warehouse-view'
                            }
                          | {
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
                                template_id: string
                                template_uuid?: string | undefined
                                type: 'manual'
                            }
                          | {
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
                                template_id: string
                                template_uuid?: string | undefined
                                type: 'tracking_pixel'
                            }
                          | {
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
                                template_id: string
                                template_uuid?: string | undefined
                                type: 'webhook'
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
                      type: 'trigger'
                      updated_at?: number | undefined
                  } & Record<string, unknown>)
                | null
        ) => boolean
        workflowSanitized: (
            workflow: HogFlow,
            hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
        ) => HogFlow
        hasStagedDraft: (originalWorkflow: HogFlow | null) => boolean
        emailSendingPause: (originalWorkflow: HogFlow | null) => EmailSendingPause
        showDraftActions: (originalWorkflow: HogFlow | null) => boolean
        publishDisabledReason: (
            hasStagedDraft: boolean,
            hasUnsavedChanges: boolean,
            draftActionPending: 'discard' | 'publish' | null
        ) => string | undefined
        discardDisabledReason: (
            hasStagedDraft: boolean,
            hasUnsavedChanges: boolean,
            draftActionPending: 'discard' | 'publish' | null
        ) => string | undefined
        statusToggleDisabledReason: (workflow: HogFlow, hasUnsavedChanges: boolean) => string | undefined
        manualTriggerDisabledReason: (
            workflow: HogFlow,
            originalWorkflow: HogFlow | null,
            hasUnsavedChanges: boolean,
            workflowUserAccessLevel: AccessControlLevel | null
        ) => string | undefined
    }
}

export type workflowLogicType = MakeLogicType<
    workflowLogicValues,
    workflowLogicActions,
    WorkflowLogicProps,
    workflowLogicMeta
>

function getSaveQueue(
    cache: Record<string, any>,
    values: workflowLogicType['values'],
    props: WorkflowLogicProps
): ResourceSaveQueue {
    return (cache.saveQueue ??= new ResourceSaveQueue({
        resourceType: 'HogFlow',
        getResourceId: () => props.id,
        getLoadedStamp: () => {
            const { updated_at, draft_updated_at } = values.originalWorkflow ?? {}
            return draft_updated_at && updated_at && dayjs(draft_updated_at).isAfter(dayjs(updated_at))
                ? draft_updated_at
                : updated_at
        },
        isBusy: () =>
            values.originalWorkflowLoading ||
            ((cache.saveContexts as SaveContext[] | undefined) ?? []).length > 0 ||
            !!values.draftActionPending,
    }))
}

function senderErrors(
    action: EmailStepAction,
    emailValue: any,
    templating: string | undefined
): Pick<EmailFieldErrors, 'from'> {
    if (action.type === 'email_sandbox') {
        return {}
    }
    return {
        from: !emailValue?.from?.integrationId
            ? 'Choose an email sender, or connect a new one'
            : (getTemplatingError(emailValue?.from?.email, templating) ??
              getTemplatingError(emailValue?.from?.name, templating)),
    }
}

function unusableSenderError(action: HogFlowAction, integrations: IntegrationType[] | null): string | undefined {
    if (action.type !== 'function_email' || !integrations) {
        return undefined
    }
    const from: EmailTemplateFrom | undefined = action.config.inputs?.email?.value?.from
    for (const senderId of selectedSenderIds(from ?? {})) {
        const sender = integrations.find((integration) => integration.kind === 'email' && integration.id === senderId)
        if (sender && !isVerifiedEmailSender(sender)) {
            return "This sender's domain isn't verified yet, so its emails would fail. Verify the domain, or choose a verified sender."
        }
    }
    return undefined
}

function missingStepTemplateIds(
    workflow: HogFlow | null | undefined,
    templatesById: Record<string, HogFunctionTemplateType>
): string[] {
    if (!workflow || Object.keys(templatesById).length === 0) {
        return []
    }
    const missing = new Set<string>()
    for (const action of workflow.actions ?? []) {
        const templateId = (action.config as { template_id?: unknown } | undefined)?.template_id
        if (typeof templateId === 'string' && !templatesById[templateId]) {
            missing.add(templateId)
        }
    }
    return [...missing]
}

function reloadKeepingEdits(
    hasUnsavedChanges: boolean,
    actions: Pick<workflowLogicType['actions'], 'setExternallyEdited' | 'setSyncingExternalEdit' | 'loadWorkflow'>
): void {
    if (hasUnsavedChanges) {
        actions.setExternallyEdited(true)
    } else {
        actions.setSyncingExternalEdit(true)
        actions.loadWorkflow()
    }
}

export const workflowLogic = kea<workflowLogicType>([
    path((key) => ['products', 'workflows', 'frontend', 'Workflows', 'workflowLogic', key]),
    props({ id: 'new' } as WorkflowLogicProps),
    key(workflowLogicKey),
    connect(() => ({
        values: [
            userLogic,
            ['user'],
            projectLogic,
            ['currentProjectId'],
            featureFlagLogic,
            ['featureFlags'],
            integrationsLogic,
            ['integrations'],
        ],
        actions: [workflowsLogic, ['archiveWorkflow'], resourceEditedLogic, ['resourceEdited']],
    })),
    actions({
        partialSetWorkflowActionConfig: (actionId: string, config: Partial<HogFlowAction['config']>) => ({
            actionId,
            config,
        }),
        setWorkflowActionConfig: (actionId: string, config: HogFlowAction['config']) => ({ actionId, config }),
        setWorkflowAction: (actionId: string, action: HogFlowAction) => ({ actionId, action }),
        setWorkflowActionEdges: (actionId: string, edges: HogFlow['edges']) => ({ actionId, edges }),
        setWorkflowInfo: (workflow: Partial<HogFlow>) => ({ workflow }),
        setScheduleState: (scheduleState: ScheduleState, source: 'picker' | 'natural_language' = 'picker') => ({
            scheduleState,
            source,
        }),
        setScheduleStartsAt: (startsAt: string | null) => ({ startsAt }),
        setScheduleStartsAtFromPicker: (pickerDate: string | null) => ({ pickerDate }),
        setScheduleTimezone: (timezone: string, previousTimezone?: string) => ({ timezone, previousTimezone }),
        setScheduleRepeating: (repeating: boolean) => ({ repeating }),
        setSchedules: (schedules: HogFlowSchedule[]) => ({ schedules }),
        restoreScheduleEdits: (edits: ScheduleEdits) => ({ edits }),
        saveWorkflowPartial: (
            workflow: Partial<HogFlow>,
            sandboxSenderConfirmed: boolean = false,
            sandboxSenderWarned: boolean = false
        ) => ({
            workflow,
            sandboxSenderConfirmed,
            sandboxSenderWarned,
        }),
        markSaveAttempted: (actionIds: string[]) => ({ actionIds }),
        triggerManualWorkflow: (variables: Record<string, any>) => ({
            variables,
        }),
        triggerBatchWorkflow: (
            variables: Record<string, any>,
            filters: Extract<HogFlowAction['config'], { type: 'batch' }>['filters']
        ) => ({
            variables,
            filters,
        }),
        addSchedule: true,
        setAddingSchedule: (adding: boolean) => ({ adding }),
        selectSchedule: (schedule: HogFlowSchedule) => ({ schedule }),
        deleteSchedule: (scheduleId: string) => ({ scheduleId }),
        deleteScheduleFailure: (scheduleId: string) => ({ scheduleId }),
        discardChanges: true,
        duplicate: true,
        autoSaveWorkflow: true,
        markAutoSave: (isAutoSave: boolean) => ({ isAutoSave }),
        setAutoSaveEnabled: (enabled: boolean) => ({ enabled }),
        clearAutoSavePending: true,
        setExternallyEdited: (externallyEdited: boolean) => ({ externallyEdited }),
        setSyncingExternalEdit: (syncing: boolean) => ({ syncing }),
        setSaveBaseUpdatedAt: (updatedAt: string | null) => ({ updatedAt }),
        keepMyWorkflowVersion: true,
        publishDraft: true,
        confirmPublishDraft: (confirmToken: string, sandboxSenderWarned: boolean) => ({
            confirmToken,
            sandboxSenderWarned,
        }),
        discardDraft: true,
        enableBlocked: true,
        workflowCreated: (workflowId: string) => ({ workflowId }),
        leaveConfirmed: true,
        confirmDiscardDraft: true,
        setDraftActionPending: (pending: 'publish' | 'discard' | null) => ({ pending }),
        setCheckingSandboxSender: (checking: boolean) => ({ checking }),
        replayDeferredResourceEdited: true,
        resumeEmailSending: true,
        confirmResumeEmailSending: true,
        setResumeEmailSendingPending: (pending: boolean) => ({ pending }),
        markAiEmailDraftApplied: true,
    }),
    loaders(({ props, values, actions, cache }) => ({
        aiEmailDraft: [
            null as AiEmailDraftResult | null,
            {
                loadAiEmailDraft: async (request: EmailDraftRequestApi) =>
                    await requestAiEmailDraft(String(values.currentProjectId), request),
            },
        ],
        originalWorkflow: [
            null as HogFlow | null,
            {
                loadWorkflow: async () => {
                    if (!props.id || props.id === 'new') {
                        if (props.editTemplateId) {
                            const templateWorkflow = await api.hogFlowTemplates.getHogFlowTemplate(props.editTemplateId)
                            return {
                                ...templateWorkflow,
                                status: 'draft' as const,
                            } as HogFlow
                        }
                        if (props.templateId) {
                            const templateWorkflow = await api.hogFlowTemplates.getHogFlowTemplate(props.templateId)

                            const newWorkflow = {
                                ...templateWorkflow,
                                name: templateWorkflow.name,
                                status: 'draft' as const,
                                version: 1,
                            }
                            delete (newWorkflow as any).id
                            delete (newWorkflow as any).team_id
                            delete (newWorkflow as any).created_at
                            delete (newWorkflow as any).updated_at
                            delete (newWorkflow as any).created_by

                            const templateTriggerConfig = parseWorkflowTriggerPrefill(props.triggerPrefill)
                            const templated = templateTriggerConfig
                                ? withTriggerConfig(newWorkflow as HogFlow, templateTriggerConfig)
                                : (newWorkflow as HogFlow)
                            return (await withDefaultEmailSender(templated)) as typeof newWorkflow
                        }
                        const triggerConfig = parseWorkflowTriggerPrefill(props.triggerPrefill)
                        const messageTemplate =
                            triggerConfig?.type === 'event' ? await loadEmailTemplate(props.messageTemplateId) : null
                        if (triggerConfig && messageTemplate) {
                            return await withDefaultEmailSender(
                                templatePrefilledWorkflow(NEW_WORKFLOW, triggerConfig, messageTemplate)
                            )
                        }
                        if (triggerConfig) {
                            const prefilled = prefilledWorkflow(
                                NEW_WORKFLOW,
                                triggerConfig,
                                parseMessageDraftPrefill(props.emailPrefill)
                            )
                            const emailAction = prefilled.actions.find((action) => action.type === 'function_email')
                            const brand = emailAction
                                ? await loadEmailBrand(
                                      String(values.currentProjectId),
                                      (emailAction.config as Record<string, any>).inputs?.email?.value ?? {}
                                  )
                                : null
                            cache.emailBrand = brand
                            return await withDefaultEmailSender(withEmailBrand(prefilled, brand))
                        }
                        return { ...NEW_WORKFLOW }
                    }

                    return api.hogFlows.getHogFlow(props.id)
                },
                saveWorkflow: async (updates: HogFlow) => {
                    const initiatedByAutoSave = values.isAutoSave
                    const saveContexts = (cache.saveContexts ??= []) as SaveContext[]
                    const keepsFormEdits = cache.nextSaveKeepsFormEdits === true
                    const saveContext: SaveContext = {
                        initiatedByAutoSave,
                        pendingSchedule: keepsFormEdits ? false : values.pendingSchedule,
                        scheduleId: values.currentSchedule?.id,
                        moveToBroadcastIds: (cache.nextSaveMovesWorkflowIds ?? []) as string[],
                        keepsFormEdits,
                        editVersion: values.workflowEditVersion,
                        stepsNeedingWork: keepsFormEdits ? [] : values.actionsWithErrors.map((action) => action.name),
                    }
                    saveContexts.push(saveContext)
                    cache.nextSaveMovesWorkflowIds = []
                    cache.nextSaveKeepsFormEdits = false
                    const isStatusSave = cache.nextSaveChangesStatus === true
                    cache.nextSaveChangesStatus = false
                    const sandboxSenderWarned: boolean | undefined = cache.nextSaveSandboxSenderWarned
                    cache.nextSaveSandboxSenderWarned = undefined
                    const createsBroadcast = cache.nextSaveCreatesBroadcast === true
                    cache.nextSaveCreatesBroadcast = false

                    const runSave = async (): Promise<HogFlow> => {
                        updates = sanitizeWorkflow(updates, values.hogFunctionTemplatesById)

                        if (!props.id || props.id === 'new') {
                            const teamId = String(ApiConfig.getCurrentTeamId())
                            const result = (await hogFlowsCreate(teamId, {
                                ...updates,
                                ...(createsBroadcast ? { origin_product: 'broadcasts' } : {}),
                                ...(props.entryAttemptId ? { entry_attempt_id: props.entryAttemptId } : {}),
                            } as unknown as Parameters<typeof hogFlowsCreate>[1])) as unknown as HogFlow
                            actions.workflowCreated(result.id)

                            if (props.templateId) {
                                posthog.capture('hog_flow_created_from_template', {
                                    workflow_id: result.id,
                                    template_id: props.templateId,
                                })
                            }
                            if (props.entrySource) {
                                saveEntrySource(result.id, props.entrySource)
                            }
                            if (createsBroadcast) {
                                // pinned: analytics event name
                                posthog.capture('broadcast draft created', {
                                    broadcast_id: result.id,
                                    entry_source: props.entrySource ?? null,
                                    created_from: 'workflow_editor',
                                })
                                if (saveContext.moveToBroadcastIds.length > 0) {
                                    saveContext.movedToBroadcasts = await moveWorkflowsToBroadcasts(
                                        teamId,
                                        saveContext.moveToBroadcastIds
                                    )
                                    posthog.capture('workflows moved to broadcasts', {
                                        requested: saveContext.moveToBroadcastIds.length,
                                        moved: saveContext.movedToBroadcasts,
                                    })
                                }
                            } else {
                                // pinned: analytics event name
                                posthog.capture('workflow draft created', {
                                    workflow_id: result.id,
                                    entry_source: props.entrySource ?? null,
                                    start_path: workflowStartPath(props),
                                    template_id: props.templateId ?? null,
                                })
                            }
                            return result
                        }

                        const latest = (cache.lastSavedWorkflow as HogFlow | undefined) ?? values.originalWorkflow
                        const baseline = latest
                            ? sanitizeWorkflow(
                                  JSON.parse(JSON.stringify(withStagedDraft(latest))),
                                  values.hogFunctionTemplatesById
                              )
                            : null
                        const contentChanged =
                            !baseline ||
                            WORKFLOW_CONTENT_FIELDS.some(
                                (field) => !objectsEqual((updates as any)[field], (baseline as any)[field])
                            )
                        const isStatusTransition = isStatusSave && !!latest && updates.status !== latest.status
                        const stagingDraft =
                            latest?.status === 'active' && updates.status === 'active' && contentChanged
                        const payload: Partial<HogFlow> & { sandbox_sender_warned?: boolean } =
                            isStatusTransition || (latest?.status === 'active' && !contentChanged)
                                ? omitWorkflowContent(updates)
                                : { ...updates }
                        if (!isStatusSave) {
                            delete payload.status
                        }
                        if (sandboxSenderWarned !== undefined) {
                            payload.sandbox_sender_warned = sandboxSenderWarned
                        }
                        const liveBase = latest?.updated_at
                        const includesStagedDraft =
                            !stagingDraft && !isStatusTransition && latest?.status !== 'active' && !!latest?.draft
                        const newestBase =
                            latest?.draft_updated_at && liveBase && dayjs(latest.draft_updated_at).isAfter(liveBase)
                                ? latest.draft_updated_at
                                : liveBase
                        const loadedBase = stagingDraft
                            ? (latest?.draft_updated_at ?? liveBase)
                            : includesStagedDraft
                              ? newestBase
                              : liveBase

                        try {
                            // nosemgrep: prefer-codegen-api-namespaced-workflows
                            const result = await api.hogFlows.updateHogFlow(props.id, {
                                ...payload,
                                ...(stagingDraft ? { stage_draft: true } : {}),
                                ...(includesStagedDraft ? { includes_staged_draft: true } : {}),
                                ...(stagingDraft && liveBase ? { base_live_updated_at: liveBase } : {}),
                                base_updated_at: values.saveBaseUpdatedAt ?? loadedBase ?? null,
                            })
                            cache.lastSavedWorkflow = result
                            return result
                        } catch (error) {
                            if (error instanceof ApiError && error.status === 409) {
                                if (
                                    initiatedByAutoSave &&
                                    values.pendingSchedule === false &&
                                    values.keepsLocalEditsOnExternalEdit
                                ) {
                                    actions.setSyncingExternalEdit(true)
                                    actions.loadWorkflow()
                                } else {
                                    actions.setExternallyEdited(true)
                                }
                            }
                            throw error
                        }
                    }

                    return getSaveQueue(cache, values, props).run(runSave)
                },
            },
        ],
    })),
    lazyLoaders(({ values }) => ({
        hogFunctionTemplatesById: [
            {} as Record<string, HogFunctionTemplateType>,
            {
                loadHogFunctionTemplatesById: async () => {
                    const allTemplates = await api.hogFunctions.listTemplates({
                        types: ['destination', 'source_webhook'],
                    })

                    const allTemplatesById = allTemplates.results.reduce(
                        (acc, template) => {
                            acc[template.id] = template
                            return acc
                        },
                        {} as Record<string, HogFunctionTemplateType>
                    )

                    return allTemplatesById
                },
                loadMissingHogFunctionTemplates: async (templateIds: string[]) => {
                    const fetched = await Promise.all(
                        templateIds.map((templateId) =>
                            api.hogFunctions.getTemplate(encodeURIComponent(templateId)).catch((error) => {
                                if (error?.status === 404) {
                                    return null
                                }
                                throw error
                            })
                        )
                    )
                    const added = { ...values.hogFunctionTemplatesById }
                    for (const template of fetched) {
                        if (template) {
                            added[template.id] = template
                        }
                    }
                    return added
                },
            },
        ],
    })),
    forms(({ actions, values, cache, props }) => ({
        workflow: {
            defaults: NEW_WORKFLOW,
            errors: ({ name, actions, status }) => {
                const errors = {
                    name: !name ? 'Name is required' : undefined,
                    actions:
                        status === 'active' &&
                        actions.some((action) => !(values.actionValidationErrorsById[action.id]?.valid ?? true))
                            ? 'Some fields need work'
                            : undefined,
                } as DeepPartialMap<HogFlow, ValidationErrorType>

                return errors
            },
            submit: async (workflow) => {
                if (!workflow) {
                    return
                }

                if (
                    (!props.id || props.id === 'new') &&
                    !props.editTemplateId &&
                    workflow.exit_condition === 'exit_only_at_end' &&
                    isBroadcastShaped(workflow.actions) &&
                    canEditInWizard(workflow.actions, workflow.edges)
                ) {
                    const others = await loadBroadcastConversionCandidates(String(ApiConfig.getCurrentTeamId()))
                    const choice = await confirmCreateAsBroadcast(others)
                    posthog.capture('workflow broadcast suggestion answered', {
                        choice: choice ?? 'dismissed',
                        other_workflows: others.length,
                    })
                    if (!choice) {
                        return
                    }
                    cache.nextSaveCreatesBroadcast = choice !== 'workflow'
                    cache.nextSaveMovesWorkflowIds =
                        choice === 'broadcast_and_move' ? others.map((other) => other.id) : []
                }

                actions.saveWorkflow(workflow)
                await (cache.saveQueue as ResourceSaveQueue | undefined)?.whenIdle()
            },
        },
    })),
    reducers({
        aiEmailDraftApplied: [
            false,
            {
                markAiEmailDraftApplied: () => true,
            },
        ],
        schedules: [
            [] as HogFlowSchedule[],
            {
                setSchedules: (_, { schedules }) => schedules,
            },
        ],
        addingSchedule: [
            false as boolean,
            {
                setAddingSchedule: (_, { adding }) => adding,
            },
        ],
        selectedScheduleId: [
            null as string | null,
            {
                selectSchedule: (_, { schedule }) => schedule.id,
                setSchedules: (selectedId, { schedules }) =>
                    schedules.some((schedule) => schedule.id === selectedId) ? selectedId : (schedules[0]?.id ?? null),
            },
        ],
        scheduleState: [
            { ...DEFAULT_STATE } as ScheduleState,
            {
                setScheduleState: (_, { scheduleState }) => scheduleState,
                restoreScheduleEdits: (_, { edits }) => edits.scheduleState,
                setSchedules: (_, { schedules }) => {
                    const schedule = schedules[0]
                    if (schedule && !isOneTimeSchedule(schedule.rrule)) {
                        return parseRRuleToState(schedule.rrule)
                    }
                    return { ...DEFAULT_STATE }
                },
                selectSchedule: (_, { schedule }) =>
                    isOneTimeSchedule(schedule.rrule) ? { ...DEFAULT_STATE } : parseRRuleToState(schedule.rrule),
            },
        ],
        scheduleStartsAt: [
            null as string | null,
            {
                setScheduleStartsAt: (_, { startsAt }) => startsAt,
                restoreScheduleEdits: (_, { edits }) => edits.scheduleStartsAt,
                setSchedules: (_, { schedules }) => schedules[0]?.starts_at ?? null,
                selectSchedule: (_, { schedule }) => schedule.starts_at,
            },
        ],
        scheduleTimezone: [
            dayjs.tz.guess() as string,
            {
                setScheduleTimezone: (_, { timezone }) => timezone,
                restoreScheduleEdits: (_, { edits }) => edits.scheduleTimezone,
                setSchedules: (_, { schedules }) => schedules[0]?.timezone ?? dayjs.tz.guess(),
                selectSchedule: (_, { schedule }) => schedule.timezone ?? dayjs.tz.guess(),
            },
        ],
        isScheduleRepeating: [
            false as boolean,
            {
                setScheduleRepeating: (_, { repeating }) => repeating,
                restoreScheduleEdits: (_, { edits }) => edits.isScheduleRepeating,
                setSchedules: (_, { schedules }) => {
                    const schedule = schedules[0]
                    return !!schedule && !isOneTimeSchedule(schedule.rrule)
                },
                selectSchedule: (_, { schedule }) => !isOneTimeSchedule(schedule.rrule),
            },
        ],
        scheduleConfigSources: [
            { picker: false, natural_language: false } as { picker: boolean; natural_language: boolean },
            {
                setScheduleState: (state, { source }) => ({ ...state, [source]: true }),
                restoreScheduleEdits: (_, { edits }) => edits.scheduleConfigSources,
                setSchedules: () => ({ picker: false, natural_language: false }),
            },
        ],
        isAutoSave: [
            false as boolean,
            {
                markAutoSave: (_, { isAutoSave }) => isAutoSave,
                submitWorkflow: () => false,
                saveWorkflowPartial: () => false,
            },
        ],
        lastSavedAt: [
            null as string | null,
            {
                saveWorkflowSuccess: () => dayjs().toISOString(),
                loadWorkflowSuccess: (_, { originalWorkflow }) =>
                    (originalWorkflow as HogFlow | null)?.draft_updated_at ?? originalWorkflow?.updated_at ?? null,
            },
        ],
        isAutoSavePending: [
            false as boolean,
            {
                autoSaveWorkflow: () => true,
                clearAutoSavePending: () => false,
                saveWorkflowSuccess: () => false,
                saveWorkflowFailure: () => false,
                resetWorkflow: () => false,
                setAutoSaveEnabled: (_, { enabled }) => (!enabled ? false : _),
            },
        ],
        autoSaveEnabled: [
            true as boolean,
            {
                setAutoSaveEnabled: (_, { enabled }) => enabled,
            },
        ],
        workflowEditVersion: [
            0,
            {
                setWorkflowValue: (state) => state + 1,
                setWorkflowValues: (state) => state + 1,
            },
        ],
        saveAttemptedActionIds: [
            null as string[] | null,
            {
                markSaveAttempted: (_, { actionIds }) => actionIds,
                loadWorkflowSuccess: () => null,
            },
        ],
        externallyEdited: [
            false as boolean,
            {
                setExternallyEdited: (_, { externallyEdited }) => externallyEdited,
                loadWorkflowSuccess: () => false,
                saveWorkflowSuccess: () => false,
            },
        ],
        isSyncingExternalEdit: [
            false as boolean,
            {
                setSyncingExternalEdit: (_, { syncing }) => syncing,
                loadWorkflowSuccess: () => false,
                loadWorkflowFailure: () => false,
            },
        ],
        saveBaseUpdatedAt: [
            null as string | null,
            {
                setSaveBaseUpdatedAt: (_, { updatedAt }) => updatedAt,
                loadWorkflowSuccess: () => null,
                saveWorkflowSuccess: () => null,
            },
        ],
        draftActionPending: [
            null as 'publish' | 'discard' | null,
            {
                setDraftActionPending: (_, { pending }) => pending,
            },
        ],
        checkingSandboxSender: [
            false,
            {
                setCheckingSandboxSender: (_, { checking }) => checking,
            },
        ],
        resumeEmailSendingPending: [
            false,
            {
                setResumeEmailSendingPending: (_, { pending }) => pending,
            },
        ],
    }),
    selectors({
        aiEmailDraftStatus: [
            (s) => [s.aiEmailDraftLoading, s.aiEmailDraftApplied, s.aiEmailDraft],
            (loading: boolean, applied: boolean, result: AiEmailDraftResult | null): AiEmailDraftStatusProps | null => {
                if (loading) {
                    return { status: 'loading' }
                }
                if (applied) {
                    return { status: 'applied' }
                }
                const message = aiEmailDraftFailureMessage(result)
                return message ? { status: 'failed', message } : null
            },
        ],
        logicProps: [
            () => [(_, props: WorkflowLogicProps) => props],
            (props: WorkflowLogicProps): WorkflowLogicProps => props,
        ],
        workflowUserAccessLevel: [
            (s) => [s.originalWorkflow],
            (originalWorkflow: HogFlow | null): AccessControlLevel | null =>
                originalWorkflow?.user_access_level ?? null,
        ],
        isViewOnly: [
            (s) => [s.workflowUserAccessLevel],
            (workflowUserAccessLevel: AccessControlLevel | null): boolean => !hasEditAccess(workflowUserAccessLevel),
        ],
        currentSchedule: [
            (s) => [s.schedules, s.selectedScheduleId],
            (schedules: HogFlowSchedule[], selectedScheduleId: string | null): HogFlowSchedule | null =>
                schedules.find((schedule) => schedule.id === selectedScheduleId) ?? schedules[0] ?? null,
        ],
        pendingSchedule: [
            (s) => [s.currentSchedule, s.scheduleState, s.scheduleStartsAt, s.scheduleTimezone, s.isScheduleRepeating],
            (
                currentSchedule: HogFlowSchedule | null,
                scheduleState: ScheduleState,
                scheduleStartsAt: string | null,
                scheduleTimezone: string,
                isScheduleRepeating: boolean
            ): { rrule: string; starts_at: string; timezone?: string } | null | false => {
                if (!scheduleStartsAt) {
                    return currentSchedule ? null : false
                }

                const rrule = isScheduleRepeating ? stateToRRule(scheduleState, scheduleStartsAt) : ONE_TIME_RRULE
                const newSchedule = { rrule, starts_at: scheduleStartsAt, timezone: scheduleTimezone }

                if (!currentSchedule) {
                    return newSchedule
                }

                const savedStartsAt = currentSchedule.starts_at
                const savedRRule = isOneTimeSchedule(currentSchedule.rrule)
                    ? ONE_TIME_RRULE
                    : stateToRRule(parseRRuleToState(currentSchedule.rrule), savedStartsAt)
                const savedTimezone = currentSchedule.timezone ?? dayjs.tz.guess()

                if (rrule === savedRRule && scheduleStartsAt === savedStartsAt && scheduleTimezone === savedTimezone) {
                    return false
                }

                return newSchedule
            },
        ],
        hasUnsavedChanges: [
            (s) => [s.workflowChanged, s.pendingSchedule],
            (
                formChanged: boolean,
                pendingSchedule:
                    | {
                          rrule: string
                          starts_at: string
                          timezone?: string
                      }
                    | false
                    | null
            ): boolean => formChanged || pendingSchedule !== false,
        ],
        workflowLoading: [
            (s) => [s.originalWorkflowLoading],
            (originalWorkflowLoading: boolean) => originalWorkflowLoading,
        ],
        edgesByActionId: [
            (s) => [s.workflow],
            (workflow: HogFlow): Record<string, HogFlowEdge[]> => {
                return workflow.edges.reduce(
                    (acc, edge) => {
                        if (!acc[edge.from]) {
                            acc[edge.from] = []
                        }
                        acc[edge.from].push(edge)

                        if (!acc[edge.to]) {
                            acc[edge.to] = []
                        }
                        acc[edge.to].push(edge)

                        return acc
                    },
                    {} as Record<string, HogFlowEdge[]>
                )
            },
        ],

        actionValidationErrorsById: [
            (s) => [
                s.workflow,
                s.hogFunctionTemplatesById,
                s.hogFunctionTemplatesByIdLoading,
                s.scheduleStartsAt,
                s.saveAttemptedActionIds,
                s.integrations,
            ],
            (
                workflow: HogFlow,
                hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
                hogFunctionTemplatesByIdLoading: boolean,
                scheduleStartsAt: string | null,
                saveAttemptedActionIds: string[] | null,
                integrations: IntegrationType[] | null
            ): Record<string, HogFlowActionValidationResult | null> => {
                const triggerAction = workflow.actions.find((a) => a.type === 'trigger')
                const isRowScopedTrigger =
                    triggerAction?.type === 'trigger' && ROW_SCOPED_TRIGGER_TYPES.has(triggerAction.config?.type)

                return workflow.actions.reduce(
                    (acc, action) => {
                        const result: HogFlowActionValidationResult = {
                            valid: true,
                            schema: null,
                            errors: {},
                            warnings: {},
                        }

                        if (isRowScopedTrigger && PERSON_DEPENDENT_ACTION_TYPES.has(action.type)) {
                            result.valid = false
                            result.errors = {
                                _action:
                                    'This step relies on person data, which is not available for data warehouse table triggers',
                            }
                            acc[action.id] = result
                            return acc
                        }

                        const schemaValidation = HogFlowActionSchema.safeParse(action)

                        if (!schemaValidation.success) {
                            result.valid = false
                            result.schema = schemaValidation.error
                        } else if (isEmailStep(action)) {
                            const emailValue = action.config.inputs?.email?.value as any | undefined
                            const emailTemplating = action.config.inputs?.email?.templating

                            const bodyError =
                                !emailValue?.html && !emailValue?.text
                                    ? 'Add some content to the email body'
                                    : ((emailValue?.html
                                          ? getTemplatingError(emailValue?.html, emailTemplating)
                                          : undefined) ??
                                      (emailValue?.text
                                          ? getTemplatingError(emailValue?.text, emailTemplating)
                                          : undefined))

                            const emailErrors: EmailFieldErrors = {
                                body: bodyError,
                                subject: !emailValue?.subject
                                    ? 'Add a subject line'
                                    : getTemplatingError(emailValue?.subject, emailTemplating),
                                ...senderErrors(action, emailValue, emailTemplating),
                                to: !emailValue?.to?.email
                                    ? 'Add a recipient'
                                    : getTemplatingError(emailValue?.to?.email, emailTemplating),
                            }

                            const unusableSender = unusableSenderError(action, integrations)
                            emailErrors.from = unusableSender ?? emailErrors.from

                            const hasEmailErrors = Object.values(emailErrors).some((v) => !!v)

                            if (hasEmailErrors) {
                                result.valid = false
                                if (saveAttemptedActionIds?.includes(action.id)) {
                                    result.emailErrors = emailErrors
                                } else if (unusableSender) {
                                    result.emailErrors = { from: unusableSender }
                                }
                            }
                        } else if (isFunctionAction(action) && action.config.template_id === 'template-native-push') {
                            const channels = action.config.inputs?.channels?.value
                            if (!Array.isArray(channels) || channels.length === 0) {
                                result.valid = false
                                result.errors = {
                                    ...result.errors,
                                    channels: 'Select at least one channel to send this notification',
                                }
                            }
                            const title = action.config.inputs?.title?.value
                            if (
                                action.config.inputs?.delivery?.value !== 'silent' &&
                                !(typeof title === 'string' && title.trim())
                            ) {
                                result.valid = false
                                result.errors = { ...result.errors, title: 'Add a notification title' }
                            }
                        }

                        if (
                            (isFunctionAction(action) || isTriggerFunction(action)) &&
                            !hogFunctionTemplatesByIdLoading
                        ) {
                            const template = hogFunctionTemplatesById[action.config.template_id]
                            if (!template) {
                                result.valid = false
                                result.errors = {
                                    ...result.errors,
                                    _template_id: 'Template not found',
                                }
                            } else {
                                const configValidation = CyclotronJobInputsValidation.validate(
                                    action.config.inputs,
                                    template.inputs_schema ?? [],
                                    integrations
                                )
                                result.valid = result.valid && configValidation.valid
                                result.errors = { ...configValidation.errors, ...result.errors }
                                result.warnings = { ...result.warnings, ...configValidation.warnings }

                                if (action.type === 'function_email') {
                                    delete result.errors.email
                                }
                            }
                        }

                        if (action.type === 'trigger') {
                            const registeredTypes = getRegisteredTriggerTypes()
                            const matchingType = registeredTypes.find((t) => t.matchConfig?.(action.config))

                            if (matchingType?.validate) {
                                const triggerValidation = matchingType.validate(action.config)
                                if (triggerValidation && !triggerValidation.valid) {
                                    result.valid = false
                                    result.errors = { ...result.errors, ...triggerValidation.errors }
                                }
                            } else if (action.config.type === 'event') {
                                if (!action.config.filters?.events?.length && !action.config.filters?.actions?.length) {
                                    result.valid = false
                                    result.errors = {
                                        filters: 'At least one event or action is required',
                                    }
                                }
                            } else if (action.config.type === 'schedule') {
                                if (!scheduleStartsAt) {
                                    result.valid = false
                                    result.errors = {
                                        schedule: 'A start date is required for schedule triggers',
                                    }
                                }
                            } else if (action.config.type === 'batch') {
                                if (
                                    action.config.filters.audience_type !== 'accounts' &&
                                    !action.config.filters.properties?.length
                                ) {
                                    result.valid = false
                                    result.errors = {
                                        filters: 'At least one property filter is required for batch workflows',
                                    }
                                }
                            }
                        }

                        acc[action.id] = result
                        return acc
                    },
                    {} as Record<string, HogFlowActionValidationResult>
                )
            },
        ],

        actionsWithErrors: [
            (s) => [s.workflow, s.actionValidationErrorsById],
            (
                workflow: HogFlow,
                actionValidationErrorsById: Record<string, HogFlowActionValidationResult | null>
            ): HogFlowAction[] => {
                return workflow.actions.filter((action) => !(actionValidationErrorsById[action.id]?.valid ?? true))
            },
        ],

        workflowHasActionErrors: [
            (s) => [s.actionsWithErrors],
            (actionsWithErrors: HogFlowAction[]): boolean => actionsWithErrors.length > 0,
        ],

        autoSaveBlockedByValidation: [(s) => [s.workflow], (workflow: HogFlow): boolean => !workflow.name],
        awaitsSenderFix: [
            (s) => [s.workflow, s.integrations],
            (workflow: HogFlow, integrations: IntegrationType[] | null): boolean =>
                workflow.actions.some((action) => !!unusableSenderError(action, integrations)),
        ],
        keepsLocalEditsOnExternalEdit: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.WORKFLOWS_KEEP_LOCAL_EDITS],
        ],

        triggerAction: [
            (s) => [s.workflow],
            (workflow: HogFlow): TriggerAction | null => {
                return (workflow.actions.find((action) => action.type === 'trigger') as TriggerAction) ?? null
            },
        ],

        isRowScopedTrigger: [
            (s) => [s.triggerAction],
            (triggerAction: TriggerAction | null): boolean =>
                ROW_SCOPED_TRIGGER_TYPES.has(triggerAction?.config?.type ?? ''),
        ],

        workflowSanitized: [
            (s) => [s.workflow, s.hogFunctionTemplatesById],
            (workflow: HogFlow, hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>): HogFlow => {
                return sanitizeWorkflow(workflow, hogFunctionTemplatesById)
            },
        ],

        hasStagedDraft: [
            (s) => [s.originalWorkflow],
            (originalWorkflow: HogFlow | null): boolean => !!originalWorkflow?.draft,
        ],

        emailSendingPause: [
            (s) => [s.originalWorkflow],
            (originalWorkflow: HogFlow | null): EmailSendingPause => emailSendingPause(originalWorkflow),
        ],

        showDraftActions: [
            (s) => [s.originalWorkflow],
            (originalWorkflow: HogFlow | null): boolean =>
                originalWorkflow?.status === 'active' && !!originalWorkflow?.id,
        ],

        publishDisabledReason: [
            (s) => [s.hasStagedDraft, s.hasUnsavedChanges, s.draftActionPending],
            (
                hasStagedDraft: boolean,
                hasUnsavedChanges: boolean,
                draftActionPending: 'publish' | 'discard' | null
            ): string | undefined => {
                if (draftActionPending === 'discard') {
                    return 'Discarding is in progress'
                }
                if (hasUnsavedChanges) {
                    return 'Save your changes first'
                }
                return hasStagedDraft ? undefined : 'No changes staged to publish'
            },
        ],

        discardDisabledReason: [
            (s) => [s.hasStagedDraft, s.hasUnsavedChanges, s.draftActionPending],
            (
                hasStagedDraft: boolean,
                hasUnsavedChanges: boolean,
                draftActionPending: 'publish' | 'discard' | null
            ): string | undefined => {
                if (draftActionPending === 'publish') {
                    return 'Publishing is in progress'
                }
                if (hasUnsavedChanges) {
                    return 'Save or clear your changes first'
                }
                return hasStagedDraft ? undefined : 'No changes staged to discard'
            },
        ],

        statusToggleDisabledReason: [
            (s) => [s.workflow, s.hasUnsavedChanges],
            (workflow: HogFlow, hasUnsavedChanges: boolean): string | undefined => {
                if (workflow?.status !== 'active' && hasUnsavedChanges) {
                    return 'Save changes first'
                }
                return undefined
            },
        ],

        manualTriggerDisabledReason: [
            (s) => [s.workflow, s.originalWorkflow, s.hasUnsavedChanges, s.workflowUserAccessLevel],
            (
                workflow: HogFlow,
                originalWorkflow: HogFlow | null,
                hasUnsavedChanges: boolean,
                workflowUserAccessLevel: AccessControlLevel | null
            ): string | undefined => {
                const accessDisabledReason = getAccessControlDisabledReason(
                    AccessControlResourceType.Workflow,
                    AccessControlLevel.Editor,
                    workflowUserAccessLevel ?? undefined
                )
                if (accessDisabledReason) {
                    return accessDisabledReason
                }
                if (workflow?.status !== 'active') {
                    return 'Must enable workflow to use trigger'
                }
                if (hasUnsavedChanges) {
                    return 'Save changes first'
                }
                if (originalWorkflow?.draft && originalWorkflow.trigger?.type !== workflow?.trigger?.type) {
                    return 'Publish your draft first. The live workflow still uses its published trigger.'
                }
                return undefined
            },
        ],
    }),
    listeners(({ actions, values, props, cache, selectors }) => ({
        setScheduleStartsAtFromPicker: ({ pickerDate }) => {
            if (!pickerDate) {
                actions.setScheduleStartsAt(null)
                return
            }
            const wallClock = dayjs(pickerDate).startOf('minute').format('YYYY-MM-DDTHH:mm:ss')
            actions.setScheduleStartsAt(dayjs.tz(wallClock, values.scheduleTimezone).toISOString())
        },
        setScheduleTimezone: ({ timezone, previousTimezone }) => {
            const oldTz = previousTimezone ?? dayjs.tz.guess()
            if (values.scheduleStartsAt) {
                const wallClock = dayjs(values.scheduleStartsAt).tz(oldTz).format('YYYY-MM-DDTHH:mm:ss')
                actions.setScheduleStartsAt(dayjs.tz(wallClock, timezone).toISOString())
            }
        },
        resetWorkflow: () => {
            actions.setSchedules(values.schedules)
        },
        resourceEdited: ({ event }) => {
            if (getSaveQueue(cache, values, props).classify(event) !== 'external') {
                return
            }
            const autoSaveCanFlush =
                values.autoSaveEnabled && !values.autoSaveBlockedByValidation && values.pendingSchedule === false
            if (values.hasUnsavedChanges && !(autoSaveCanFlush && values.keepsLocalEditsOnExternalEdit)) {
                actions.setExternallyEdited(true)
            } else {
                actions.setSyncingExternalEdit(true)
                actions.loadWorkflow()
            }
        },
        publishDraft: async () => {
            if (!props.id || props.id === 'new' || values.draftActionPending) {
                return
            }
            if (emailTemplaterLogic.findMounted()) {
                actions.setDraftActionPending('publish')
                let emailEditSaved: boolean
                try {
                    emailEditSaved = await latestEmailEditSaved()
                } finally {
                    actions.setDraftActionPending(null)
                }
                if (!emailEditSaved) {
                    return
                }
            }
            if (values.publishDisabledReason) {
                lemonToast.warning(values.publishDisabledReason)
                return
            }
            if (values.workflowHasActionErrors) {
                actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
                const names = values.actionsWithErrors.map((action) => action.name).join(', ')
                lemonToast.error(`Fix these steps before publishing: ${names}`)
                return
            }
            actions.setDraftActionPending('publish')
            let preview
            try {
                preview = await hogFlowsPublishCreate(String(ApiConfig.getCurrentTeamId()), props.id, {
                    confirm: false,
                })
            } catch {
                lemonToast.error('Could not load the publish preview. Please try again.')
                return
            } finally {
                actions.setDraftActionPending(null)
                if (!values.hasUnsavedChanges) {
                    actions.replayDeferredResourceEdited()
                }
            }
            if ((values.originalWorkflow?.draft_updated_at ?? null) !== (preview.draft_updated_at ?? null)) {
                lemonToast.warning('The staged changes were edited somewhere else. Review them, then publish again.')
                reloadKeepingEdits(values.hasUnsavedChanges, actions)
                return
            }
            if (values.hasUnsavedChanges) {
                lemonToast.warning('Save your changes first, then publish again.')
                return
            }
            const movesToSandboxSender =
                preview.moves_to_sandbox_sender ??
                (!!values.originalWorkflow && draftUsesSandboxSender(values.originalWorkflow))
            if (movesToSandboxSender) {
                // pinned: analytics event names and property values
                posthog.capture('workflows sandbox sender enable warning shown', {
                    workflow_id: props.id,
                    surface: 'publish',
                })
            }
            let confirmed = false
            openPublishConfirmDialog({
                impact: preview.impact,
                inFlightRuns: preview.in_flight_runs,
                movesToSandboxSender,
                onConfirm: () => {
                    if (confirmed) {
                        return
                    }
                    confirmed = true
                    if (movesToSandboxSender) {
                        posthog.capture('workflows sandbox sender enabled anyway', {
                            workflow_id: props.id,
                            surface: 'publish',
                        })
                    }
                    actions.confirmPublishDraft(preview.confirm_token ?? '', movesToSandboxSender)
                },
            })
        },
        confirmPublishDraft: async ({ confirmToken, sandboxSenderWarned }) => {
            if (!props.id || props.id === 'new' || values.draftActionPending) {
                return
            }
            actions.setDraftActionPending('publish')
            try {
                await hogFlowsPublishCreate(String(ApiConfig.getCurrentTeamId()), props.id, {
                    confirm: true,
                    confirm_token: confirmToken,
                    sandbox_sender_warned: sandboxSenderWarned,
                })
                lemonToast.success('Changes published')
                actions.loadWorkflow()
            } catch (error) {
                const genericMessage = 'Publishing failed. Review the staged changes and try again.'
                const invalid = error instanceof ApiError && error.status === 400
                lemonToast.error((invalid && error.detail) || genericMessage, { capturedMessage: genericMessage })
                if (!invalid || !values.hasUnsavedChanges) {
                    reloadKeepingEdits(values.hasUnsavedChanges, actions)
                }
            } finally {
                actions.setDraftActionPending(null)
                if (!values.hasUnsavedChanges) {
                    actions.replayDeferredResourceEdited()
                }
            }
        },
        resumeEmailSending: () => {
            if (!props.id || props.id === 'new' || values.resumeEmailSendingPending) {
                return
            }
            openResumeEmailSendingDialog('workflow', () => actions.confirmResumeEmailSending())
        },
        confirmResumeEmailSending: async () => {
            if (!props.id || props.id === 'new' || values.resumeEmailSendingPending) {
                return
            }
            actions.setResumeEmailSendingPending(true)
            try {
                await requestResumeEmailSending(String(values.currentProjectId), props.id)
            } finally {
                actions.setResumeEmailSendingPending(false)
                actions.loadWorkflow()
            }
        },
        discardDraft: () => {
            if (!props.id || props.id === 'new' || values.draftActionPending) {
                return
            }
            LemonDialog.open({
                title: 'Discard staged changes?',
                description: 'This throws away the staged changes. The live workflow is unaffected.',
                primaryButton: {
                    children: 'Discard',
                    status: 'danger',
                    onClick: () => actions.confirmDiscardDraft(),
                },
                secondaryButton: {
                    children: 'Cancel',
                },
            })
        },
        confirmDiscardDraft: async () => {
            if (!props.id || props.id === 'new' || values.draftActionPending) {
                return
            }
            actions.setDraftActionPending('discard')
            try {
                await api.hogFlows.discardHogFlowDraft(props.id)
                lemonToast.success('Staged changes discarded')
                actions.loadWorkflow()
            } catch {
                lemonToast.error('Could not discard the staged changes. Please try again.')
            } finally {
                actions.setDraftActionPending(null)
            }
        },
        keepMyWorkflowVersion: async () => {
            if (props.id && props.id !== 'new') {
                try {
                    const latest = await api.hogFlows.getHogFlow(props.id)
                    cache.lastSavedWorkflow = latest
                    actions.setSaveBaseUpdatedAt(latest.draft_updated_at ?? latest.updated_at)
                } catch {}
            }
            actions.setExternallyEdited(false)
        },
        submitWorkflow: () => {
            actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
        },
        saveWorkflowPartial: async ({ workflow, sandboxSenderConfirmed, sandboxSenderWarned }) => {
            actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
            const stored = (cache.lastSavedWorkflow as HogFlow | undefined) ?? values.originalWorkflow
            const keepsFormEdits = 'status' in workflow && values.hasUnsavedChanges && !!stored
            const merged = { ...(keepsFormEdits && stored ? withStagedDraft(stored) : values.workflow), ...workflow }
            if (merged.status === 'active' && values.workflowHasActionErrors) {
                const names = values.actionsWithErrors.map((action) => action.name).join(', ')
                lemonToast.error(`Fix these steps before enabling: ${names}`, {
                    capturedMessage: 'Fix these steps before enabling',
                })
                actions.enableBlocked()
                return
            }
            const enabling = workflow.status === 'active' && values.originalWorkflow?.status !== 'active'
            if (enabling && !sandboxSenderConfirmed) {
                if (values.checkingSandboxSender || cache.enablingWorkflow) {
                    return
                }
                actions.setCheckingSandboxSender(true)
                const statusAtClick = values.originalWorkflow?.status
                const statusMoved = (): boolean => {
                    if (values.originalWorkflow?.status === statusAtClick) {
                        return false
                    }
                    lemonToast.warning('This workflow was edited somewhere else. Review it, then enable it again.')
                    return true
                }
                let live
                try {
                    live = await fetchStoredWorkflow(merged.id)
                } finally {
                    actions.setCheckingSandboxSender(false)
                }
                if (cache.disposables.isDisposed) {
                    return
                }
                if (!live) {
                    lemonToast.error("Couldn't check this workflow's email steps. Refresh the page and try again.")
                    return
                }
                if (statusMoved()) {
                    return
                }
                if (live.status !== statusAtClick) {
                    lemonToast.warning('This workflow was edited somewhere else. Review it, then enable it again.')
                    reloadKeepingEdits(values.hasUnsavedChanges, actions)
                    return
                }
                if (isLiveOnSandboxSender({ ...live, status: 'active' })) {
                    confirmEnableOnSandboxSender(merged.id, 'editor', () => {
                        if (!statusMoved()) {
                            actions.saveWorkflowPartial(workflow, true, true)
                        }
                    })
                } else {
                    actions.saveWorkflowPartial(workflow, true, false)
                }
                return
            }
            cache.nextSaveChangesStatus = 'status' in workflow
            cache.enablingWorkflow = enabling
            cache.nextSaveSandboxSenderWarned = enabling ? sandboxSenderWarned : undefined
            cache.nextSaveKeepsFormEdits = keepsFormEdits
            actions.saveWorkflow(merged)
        },
        loadHogFunctionTemplatesByIdSuccess: () => {
            const missing = missingStepTemplateIds(values.originalWorkflow, values.hogFunctionTemplatesById)
            if (missing.length) {
                actions.loadMissingHogFunctionTemplates(missing)
            }
        },
        loadWorkflowSuccess: async ({ originalWorkflow }, _, __, previousState) => {
            reportWorkflowName(props, originalWorkflow)
            const missingTemplates = missingStepTemplateIds(originalWorkflow, values.hogFunctionTemplatesById)
            if (missingTemplates.length) {
                actions.loadMissingHogFunctionTemplates(missingTemplates)
            }
            const previousSaveBaseline =
                (cache.lastSavedWorkflow as HogFlow | undefined) ?? selectors.originalWorkflow(previousState)
            cache.lastSavedWorkflow = undefined
            const draftSource = aiEmailDraftToRequest(props, !!cache.aiEmailDraftRequested, originalWorkflow)
            if (draftSource) {
                cache.aiEmailDraftRequested = true
                actions.loadAiEmailDraft(draftSource)
            }
            const loaded = withStagedDraft(originalWorkflow)
            const baseBeforeExternalEdit =
                values.keepsLocalEditsOnExternalEdit && selectors.isSyncingExternalEdit(previousState)
                    ? selectors.originalWorkflow(previousState)
                    : null
            const unsavedEdits = editsKeptOverReload(baseBeforeExternalEdit, values.workflow, loaded)
            const editedDuringSilentReload =
                !values.keepsLocalEditsOnExternalEdit &&
                selectors.isSyncingExternalEdit(previousState) &&
                selectors.workflowChanged(previousState)
            if (editedDuringSilentReload) {
                actions.setExternallyEdited(true)
                cache.lastSavedWorkflow = previousSaveBaseline
            } else {
                actions.resetWorkflow(loaded)
            }
            if (Object.keys(unsavedEdits).length > 0) {
                actions.setWorkflowValues(unsavedEdits)
                actions.autoSaveWorkflow()
            }
            actions.replayDeferredResourceEdited()
            if (props.id && props.id !== 'new') {
                try {
                    const schedules = await api.hogFlows.getHogFlowSchedules(originalWorkflow.id)
                    actions.setSchedules(schedules)
                } catch {}
            }
        },
        loadWorkflowFailure: (_, __, ___, previousState) => {
            if (selectors.isSyncingExternalEdit(previousState) && values.workflowChanged) {
                actions.setExternallyEdited(true)
            }
            actions.replayDeferredResourceEdited()
        },
        saveWorkflowFailure: () => {
            ;(cache.saveContexts as SaveContext[] | undefined)?.shift()
            cache.enablingWorkflow = false
            actions.replayDeferredResourceEdited()
        },
        replayDeferredResourceEdited: () => {
            const deferred = getSaveQueue(cache, values, props).takeDeferred()
            if (deferred) {
                actions.resourceEdited(deferred)
            }
        },
        saveWorkflowSuccess: async ({ originalWorkflow }) => {
            reportWorkflowName(props, originalWorkflow)
            const saveContext = (cache.saveContexts as SaveContext[] | undefined)?.shift()
            const isAutoSave = saveContext?.initiatedByAutoSave ?? values.isAutoSave
            let wroteSchedule = false

            if (cache.enablingWorkflow && originalWorkflow.status === 'active') {
                cache.enablingWorkflow = false
                // pinned: analytics event name
                posthog.capture('workflow enabled', {
                    workflow_id: originalWorkflow.id,
                    entry_source: loadEntrySource(originalWorkflow.id),
                })
            }

            if (!isAutoSave) {
                const workflowId = originalWorkflow.id
                const pendingSchedule = saveContext ? saveContext.pendingSchedule : values.pendingSchedule
                const existingScheduleId = saveContext ? saveContext.scheduleId : values.currentSchedule?.id
                const hasScheduleChanges = pendingSchedule !== false && !!workflowId

                if (hasScheduleChanges) {
                    try {
                        if (pendingSchedule === null && existingScheduleId) {
                            await api.hogFlows.deleteHogFlowSchedule(workflowId, existingScheduleId)
                            actions.setSchedules(values.schedules.filter((s) => s.id !== existingScheduleId))
                        } else if (pendingSchedule !== null && existingScheduleId) {
                            // nosemgrep: prefer-codegen-api-namespaced-workflows
                            const updated = await api.hogFlows.updateHogFlowSchedule(
                                workflowId,
                                existingScheduleId,
                                pendingSchedule
                            )
                            actions.setSchedules(values.schedules.map((s) => (s.id === updated.id ? updated : s)))
                        } else if (pendingSchedule !== null) {
                            actions.setSchedules([
                                // nosemgrep: prefer-codegen-api-namespaced-workflows
                                await api.hogFlows.createHogFlowSchedule(workflowId, pendingSchedule),
                            ])
                        }
                        wroteSchedule = true

                        if (pendingSchedule !== null) {
                            posthog.capture('workflows schedule saved', {
                                workflow_id: workflowId,
                                configured_via_picker: values.scheduleConfigSources.picker,
                                configured_via_natural_language: values.scheduleConfigSources.natural_language,
                            })
                        }
                    } catch (e) {
                        console.error('Failed to save schedule', e)
                        lemonToast.error('Workflow saved, but schedule could not be updated')
                    }
                }

                const stepsNeedingWork = (saveContext?.stepsNeedingWork ?? []).join(', ')

                if (originalWorkflow.draft) {
                    lemonToast.success('Draft saved. The live version keeps running until you publish.', {
                        button: {
                            label: 'Publish',
                            action: () => actions.publishDraft(),
                        },
                    })
                } else if (originalWorkflow.origin_product === 'broadcasts') {
                    const moveIds = saveContext?.moveToBroadcastIds ?? []
                    if (moveIds.length > 0) {
                        const moved = saveContext?.movedToBroadcasts ?? 0
                        const message = movedToBroadcastsMessage(moveIds.length, moved)
                        if (moved === moveIds.length) {
                            lemonToast.success(message)
                        } else {
                            lemonToast.warning(message)
                        }
                    } else {
                        lemonToast.success('Broadcast saved')
                    }
                } else if (stepsNeedingWork) {
                    lemonToast.warning(`Workflow saved. These steps still need work: ${stepsNeedingWork}`)
                } else {
                    lemonToast.success('Workflow saved')
                }

                if (props.id === 'new') {
                    tryShowMCPHint('workflows.create')
                }

                if (props.id === 'new' && originalWorkflow.id) {
                    router.actions.replace(
                        originalWorkflow.origin_product === 'broadcasts'
                            ? urls.broadcast(originalWorkflow.id)
                            : urls.workflow(
                                  originalWorkflow.id,
                                  workflowSceneLogic.findMounted()?.values.currentTab || 'workflow'
                              )
                    )
                }
            }

            const tasksToMarkAsCompleted: SetupTaskId[] = []

            tasksToMarkAsCompleted.push(SetupTaskId.CreateFirstWorkflow)

            const trigger = originalWorkflow.actions.find((a) => a.type === 'trigger')
            if (trigger) {
                const config = trigger.config as any
                const hasValidTrigger =
                    (config.type === 'event' &&
                        (config.filters?.events?.length > 0 || config.filters?.actions?.length > 0)) ||
                    config.type === 'schedule' ||
                    (config.type === 'batch' && config.filters?.properties?.length > 0)
                if (hasValidTrigger) {
                    globalSetupLogic.findMounted()?.actions.markTaskAsCompleted(SetupTaskId.ConfigureWorkflowTrigger)
                }
            }

            const actionNodes = originalWorkflow.actions.filter((a) => a.type !== 'trigger' && a.type !== 'exit')
            if (actionNodes.length > 0) {
                tasksToMarkAsCompleted.push(SetupTaskId.AddWorkflowAction)
            }

            if (originalWorkflow.status === 'active') {
                tasksToMarkAsCompleted.push(SetupTaskId.LaunchWorkflow)
            }

            if (tasksToMarkAsCompleted.length > 0) {
                globalSetupLogic.findMounted()?.actions.markTaskAsCompleted(tasksToMarkAsCompleted)
            }

            const editedDuringSave =
                !!saveContext?.keepsFormEdits ||
                (saveContext !== undefined && values.workflowEditVersion !== saveContext.editVersion)
            const editsDuringSave = editedDuringSave ? pickWorkflowEdits(values.workflow) : null
            const scheduleEdits: ScheduleEdits | null = !wroteSchedule
                ? {
                      scheduleState: values.scheduleState,
                      scheduleStartsAt: values.scheduleStartsAt,
                      scheduleTimezone: values.scheduleTimezone,
                      isScheduleRepeating: values.isScheduleRepeating,
                      scheduleConfigSources: values.scheduleConfigSources,
                  }
                : null
            actions.resetWorkflow(withStagedDraft(originalWorkflow))
            if (scheduleEdits) {
                actions.restoreScheduleEdits(scheduleEdits)
            }
            actions.markAutoSave(false)
            if (editsDuringSave) {
                const versionBeforeReapply = values.workflowEditVersion
                actions.setWorkflowValues(editsDuringSave)
                const queuedSaves = (cache.saveContexts as SaveContext[] | undefined) ?? []
                keepQueuedSavesCurrent(queuedSaves, versionBeforeReapply, values.workflowEditVersion)
                if (queuedSaves.length === 0) {
                    actions.autoSaveWorkflow()
                }
            }
            actions.replayDeferredResourceEdited()
        },
        addSchedule: async () => {
            const workflowId = props.id
            if (!workflowId || workflowId === 'new' || values.addingSchedule) {
                return
            }
            actions.setAddingSchedule(true)
            const startsAt = values.currentSchedule?.starts_at ?? dayjs().add(1, 'hour').startOf('hour').toISOString()
            try {
                const created = await hogFlowsSchedulesCreate(String(ApiConfig.getCurrentTeamId()), workflowId, {
                    rrule: values.currentSchedule?.rrule ?? stateToRRule(DEFAULT_STATE, startsAt),
                    starts_at: startsAt,
                    timezone: values.currentSchedule?.timezone ?? dayjs.tz.guess(),
                } as never)
                const schedule = created as unknown as HogFlowSchedule
                actions.setSchedules([...values.schedules, schedule])
                actions.selectSchedule(schedule)
            } catch (e) {
                console.error('Failed to add schedule', e)
                lemonToast.error('Could not add a schedule')
            } finally {
                actions.setAddingSchedule(false)
            }
        },
        setSchedules: ({ schedules }) => {
            const selected = schedules.find((schedule) => schedule.id === values.selectedScheduleId)
            if (selected && selected.id !== schedules[0]?.id) {
                actions.selectSchedule(selected)
            }
        },
        deleteSchedule: async ({ scheduleId }) => {
            const workflowId = props.id
            if (!workflowId || workflowId === 'new') {
                return
            }
            const editedScheduleId = values.currentSchedule?.id
            const stagedEdits: ScheduleEdits | null =
                values.pendingSchedule !== false && editedScheduleId !== scheduleId
                    ? {
                          scheduleState: values.scheduleState,
                          scheduleStartsAt: values.scheduleStartsAt,
                          scheduleTimezone: values.scheduleTimezone,
                          isScheduleRepeating: values.isScheduleRepeating,
                          scheduleConfigSources: values.scheduleConfigSources,
                      }
                    : null
            try {
                await hogFlowsSchedulesDestroy(String(ApiConfig.getCurrentTeamId()), workflowId, scheduleId)
                actions.setSchedules(values.schedules.filter((schedule) => schedule.id !== scheduleId))
                if (stagedEdits && values.currentSchedule?.id === editedScheduleId) {
                    actions.restoreScheduleEdits(stagedEdits)
                }
                lemonToast.success('Schedule removed')
            } catch (e) {
                console.error('Failed to remove schedule', e)
                actions.deleteScheduleFailure(scheduleId)
                lemonToast.error('Could not remove the schedule')
            }
        },
        discardChanges: () => {
            if (!values.originalWorkflow) {
                return
            }

            LemonDialog.open({
                title: 'Discard changes',
                description: 'Are you sure?',
                primaryButton: {
                    children: 'Discard',
                    onClick: () => {
                        actions.resetWorkflow(
                            values.originalWorkflow ? withStagedDraft(values.originalWorkflow) : NEW_WORKFLOW
                        )
                        actions.replayDeferredResourceEdited()
                    },
                },
                secondaryButton: {
                    children: 'Cancel',
                },
            })
        },
        setWorkflowInfo: async ({ workflow }) => {
            if (values.isViewOnly) {
                return
            }
            actions.setWorkflowValues(workflow)
            actions.autoSaveWorkflow()
        },
        setWorkflowActionConfig: async ({ actionId, config }) => {
            const action = values.workflow.actions.find((action) => action.id === actionId)
            if (!action || values.isViewOnly) {
                return
            }

            const updatedAction = { ...action, config: { ...config } as HogFlowAction['config'] }

            const changes = {
                actions: values.workflow.actions.map((a) => (a.id === actionId ? updatedAction : a)),
            } as Partial<HogFlow>
            if (updatedAction.type === 'trigger') {
                changes.trigger = updatedAction.config as TriggerAction['config']
            }

            actions.setWorkflowValues(changes)
            actions.autoSaveWorkflow()
        },
        partialSetWorkflowActionConfig: async ({ actionId, config }) => {
            const action = values.workflow.actions.find((action) => action.id === actionId)
            if (!action) {
                return
            }

            actions.setWorkflowActionConfig(actionId, { ...action.config, ...config } as HogFlowAction['config'])
        },
        loadAiEmailDraftSuccess: ({ aiEmailDraft, payload: request }) => {
            if (!aiEmailDraft || !request) {
                return
            }
            let skipped: 'edited' | 'saved' | null = null
            if (aiEmailDraft.draft) {
                const loaded = values.originalWorkflow
                if (!loaded || (loaded.id && loaded.id !== NEW_WORKFLOW.id)) {
                    skipped = 'saved'
                } else if (!objectsEqual(prefilledEmailContent(values.workflow), prefilledEmailContent(loaded))) {
                    skipped = 'edited'
                } else if (values.workflowChanged) {
                    actions.setWorkflowValues({
                        actions: withEmailBrand(
                            withPrefilledEmail(values.workflow, aiEmailDraft.draft),
                            cache.emailBrand
                        ).actions,
                    })
                    actions.markAiEmailDraftApplied()
                } else {
                    actions.loadWorkflowSuccess(
                        withEmailBrand(withPrefilledEmail(loaded, aiEmailDraft.draft), cache.emailBrand)
                    )
                    actions.markAiEmailDraftApplied()
                }
            }
            captureAiEmailDraft('workflow', request, aiEmailDraft, skipped)
        },
        setWorkflowAction: async ({ actionId, action }) => {
            if (values.isViewOnly) {
                return
            }
            const newActions = values.workflow.actions.map((a) => (a.id === actionId ? action : a))
            actions.setWorkflowValues({ actions: newActions })
            actions.autoSaveWorkflow()
        },
        setWorkflowActionEdges: async ({ actionId, edges }) => {
            if (values.isViewOnly) {
                return
            }
            const actionEdges = values.edgesByActionId[actionId] ?? []
            const newEdges = values.workflow.edges.filter((e) => !actionEdges.includes(e))

            actions.setWorkflowValues({ edges: [...newEdges, ...edges] })
            actions.autoSaveWorkflow()
        },
        setWorkflowValue: () => {
            actions.autoSaveWorkflow()
        },
        setAutoSaveEnabled: ({ enabled }) => {
            if (enabled && values.workflowChanged) {
                actions.autoSaveWorkflow()
            }
        },
        autoSaveWorkflow: async (_, breakpoint) => {
            await breakpoint(3000)

            const shouldSkip =
                !values.autoSaveEnabled ||
                values.isViewOnly ||
                !props.id ||
                props.id === 'new' ||
                !!props.editTemplateId ||
                !values.workflowChanged ||
                values.autoSaveBlockedByValidation ||
                values.isSyncingExternalEdit ||
                (!values.keepsLocalEditsOnExternalEdit && values.externallyEdited)

            if (shouldSkip) {
                actions.clearAutoSavePending()
                return
            }

            actions.markAutoSave(true)
            actions.saveWorkflow(values.workflow)
        },
        duplicate: async () => {
            const workflow = values.originalWorkflow
            if (!workflow) {
                return
            }
            let createdWorkflow: HogFlow
            try {
                createdWorkflow = (await hogFlowsCreate(
                    String(ApiConfig.getCurrentTeamId()),
                    prepareWorkflowDuplicate(workflow) as unknown as Parameters<typeof hogFlowsCreate>[1]
                )) as unknown as HogFlow
            } catch {
                lemonToast.error('Could not duplicate the workflow. Please try again.')
                return
            }
            lemonToast.success('Workflow duplicated')
            router.actions.push(urls.workflow(createdWorkflow.id, 'workflow'))
        },
        triggerManualWorkflow: async ({ variables }) => {
            if (!values.workflow.id || values.workflow.id === 'new') {
                lemonToast.error('You need to save the workflow before triggering it manually.')
                return
            }

            lemonToast.info('Triggering workflow...')

            try {
                await hogFlowsRunCreate(String(ApiConfig.getCurrentTeamId()), values.workflow.id, { variables })

                lemonToast.success('Workflow triggered', {
                    button: {
                        label: 'View logs',
                        action: () => router.actions.push(urls.workflow(values.workflow.id!, 'logs')),
                    },
                })
            } catch (e) {
                lemonToast.error('Error triggering workflow: ' + (e as Error).message, {
                    button: {
                        label: 'View logs',
                        action: () => router.actions.push(urls.workflow(values.workflow.id!, 'logs')),
                    },
                })
                return
            }
        },
        triggerBatchWorkflow: async ({ variables, filters }) => {
            if (!values.workflow.id || values.workflow.id === 'new') {
                lemonToast.error('You need to save the workflow before triggering it manually.')
                return
            }

            lemonToast.info('Triggering batch workflow...')

            try {
                await api.hogFlows.createHogFlowBatchJob(values.workflow.id, {
                    variables,
                    filters,
                })
                lemonToast.success('Batch workflow triggered', {
                    button: {
                        label: 'View logs',
                        action: () => router.actions.push(urls.workflow(values.workflow.id!, 'logs')),
                    },
                })
            } catch (e) {
                lemonToast.error('Error creating batch workflow job: ' + (e as Error).message)
                return
            }
        },
    })),
    subscriptions(() => ({
        awaitsSenderFix: (awaits: boolean, previous: boolean | undefined) => {
            if (awaits && !previous) {
                integrationsLogic.actions.startPolling()
            } else if (!awaits && previous) {
                integrationsLogic.actions.stopPolling()
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.loadWorkflow()
        actions.loadHogFunctionTemplatesById()
    }),
    beforeUnmount(({ values }) => {
        if (values.awaitsSenderFix) {
            integrationsLogic.actions.stopPolling()
        }
    }),
    beforeUnload((logic) => ({
        enabled: (newLocation) => {
            if (!logic.props.id || logic.props.id === 'new') {
                return false
            }
            if (logic.props.editTemplateId) {
                return false
            }
            if (!logic.values.hasUnsavedChanges) {
                return false
            }
            if (newLocation && newLocation.pathname === router.values.location.pathname) {
                return false
            }
            return true
        },
        message: 'Leave workflow?\nChanges you made will be discarded.',
        onConfirm: () => {
            logic.actions.leaveConfirmed()
            if (logic.values.originalWorkflow) {
                logic.actions.resetWorkflow(logic.values.originalWorkflow)
            }
        },
    })),
])
