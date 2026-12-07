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
import {
    SlackRecipientMode,
    TEMPLATE_ID_BY_MODE,
    droppedSlackSettings,
    savesOutput,
    slackRecipientMode,
    switchSlackStep,
} from './hogflows/steps/slackRecipientMode'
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

/** Gives the workflow's name to the scene logic, which reports it as a recent and cannot import this logic back. */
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

// A tile matches on the first event only, so each event of a linked trigger gets its own tile.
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
        // A frequency hash such as {person.id} fits only some trigger types. After a type change it can resolve
        // empty, and an empty hash skips masking, so the workflow would run without its entry limit. Compare the
        // trigger tiles, as the editor does, because tiles such as "Account property changed" store an `event` config.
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

// Step types that depend on person data and so cannot run for person-less (row-scoped)
// data-warehouse-table triggers. Module-scoped to avoid reallocating on every selector recompute.
export const PERSON_DEPENDENT_ACTION_TYPES = new Set(['wait_until_condition', 'random_cohort_branch', 'ab_test'])

// Trigger types whose runs have no person attached: a synced warehouse row, a materialized view
// row, and an internal event are all things no PostHog person is attached to. Keep in sync with
// the backend's ROW_SCOPED_TRIGGER_TYPES, which is the authoritative check.
export const ROW_SCOPED_TRIGGER_TYPES = new Set(['data-warehouse-table', 'data-warehouse-view', 'internal-event'])

// An A/B test keys each arm on the person, so every run needs one. Saving doesn't check this on the
// backend; publishing does.
export function triggerAlwaysHasPerson(config: TriggerAction['config'] | undefined): boolean {
    if (config?.type === 'batch') {
        return [undefined, null, 'persons'].includes(config.filters?.audience_type)
    }
    return config?.type === 'event' || config?.type === 'cohort'
}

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
        // Only a transactional template may become a step that sends past marketing opt-outs. A template moved to a
        // marketing category keeps its workflow, so its category is checked too, as the send API does.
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
        // The sender is a convenience. The person can still pick one, so a failed lookup doesn't block the editor.
        return workflow
    }
}

export function sanitizeWorkflow(
    workflow: HogFlow,
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
): HogFlow {
    // Sanitize all function-like actions the same as we would a hog function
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

/**
 * The content the editor should show: the staged draft overlaid on the live row. The draft blob is
 * a full snapshot of the content fields, so the merge is a plain spread. The draft bookkeeping
 * fields stay off the form value: they are read-only server state, and a form that carried them
 * would leak them back into save payloads.
 */
export function withStagedDraft(workflow: HogFlow): HogFlow {
    if (!workflow.draft) {
        return workflow
    }
    const { draft, draft_updated_at, ...rest } = workflow
    return { ...rest, ...draft } as HogFlow
}

// Mirrors DRAFT_CONTENT_FIELDS in products/workflows/backend/presentation/views/hog_flow.py: the fields the draft
// cycle stages and publish promotes. Keep the two lists in sync.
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

// The fields the editor writes through the form. Edits that land while a save is in flight are
// re-applied from these after the response rebaselines the form, so the round-trip can't drop them.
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

/** What a save was dispatched with, kept per save because a later save moves the shared state. */
interface SaveContext {
    initiatedByAutoSave: boolean
    pendingSchedule: { rrule: string; starts_at: string; timezone?: string } | null | false
    // The schedule the pending change belongs to. The author can pick another row while the save
    // is in flight, and the write must still land on the schedule they edited.
    scheduleId: string | undefined
    // Existing workflows to move to broadcasts once this save creates a broadcast.
    moveToBroadcastIds: string[]
    // How many of them moved. The save sets it before it finishes.
    movedToBroadcasts?: number
    // A status change made while the form had unsaved edits. The edits stay in the form, unsaved.
    keepsFormEdits: boolean
    // The form's edit version when this save was dispatched. Its response compares against it to
    // tell whether the user kept editing, including while an earlier save was still in flight.
    editVersion: number
    // Names of the steps this save sent with errors. The form can change before the response lands.
    stepsNeedingWork: string[]
}

// Putting the edits back adds no new content, so a queued save that already sent them stays current.
// Without this, every save in the queue would look edited when it lands.
function keepQueuedSavesCurrent(queuedSaves: SaveContext[], fromVersion: number, toVersion: number): void {
    for (const queued of queuedSaves) {
        if (queued.editVersion === fromVersion) {
            queued.editVersion = toVersion
        }
    }
}

/** The schedule editor state, kept across a status change so unsaved schedule edits survive it. */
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
    hogFunctionTemplateIdsLoading: string[]
    hogFunctionTemplateListLoading: boolean
    hogFunctionTemplateLoading: (templateId: string) => boolean
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
    hogFunctionTemplatesByIdLoading: boolean
    hogFunctionTemplatesByIdSource: Record<string, HogFunctionTemplateType>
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
    hogFunctionTemplateLookupFailed: (templateIds: string[]) => {
        templateIds: string[]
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
    loadHogFunctionTemplateOnce: (templateId: string) => {
        templateId: string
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
        hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
        payload?: string[]
    ) => {
        hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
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
                            config:
                                | {
                                      arms: [
                                          {
                                              key: 'control'
                                              weight: number
                                          },
                                          {
                                              holdout?: boolean | undefined
                                              key: string
                                              weight: number
                                          },
                                      ]
                                      goal?: any
                                      metric: 'clicks' | 'conversion'
                                  }
                                | {
                                      arms?:
                                          | {
                                                holdout?: boolean | undefined
                                                weight: number
                                            }[]
                                          | undefined
                                      experiment_id: number
                                      holdout?: boolean | undefined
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
                            type: 'ab_test'
                            updated_at?: number | undefined
                        }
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
                                                        | 'task_sandbox_environment'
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
                                | 'task_sandbox_environment'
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
                            config:
                                | {
                                      arms: [
                                          {
                                              key: 'control'
                                              weight: number
                                          },
                                          {
                                              holdout?: boolean | undefined
                                              key: string
                                              weight: number
                                          },
                                      ]
                                      goal?: any
                                      metric: 'clicks' | 'conversion'
                                  }
                                | {
                                      arms?:
                                          | {
                                                holdout?: boolean | undefined
                                                weight: number
                                            }[]
                                          | undefined
                                      experiment_id: number
                                      holdout?: boolean | undefined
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
                            type: 'ab_test'
                            updated_at?: number | undefined
                        }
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
                                                        | 'task_sandbox_environment'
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
                                | 'task_sandbox_environment'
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
                  arms: [
                      {
                          key: 'control'
                          weight: number
                      },
                      {
                          holdout?: boolean | undefined
                          key: string
                          weight: number
                      },
                  ]
                  goal?: any
                  metric: 'clicks' | 'conversion'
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
                  arms?:
                      | {
                            holdout?: boolean | undefined
                            weight: number
                        }[]
                      | undefined
                  experiment_id: number
                  holdout?: boolean | undefined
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
                                          | 'task_sandbox_environment'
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
                  arms: [
                      {
                          key: 'control'
                          weight: number
                      },
                      {
                          holdout?: boolean | undefined
                          key: string
                          weight: number
                      },
                  ]
                  goal?: any
                  metric: 'clicks' | 'conversion'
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
                  arms?:
                      | {
                            holdout?: boolean | undefined
                            weight: number
                        }[]
                      | undefined
                  experiment_id: number
                  holdout?: boolean | undefined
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
                                          | 'task_sandbox_environment'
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
    switchSlackRecipientMode: (
        actionId: string,
        mode: SlackRecipientMode
    ) => {
        actionId: string
        mode: SlackRecipientMode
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
        hogFunctionTemplateLoading: (
            hogFunctionTemplateListLoading: boolean,
            hogFunctionTemplateIdsLoading: string[]
        ) => (templateId: string) => boolean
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
            hogFunctionTemplateLoading: (templateId: string) => boolean,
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
        // Draft writes don't bump the live updated_at, and the event carries the newer of the two
        // stamps, so compare against the newer one we loaded.
        getLoadedStamp: () => {
            const { updated_at, draft_updated_at } = values.originalWorkflow ?? {}
            return draft_updated_at && updated_at && dayjs(draft_updated_at).isAfter(dayjs(updated_at))
                ? draft_updated_at
                : updated_at
        },
        // The loader flag clears when the first of a queued pair lands, so count unfinished saves too.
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
        // The list leaves out senders this user can't view, so a missing one may still send. The backend
        // refuses a deleted sender by name when the workflow goes live.
        if (sender && !isVerifiedEmailSender(sender)) {
            return "This sender's domain isn't verified yet, so its emails would fail. Verify the domain, or choose a verified sender."
        }
    }
    return undefined
}

/** Templates the workflow's steps use that the loaded list lacks. Empty until the list has loaded. */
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

// Edits typed while a publish request runs must survive the reload, so they get the conflict banner instead.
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
        loadHogFunctionTemplateOnce: (templateId: string) => ({ templateId }),
        switchSlackRecipientMode: (actionId: string, mode: SlackRecipientMode) => ({ actionId, mode }),
        hogFunctionTemplateLookupFailed: (templateIds: string[]) => ({ templateIds }),
        partialSetWorkflowActionConfig: (actionId: string, config: Partial<HogFlowAction['config']>) => ({
            actionId,
            config,
        }),
        setWorkflowActionConfig: (actionId: string, config: HogFlowAction['config']) => ({ actionId, config }),
        setWorkflowAction: (actionId: string, action: HogFlowAction) => ({ actionId, action }),
        setWorkflowActionEdges: (actionId: string, edges: HogFlow['edges']) => ({ actionId, edges }),
        // NOTE: This is a wrapper for setWorkflowValues, to get around some weird typegen issues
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
                            // Editing a template - load it and add a temporary status field for the editor
                            const templateWorkflow = await api.hogFlowTemplates.getHogFlowTemplate(props.editTemplateId)
                            return {
                                ...templateWorkflow,
                                status: 'draft' as const, // Temporary status for editor compatibility, won't be saved
                            } as HogFlow
                        }
                        if (props.templateId) {
                            const templateWorkflow = await api.hogFlowTemplates.getHogFlowTemplate(props.templateId)

                            const newWorkflow = {
                                ...templateWorkflow,
                                id: 'new',
                                name: templateWorkflow.name,
                                status: 'draft' as const,
                                version: 1,
                            }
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
                        // The card links an event trigger only. The copied email reads the event's properties and sends to its person.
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
                    // `isAutoSave` is one shared reducer, not a per-request value. A manual save
                    // dispatched while an auto-save is still in flight sets it to false, so the
                    // auto-save's own 409 would then take the manual path and raise the banner.
                    // Read the origin at dispatch time, while it still describes this save.
                    const initiatedByAutoSave = values.isAutoSave
                    // Saves run one at a time, so their success and failure actions arrive in
                    // dispatch order. Queue what each save needs alongside them, so the success
                    // listener reads its own values rather than shared state a later save moved.
                    // The pending schedule rides along because an earlier save's reset clears it,
                    // which would drop a schedule change the user asked a manual save to persist.
                    const saveContexts = (cache.saveContexts ??= []) as SaveContext[]
                    const keepsFormEdits = cache.nextSaveKeepsFormEdits === true
                    const saveContext: SaveContext = {
                        initiatedByAutoSave,
                        // A status change keeps schedule edits unsaved, like the other edits in the form.
                        pendingSchedule: keepsFormEdits ? false : values.pendingSchedule,
                        scheduleId: values.currentSchedule?.id,
                        moveToBroadcastIds: (cache.nextSaveMovesWorkflowIds ?? []) as string[],
                        keepsFormEdits,
                        editVersion: values.workflowEditVersion,
                        // The validation results describe the form, which this save does not send.
                        stepsNeedingWork: keepsFormEdits ? [] : values.actionsWithErrors.map((action) => action.name),
                    }
                    saveContexts.push(saveContext)
                    cache.nextSaveMovesWorkflowIds = []
                    cache.nextSaveKeepsFormEdits = false
                    // Whether this save means to change the lifecycle. Only the enable and disable
                    // control does, and it says so when it dispatches. Comparing the payload's
                    // status against the stored one cannot tell the difference: that control does
                    // not write its new status back to the form, so a form save queued behind it
                    // carries the old value and reads as a transition back to it.
                    const isStatusSave = cache.nextSaveChangesStatus === true
                    cache.nextSaveChangesStatus = false
                    const sandboxSenderWarned: boolean | undefined = cache.nextSaveSandboxSenderWarned
                    cache.nextSaveSandboxSenderWarned = undefined
                    const createsBroadcast = cache.nextSaveCreatesBroadcast === true
                    cache.nextSaveCreatesBroadcast = false

                    const runSave = async (): Promise<HogFlow> => {
                        updates = sanitizeWorkflow(updates, values.hogFunctionTemplatesById)

                        if (!props.id || props.id === 'new') {
                            // The editor's HogFlow schema and the generated HogFlowApi describe the same payload.
                            // The selected environment, as the legacy client used, not its parent project.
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
                                // Moved inside the save so the form stays submitting, and Save stays
                                // disabled, until the moves finish and the editor leaves the new page.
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

                        // The newest server copy this editor has produced. A queued save must compare
                        // and fence against the copy the save before it wrote, and that copy reaches
                        // this cache when its response lands, which is before kea applies the result
                        // to `originalWorkflow`. Reading the kea value instead would compare an edit
                        // against the state from two saves ago: an edit that returns the content to
                        // that older state looks unchanged, so its payload carries no content and
                        // the draft keeps what the user just removed. Cleared on load, because a
                        // reload, publish, or discard establishes a new baseline.
                        const latest = (cache.lastSavedWorkflow as HogFlow | undefined) ?? values.originalWorkflow
                        // The form's clean baseline: the staged draft merged over the live row. Sanitized
                        // like `updates` so untouched steps compare equal. Cloned via JSON round-trip,
                        // not structuredClone: the clone only feeds the comparison, and structuredClone
                        // can yield objects whose constructors fail fast-equals' check, making every
                        // save look like a content change.
                        const baseline = latest
                            ? sanitizeWorkflow(
                                  // oxlint-disable-next-line react-doctor/no-json-parse-stringify-clone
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
                        // Content edits on an active workflow stage into its draft (publish promotes them).
                        // Metadata-only saves (rename, description) must not: staging the unchanged content
                        // would create a phantom draft identical to live.
                        const stagingDraft =
                            latest?.status === 'active' && updates.status === 'active' && contentChanged
                        // A status transition (enable/disable) toggles the lifecycle only. The button is
                        // disabled while the form is dirty, so content in the payload is at best a no-op
                        // re-send of the live row and at worst (with a staged draft merged into the form)
                        // a silent deploy of unpublished content. Metadata-only saves on active workflows
                        // strip content the same way, so unchanged content never routes to a draft.
                        const payload: Partial<HogFlow> & { sandbox_sender_warned?: boolean } =
                            isStatusTransition || (latest?.status === 'active' && !contentChanged)
                                ? omitWorkflowContent(updates)
                                : { ...updates }
                        if (!isStatusSave) {
                            // A form save must not speak about the lifecycle. Otherwise one queued
                            // behind a disable carries the pre-change status and puts the workflow
                            // back, so a stopped workflow resumes running and sending.
                            delete payload.status
                        }
                        if (sandboxSenderWarned !== undefined) {
                            // The server refuses an enable onto the test sender that showed no warning.
                            payload.sandbox_sender_warned = sandboxSenderWarned
                        }
                        const liveBase = latest?.updated_at
                        // Draft writes race against other draft writes, not the live row, so the staleness
                        // baseline follows the routing: the draft's own stamp once one is staged.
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
                            const result = await api.hogFlows.updateHogFlow(props.id, {
                                ...payload,
                                ...(stagingDraft ? { stage_draft: true } : {}),
                                ...(includesStagedDraft ? { includes_staged_draft: true } : {}),
                                // A staged save's metadata still writes live; fence that write with the
                                // live stamp so it can't overwrite a concurrent metadata edit the
                                // draft-stamp baseline wouldn't catch.
                                ...(stagingDraft && liveBase ? { base_live_updated_at: liveBase } : {}),
                                // Let the server reject the save if a newer copy exists (optimistic concurrency).
                                // saveBaseUpdatedAt overrides the loaded timestamp after the user picks "Keep mine".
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
                                    // An auto-save losing the race is not a decision point: the user never
                                    // asked to overwrite anything, so reconcile to the newer copy silently,
                                    // keeping the edits. A pending schedule change is the exception: only a
                                    // manual save persists it, and the reload would wipe it, so that gets the
                                    // banner, as does a reload that would drop the edits being saved.
                                    actions.setSyncingExternalEdit(true)
                                    actions.loadWorkflow()
                                } else {
                                    // A newer version exists (SSE event likely missed): surface the reconcile
                                    // banner, which carries the actionable Reload / Keep mine choice. No toast,
                                    // as it would just duplicate the banner (the global kea handler already
                                    // skips 409).
                                    actions.setExternallyEdited(true)
                                }
                            }
                            throw error
                        }
                    }

                    // The reported case for queueing: a click on "Save draft" as the auto-save debounce
                    // fires would otherwise send two saves with the same baseline, and the second 409s.
                    return getSaveQueue(cache, values, props).run(runSave)
                },
            },
        ],
    })),
    lazyLoaders(({ actions }) => ({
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
                // The list stops at one page, so a step whose template sorts past it would read as "Template not found".
                loadMissingHogFunctionTemplates: async (templateIds: string[]) => {
                    const fetched = await Promise.all(
                        templateIds.map((templateId) =>
                            api.hogFunctions.getTemplate(encodeURIComponent(templateId)).catch((error) => {
                                // Only a template that really doesn't exist reads as missing. Other failures surface.
                                if (error?.status === 404) {
                                    return null
                                }
                                throw error
                            })
                        )
                    ).catch((error) => {
                        actions.hogFunctionTemplateLookupFailed(templateIds)
                        throw error
                    })
                    const added: Record<string, HogFunctionTemplateType> = {}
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

                // A new workflow that only sends one email to a batch is a broadcast. Offer to create it
                // as one, so it opens in the broadcast editor and lists under broadcasts.
                if (
                    (!props.id || props.id === 'new') &&
                    !props.editTemplateId &&
                    // The broadcast editor always saves this exit condition, so any other one would be lost.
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
                // Hold the form in its submitting state until the save lands, so the save button
                // keeps a loading state and cannot fire a second save. The loader created the queue
                // while it handled the action above.
                await (cache.saveQueue as ResourceSaveQueue | undefined)?.whenIdle()
            },
        },
    })),
    reducers({
        hogFunctionTemplateListLoading: [
            false,
            {
                loadHogFunctionTemplatesById: () => true,
                loadHogFunctionTemplatesByIdSuccess: () => false,
                loadHogFunctionTemplatesByIdFailure: () => false,
            },
        ],
        hogFunctionTemplateIdsLoading: [
            [] as string[],
            {
                loadMissingHogFunctionTemplates: (ids, templateIds) => [...new Set([...ids, ...templateIds])],
                loadMissingHogFunctionTemplatesSuccess: (ids, { payload }) =>
                    ids.filter((id) => !payload?.includes(id)),
                hogFunctionTemplateLookupFailed: (ids, { templateIds }) =>
                    ids.filter((id) => !templateIds.includes(id)),
            },
        ],
        hogFunctionTemplatesByIdSource: [
            {} as Record<string, HogFunctionTemplateType>,
            {
                loadHogFunctionTemplatesByIdSuccess: (state, { hogFunctionTemplatesById }) => ({
                    ...state,
                    ...hogFunctionTemplatesById,
                }),
                loadMissingHogFunctionTemplatesSuccess: (state, { hogFunctionTemplatesById }) => ({
                    ...state,
                    ...hogFunctionTemplatesById,
                }),
            },
        ],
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
        // Tracks which configuration methods the user touched during the current editing
        // session, so we can attribute saved schedules to the natural language input vs picker.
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
                // Staged drafts don't bump the live updated_at, so the draft stamp is the real last
                // save. The cast collapses the loader's union: its template/new branches build
                // literals without the draft bookkeeping fields.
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
        // Bumped on every form write. A save records the version it captured, so its response can
        // tell whether the user kept editing while the request was in flight.
        workflowEditVersion: [
            0,
            {
                setWorkflowValue: (state) => state + 1,
                setWorkflowValues: (state) => state + 1,
            },
        ],
        // Gates when per-field step messages become visible: the action ids that were present at
        // the last save/enable attempt. Every step is validated the whole time (so the node badge
        // and enable-gate work), but a step only shows its messages once the user has tried to
        // save or enable with that step in place, which is the point where they can act on them.
        // A step added later stays quiet until the next attempt.
        saveAttemptedActionIds: [
            null as string[] | null,
            {
                markSaveAttempted: (_, { actionIds }) => actionIds,
                loadWorkflowSuccess: () => null,
            },
        ],
        // Set when another channel (another UI tab, MCP, or the API) saved this workflow while we had
        // unsaved local edits that auto-save can't flush (toggled off, validation errors, or a pending
        // schedule change). Surfaces a non-destructive "reload / keep mine" banner. Cleared whenever
        // we reload or save, since both reconcile us with the server copy.
        externallyEdited: [
            false as boolean,
            {
                setExternallyEdited: (_, { externallyEdited }) => externallyEdited,
                loadWorkflowSuccess: () => false,
                saveWorkflowSuccess: () => false,
            },
        ],
        // True while we silently reconcile to an external edit (clean local state). Drives a brief
        // overlay so the canvas is disabled and visibly "working" during the reload, like auto-save.
        isSyncingExternalEdit: [
            false as boolean,
            {
                setSyncingExternalEdit: (_, { syncing }) => syncing,
                loadWorkflowSuccess: () => false,
                loadWorkflowFailure: () => false,
            },
        ],
        // Overrides the base timestamp sent with the next save. Set when the user chooses "Keep mine" on
        // the conflict banner — we adopt the latest server updated_at so their save deliberately wins
        // instead of dead-ending on a 409. Reset once any load or save reconciles us with the server.
        saveBaseUpdatedAt: [
            null as string | null,
            {
                setSaveBaseUpdatedAt: (_, { updatedAt }) => updatedAt,
                loadWorkflowSuccess: () => null,
                saveWorkflowSuccess: () => null,
            },
        ],
        // Which staged-draft action is in flight, driving the banner buttons' loading/disabled state
        // so publish and discard can't race each other or double-submit.
        draftActionPending: [
            null as 'publish' | 'discard' | null,
            {
                setDraftActionPending: (_, { pending }) => pending,
            },
        ],
        // Set while an enable reads the stored workflow: Enable shows as loading, and a second click waits.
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
        hogFunctionTemplateLoading: [
            (s) => [s.hogFunctionTemplateListLoading, s.hogFunctionTemplateIdsLoading],
            (listLoading: boolean, idsLoading: string[]) =>
                (templateId: string): boolean =>
                    listLoading || idsLoading.includes(templateId),
        ],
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
                // Build what the schedule would look like from current reducer state
                if (!scheduleStartsAt) {
                    // No start date set - if there was a saved schedule, this means delete it
                    return currentSchedule ? null : false
                }

                const rrule = isScheduleRepeating ? stateToRRule(scheduleState, scheduleStartsAt) : ONE_TIME_RRULE
                const newSchedule = { rrule, starts_at: scheduleStartsAt, timezone: scheduleTimezone }

                // Compare with saved schedule to detect changes
                if (!currentSchedule) {
                    // No saved schedule exists, so any non-null value is a pending change
                    return newSchedule
                }

                const savedStartsAt = currentSchedule.starts_at
                // An rrule saved through the API or MCP is stored as written. Compare it in the form
                // the picker regenerates, or an untouched schedule reads as an unsaved change.
                const savedRRule = isOneTimeSchedule(currentSchedule.rrule)
                    ? ONE_TIME_RRULE
                    : stateToRRule(parseRRuleToState(currentSchedule.rrule), savedStartsAt)
                const savedTimezone = currentSchedule.timezone ?? dayjs.tz.guess()

                if (rrule === savedRRule && scheduleStartsAt === savedStartsAt && scheduleTimezone === savedTimezone) {
                    return false // No changes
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
                s.hogFunctionTemplateLoading,
                s.scheduleStartsAt,
                s.saveAttemptedActionIds,
                s.integrations,
            ],
            (
                workflow: HogFlow,
                hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
                hogFunctionTemplateLoading: (templateId: string) => boolean,
                scheduleStartsAt: string | null,
                saveAttemptedActionIds: string[] | null,
                integrations: IntegrationType[] | null
            ): Record<string, HogFlowActionValidationResult | null> => {
                // Warehouse- and Slack-triggered workflows are person-less ("row-scoped").
                // Person-dependent step types make no sense without a person, so we block them at
                // save time.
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

                        if (
                            action.type === 'ab_test' &&
                            !triggerAlwaysHasPerson((triggerAction as TriggerAction | undefined)?.config)
                        ) {
                            result.valid = false
                            result.errors = {
                                _action:
                                    'An A/B test needs a trigger whose runs always have a person: an event, a cohort, or a batch of persons.',
                            }
                            acc[action.id] = result
                            return acc
                        }

                        const schemaValidation = HogFlowActionSchema.safeParse(action)

                        if (!schemaValidation.success) {
                            result.valid = false
                            result.schema = schemaValidation.error
                        } else if (isEmailStep(action)) {
                            // special case for email steps which have nested email inputs, so basic hog input validation is not enough
                            // TODO: modify email/native_email input type to flatten email inputs so we don't need this special case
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
                                // Placed on each input by the templater, not joined into one blob under
                                // the whole field. Held back until a save/enable attempt made with this
                                // step present, so opening or adding a template-started step (which
                                // always lacks a sender) reads as clean.
                                if (saveAttemptedActionIds?.includes(action.id)) {
                                    result.emailErrors = emailErrors
                                } else if (unusableSender) {
                                    // A sender that can't send is no template-start gap, so it shows before any save.
                                    result.emailErrors = { from: unusableSender }
                                }
                            }
                        } else if (isFunctionAction(action) && action.config.template_id === 'template-native-push') {
                            // Native push needs at least one delivery channel; without one the runtime
                            // throws "No push channel configured" at send time. Block publish instead.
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

                        const template =
                            isFunctionAction(action) || isTriggerFunction(action)
                                ? hogFunctionTemplatesById[action.config.template_id]
                                : undefined
                        if (
                            (isFunctionAction(action) || isTriggerFunction(action)) &&
                            (template || !hogFunctionTemplateLoading(action.config.template_id))
                        ) {
                            if (!template) {
                                result.valid = false
                                result.errors = {
                                    ...result.errors,
                                    // This is a special case for the template_id field which might need to go to a generic error message
                                    _template_id: 'Template not found',
                                }
                            } else {
                                const configValidation = CyclotronJobInputsValidation.validate(
                                    action.config.inputs,
                                    template.inputs_schema ?? [],
                                    integrations
                                )
                                // Merge so the type-specific block above (e.g. function_email's
                                // stricter `from` check) is not clobbered by the generic validator.
                                result.valid = result.valid && configValidation.valid
                                result.errors = { ...configValidation.errors, ...result.errors }
                                result.warnings = { ...result.warnings, ...configValidation.warnings }

                                if (action.type === 'function_email') {
                                    // The generic validator also joins the email sub-fields into one
                                    // blob under the `email` key; drop it so nothing renders under the
                                    // whole input. Per-field messages come from `emailErrors` instead.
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
                                // Accounts audiences may legitimately target every account — the
                                // blast-radius preview and confirm token guard the send instead.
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

        // Only a missing name blocks auto-save; the payload itself is unsaveable without one.
        // Action validation errors don't block: on an active workflow content stages into the
        // draft, which is safe to hold incomplete steps (enable and publish revalidate before
        // anything deploys, and agents stage incomplete drafts through the same API). Pausing on
        // them would strand a user's edits unsaved exactly while they iterate.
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

        // Warehouse-triggered workflows are person-less ("row-scoped"): no person data is available,
        // so person-dependent steps and person-aware exit conditions are blocked (see the serializer
        // for the authoritative enforcement).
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

        // Read off the saved row, never the editor form: a pause is server state and the form is
        // whatever the author has typed since.
        emailSendingPause: [
            (s) => [s.originalWorkflow],
            (originalWorkflow: HogFlow | null): EmailSendingPause => emailSendingPause(originalWorkflow),
        ],

        // A staged draft outlives the edits made after it, so the draft actions stay mounted while
        // the form is dirty. Gating them on a clean form made them appear and disappear on every
        // auto-save cycle.
        // Every live workflow keeps the publish slot, staged draft or not. Mounting the button only
        // once a draft exists would move the save button on the first auto-save, which is the jump
        // this editor is meant to stop. A live workflow can always be published into, so the button
        // is honest when idle: it says there is nothing staged yet.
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
                // Publish promotes the staged draft, so edits still sitting in the form would not
                // go out. Auto-save clears this a few seconds after the user stops typing.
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
                // Discarding reloads the workflow, which drops whatever the form still holds. The
                // user only agreed to lose the staged draft, so block until the form is clean.
                if (hasUnsavedChanges) {
                    return 'Save or clear your changes first'
                }
                return hasStagedDraft ? undefined : 'No changes staged to discard'
            },
        ],

        statusToggleDisabledReason: [
            (s) => [s.workflow, s.hasUnsavedChanges],
            (workflow: HogFlow, hasUnsavedChanges: boolean): string | undefined => {
                // Disabling is always allowed: it changes only the status and keeps the edits in the
                // form. Enabling would run the saved version, not the edits on screen.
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
                // A run uses the published trigger, so a trigger that lives only in the draft
                // starts nothing.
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
            // The picker returns browser-local time. Reinterpret as the schedule timezone.
            const wallClock = dayjs(pickerDate).startOf('minute').format('YYYY-MM-DDTHH:mm:ss')
            actions.setScheduleStartsAt(dayjs.tz(wallClock, values.scheduleTimezone).toISOString())
        },
        setScheduleTimezone: ({ timezone, previousTimezone }) => {
            // When timezone changes, keep the wall-clock time the same by reinterpreting
            // the current starts_at in the new timezone.
            const oldTz = previousTimezone ?? dayjs.tz.guess()
            if (values.scheduleStartsAt) {
                const wallClock = dayjs(values.scheduleStartsAt).tz(oldTz).format('YYYY-MM-DDTHH:mm:ss')
                actions.setScheduleStartsAt(dayjs.tz(wallClock, timezone).toISOString())
            }
        },
        resetWorkflow: () => {
            // Re-initialize schedule reducers from the saved schedule.
            // Using setSchedules resets all reducers atomically without triggering
            // the setScheduleTimezone listener's wall-clock reinterpretation.
            actions.setSchedules(values.schedules)
        },
        resourceEdited: ({ event }) => {
            // Another channel (a second UI tab, MCP, or the API) saved this workflow.
            if (getSaveQueue(cache, values, props).classify(event) !== 'external') {
                return
            }
            // While auto-save can flush the local buffer, reconcile silently instead of interrupting
            // with a conflict banner. When auto-save can't flush (toggled off, no name to save under,
            // or a pending schedule change, which only a manual save persists), the buffer can hold
            // real work, so the banner lets the user choose. Without the keep-local-edits reload, a
            // silent reload would drop the unsaved edits, so they get the banner too.
            const autoSaveCanFlush =
                values.autoSaveEnabled && !values.autoSaveBlockedByValidation && values.pendingSchedule === false
            if (values.hasUnsavedChanges && !(autoSaveCanFlush && values.keepsLocalEditsOnExternalEdit)) {
                actions.setExternallyEdited(true)
            } else {
                // Flag the sync first so the editor shows a brief working/disabled overlay and
                // re-enables once the fresh copy loads (like auto-save).
                actions.setSyncingExternalEdit(true)
                actions.loadWorkflow()
            }
        },
        publishDraft: async () => {
            if (!props.id || props.id === 'new' || values.draftActionPending) {
                return
            }
            // The open email editor hands over its last edit first, so the unsaved-changes check below sees it.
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
            // The "Draft saved" toast offers Publish too, while auto-save may still hold edits. The step
            // check below reads the form, so it describes the staged draft only once the form is saved.
            if (values.publishDisabledReason) {
                lemonToast.warning(values.publishDisabledReason)
                return
            }
            // Publish stays clickable with step errors, like enabling: the attempt is what reveals the
            // per-field messages, which stay hidden until then.
            if (values.workflowHasActionErrors) {
                actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
                const names = values.actionsWithErrors.map((action) => action.name).join(', ')
                lemonToast.error(`Fix these steps before publishing: ${names}`)
                return
            }
            actions.setDraftActionPending('publish')
            let preview
            try {
                // Two-step publish: the unconfirmed call only previews the impact and mints the token
                // a confirmed publish must return, so a stale draft can never be promoted blind.
                preview = await hogFlowsPublishCreate(String(ApiConfig.getCurrentTeamId()), props.id, {
                    confirm: false,
                })
            } catch {
                lemonToast.error('Could not load the publish preview. Please try again.')
                return
            } finally {
                actions.setDraftActionPending(null)
                // An edit from elsewhere waited for the preview, and a failed or canceled preview has no reload.
                // With unsaved edits it waits for their save instead, so applying it can't drop them.
                if (!values.hasUnsavedChanges) {
                    actions.replayDeferredResourceEdited()
                }
            }
            // The token covers the server's draft. When that is not the draft this editor shows, the
            // dialog would describe the wrong changes, so the user reviews the newer draft first.
            // Compared as text: the server stamps drafts to the microsecond, and a date parse drops that.
            if ((values.originalWorkflow?.draft_updated_at ?? null) !== (preview.draft_updated_at ?? null)) {
                lemonToast.warning('The staged changes were edited somewhere else. Review them, then publish again.')
                reloadKeepingEdits(values.hasUnsavedChanges, actions)
                return
            }
            // Publish reloads the workflow, which would drop edits typed while the requests ran.
            if (values.hasUnsavedChanges) {
                lemonToast.warning('Save your changes first, then publish again.')
                return
            }
            // The server judges the warning from the same copy the token covers, and refuses the confirm if
            // a later live change moves steps onto the test sender that this dialog didn't warn about. A worker
            // from before that field omits it and ignores the confirm's flag, so the editor warns then whenever
            // the staged draft has a test sender step.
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
            // The dialog stays clickable while it animates closed, and a second click would publish twice.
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
            // draftActionPending also guards the dialog's close-animation window, where a fast
            // double-click on the confirm button dispatches twice.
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
                // The detail can repeat step names and template text, so analytics gets the generic message.
                lemonToast.error((invalid && error.detail) || genericMessage, { capturedMessage: genericMessage })
                // A validation error changed nothing on the server, so edits typed meanwhile stay without the
                // banner that says someone else edited the workflow.
                if (!invalid || !values.hasUnsavedChanges) {
                    reloadKeepingEdits(values.hasUnsavedChanges, actions)
                }
            } finally {
                actions.setDraftActionPending(null)
                // An edit from elsewhere that arrived during the request waited for it. With unsaved edits it
                // waits for their save instead, so applying it can't drop them.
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
            // Also guards the dialog's close-animation window, where a fast double-click on the
            // confirm button dispatches twice.
            if (!props.id || props.id === 'new' || values.resumeEmailSendingPending) {
                return
            }
            actions.setResumeEmailSendingPending(true)
            try {
                await requestResumeEmailSending(String(values.currentProjectId), props.id)
            } finally {
                actions.setResumeEmailSendingPending(false)
                // Reload either way: on success to clear the banner, on failure because another
                // editor may have resumed it already.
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
            // The user wants their in-progress edits to win. Adopt the latest server updated_at as the
            // save baseline (without touching their canvas) so the next save passes the optimistic-lock
            // check and deliberately overwrites the other channel's version, instead of looping on 409.
            if (props.id && props.id !== 'new') {
                try {
                    const latest = await api.hogFlows.getHogFlow(props.id)
                    // A staged save also fences its live metadata write, so the live stamp moves to the latest too.
                    cache.lastSavedWorkflow = latest
                    // On an active workflow the next save races the draft slot, so its stamp is the baseline.
                    actions.setSaveBaseUpdatedAt(latest.draft_updated_at ?? latest.updated_at)
                } catch {
                    // If we can't fetch the latest timestamp, just dismiss; the 409 backstop still protects them.
                }
            }
            actions.setExternallyEdited(false)
        },
        submitWorkflow: () => {
            actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
        },
        saveWorkflowPartial: async ({ workflow, sandboxSenderConfirmed, sandboxSenderWarned }) => {
            // Recorded before the error guard: an enable attempt on an invalid draft must still
            // reveal the per-field step messages even though the save itself is aborted.
            actions.markSaveAttempted(values.workflow.actions.map((action) => action.id))
            // A status change on a dirty form sends the stored copy with the new status, so the edits
            // on screen are not saved by accident. The success listener puts them back in the form.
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
                // A second click while the check below runs would open a second dialog.
                if (values.checkingSandboxSender || cache.enablingWorkflow) {
                    return
                }
                actions.setCheckingSandboxSender(true)
                // Another tab can enable or archive the workflow while the check runs or the dialog is open,
                // and the editor may reload that copy first. Enabling then would undo an archive.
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
                    // Enabling resumes the stored live config, not the staged draft the form shows, so the
                    // sender check reads the steps that will actually run.
                    live = await fetchStoredWorkflow(merged.id)
                } finally {
                    actions.setCheckingSandboxSender(false)
                }
                // A dialog opened after the user left would ask about a workflow they no longer see.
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
                    // The form may have changed while the check ran, so the save starts again from it. The
                    // server refuses it if the steps moved onto the test sender since this check.
                    actions.saveWorkflowPartial(workflow, true, false)
                }
                return
            }
            // This is the one path that means to change the lifecycle. The loader reads the flag
            // as it handles the action below, so it describes this save and no other.
            cache.nextSaveChangesStatus = 'status' in workflow
            cache.enablingWorkflow = enabling
            cache.nextSaveSandboxSenderWarned = enabling ? sandboxSenderWarned : undefined
            cache.nextSaveKeepsFormEdits = keepsFormEdits
            actions.saveWorkflow(merged)
        },
        loadHogFunctionTemplatesByIdSuccess: () => {
            const missing = [
                ...new Set(
                    [values.originalWorkflow, values.workflow].flatMap((flow) =>
                        missingStepTemplateIds(flow, values.hogFunctionTemplatesById)
                    )
                ),
            ]
            for (const templateId of missing) {
                actions.loadHogFunctionTemplateOnce(templateId)
            }
        },
        loadWorkflowSuccess: async ({ originalWorkflow }, _, __, previousState) => {
            reportWorkflowName(props, originalWorkflow)
            const missingTemplates = [
                ...new Set(
                    [originalWorkflow, withStagedDraft(originalWorkflow)].flatMap((flow) =>
                        missingStepTemplateIds(flow, values.hogFunctionTemplatesById)
                    )
                ),
            ]
            for (const templateId of missingTemplates) {
                actions.loadHogFunctionTemplateOnce(templateId)
            }
            const previousSaveBaseline =
                (cache.lastSavedWorkflow as HogFlow | undefined) ?? selectors.originalWorkflow(previousState)
            // This response is now the save baseline. Discarding a draft moves its stamp backwards,
            // so a copy kept from an earlier save would fence later saves too loosely.
            cache.lastSavedWorkflow = undefined
            const draftSource = aiEmailDraftToRequest(props, !!cache.aiEmailDraftRequested, originalWorkflow)
            if (draftSource) {
                cache.aiEmailDraftRequested = true
                actions.loadAiEmailDraft(draftSource)
            }
            // The form edits the staged draft when one exists; the live config keeps running underneath.
            const loaded = withStagedDraft(originalWorkflow)
            const baseBeforeExternalEdit =
                values.keepsLocalEditsOnExternalEdit && selectors.isSyncingExternalEdit(previousState)
                    ? selectors.originalWorkflow(previousState)
                    : null
            const unsavedEdits = editsKeptOverReload(baseBeforeExternalEdit, values.workflow, loaded)
            // Without the keep-local-edits reload, edits typed while this silent reload ran would be reset away,
            // such as an email canvas edit that reached the form after the reload started.
            const editedDuringSilentReload =
                !values.keepsLocalEditsOnExternalEdit &&
                selectors.isSyncingExternalEdit(previousState) &&
                selectors.workflowChanged(previousState)
            if (editedDuringSilentReload) {
                actions.setExternallyEdited(true)
                // The form still holds the older copy, so saves stay fenced by it, as when no reload ran.
                cache.lastSavedWorkflow = previousSaveBaseline
            } else {
                actions.resetWorkflow(loaded)
            }
            if (Object.keys(unsavedEdits).length > 0) {
                actions.setWorkflowValues(unsavedEdits)
                actions.autoSaveWorkflow()
            }
            actions.replayDeferredResourceEdited()
            // Load schedules whatever the trigger is. A schedule outlives a switch to another trigger,
            // and a save that cannot see it creates a second one that fires next to it.
            if (props.id && props.id !== 'new') {
                try {
                    const schedules = await api.hogFlows.getHogFlowSchedules(originalWorkflow.id)
                    actions.setSchedules(schedules)
                } catch {
                    // Schedules are non-critical, don't block workflow loading
                }
            }
        },
        loadWorkflowFailure: (_, __, ___, previousState) => {
            if (selectors.isSyncingExternalEdit(previousState) && values.workflowChanged) {
                actions.setExternallyEdited(true)
            }
            actions.replayDeferredResourceEdited()
        },
        saveWorkflowFailure: ({ errorObject }) => {
            if (errorObject?.status === 400) {
                // The detail can repeat step names, so analytics gets the generic message.
                lemonToast.error(`Save workflow failed: ${errorObject.detail}`, {
                    capturedMessage: 'Save workflow failed',
                })
            }
            // Keep the queue aligned with the saves still in flight.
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
            // What this save was dispatched with. A manual save queued behind an auto-save used to
            // relabel the auto-save here, so the auto-save also ran the manual-only work below: a
            // second toast, and a second schedule write that can leave a duplicate schedule.
            const saveContext = (cache.saveContexts as SaveContext[] | undefined)?.shift()
            const isAutoSave = saveContext?.initiatedByAutoSave ?? values.isAutoSave
            // Only a manual save writes the schedule, and only once the reload below confirms it.
            // The reset at the end of this listener re-derives the schedule editor from the saved
            // schedule, so every other save must put the user's unsaved edits back afterwards.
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
                // Save pending schedule changes (only on manual save)
                const workflowId = originalWorkflow.id
                // Read the schedule this save carried. An auto-save that landed first has already
                // reset the reducers, so the live value no longer describes what the user staged.
                const pendingSchedule = saveContext ? saveContext.pendingSchedule : values.pendingSchedule
                const existingScheduleId = saveContext ? saveContext.scheduleId : values.currentSchedule?.id
                const hasScheduleChanges = pendingSchedule !== false && !!workflowId

                if (hasScheduleChanges) {
                    try {
                        // Each write answers with the saved schedule, so the editor rebaselines from
                        // the response. Re-reading the list instead would leave a created schedule
                        // unknown whenever that read failed, and the next save would add a second one.
                        // A workflow can hold several schedules, so each write only swaps the one it touched.
                        if (pendingSchedule === null && existingScheduleId) {
                            await api.hogFlows.deleteHogFlowSchedule(workflowId, existingScheduleId)
                            actions.setSchedules(values.schedules.filter((s) => s.id !== existingScheduleId))
                        } else if (pendingSchedule !== null && existingScheduleId) {
                            // The generated client answers with HogFlowScheduleApi, whose untyped
                            // `variables` does not satisfy the HogFlowSchedule the editor holds.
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
                    // Saving used to deploy immediately, so the changed contract needs a loud cue at
                    // the moment of saving, not only the status bar.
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

            // Mark workflow creation task as completed everytime it's saved for completeness
            tasksToMarkAsCompleted.push(SetupTaskId.CreateFirstWorkflow)

            // Check trigger configuration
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

            // Check if workflow has actions beyond trigger and exit
            const actionNodes = originalWorkflow.actions.filter((a) => a.type !== 'trigger' && a.type !== 'exit')
            if (actionNodes.length > 0) {
                tasksToMarkAsCompleted.push(SetupTaskId.AddWorkflowAction)
            }

            // Check if workflow is active (launched)
            if (originalWorkflow.status === 'active') {
                tasksToMarkAsCompleted.push(SetupTaskId.LaunchWorkflow)
            }

            // Make sure we submit all the tasks for completion at once in the end
            if (tasksToMarkAsCompleted.length > 0) {
                globalSetupLogic.findMounted()?.actions.markTaskAsCompleted(tasksToMarkAsCompleted)
            }

            // A staged save's response carries the live config plus the new draft blob: rebaseline the
            // form on the merged view, or the reset would wipe the just-saved edits off the canvas.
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
                // The response only reflects the payload that was sent. Anything typed while it was
                // in flight (the live email editor writes on every pause) must survive the reset and
                // stay dirty, or it vanishes from the form and the canvas reloads the stale version.
                const versionBeforeReapply = values.workflowEditVersion
                actions.setWorkflowValues(editsDuringSave)
                const queuedSaves = (cache.saveContexts as SaveContext[] | undefined) ?? []
                keepQueuedSavesCurrent(queuedSaves, versionBeforeReapply, values.workflowEditVersion)
                // A queued save runs this same check when it lands, so only the last one starts another.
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
            // A fan-out varies one field of a cadence, so a new schedule copies the selected one.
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
            // The editor reducers rebaseline from the first schedule, so a selection on any other
            // one has to reapply itself or the picker edits a schedule it does not show.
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
            // setSchedules rebaselines the picker, so edits to a surviving schedule go back after.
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
                        // An edit from elsewhere can wait for typed edits to save, and a discard saves nothing.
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

            // Replace the action rather than mutating it: subscribers diff the workflow against
            // their previous snapshot, and an in-place write updates that snapshot too, making
            // every config edit look like a no-op.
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
                    // Untouched, so the draft becomes the baseline and "Clear changes" doesn't offer the template back.
                    actions.loadWorkflowSuccess(
                        withEmailBrand(withPrefilledEmail(loaded, aiEmailDraft.draft), cache.emailBrand)
                    )
                    actions.markAiEmailDraftApplied()
                }
            }
            captureAiEmailDraft('workflow', request, aiEmailDraft, skipped)
        },
        loadHogFunctionTemplateOnce: ({ templateId }) => {
            if (
                !values.hogFunctionTemplatesById[templateId] &&
                !values.hogFunctionTemplateIdsLoading.includes(templateId)
            ) {
                actions.loadMissingHogFunctionTemplates([templateId])
            }
        },
        switchSlackRecipientMode: ({ actionId, mode }) => {
            const step = values.workflow.actions.find((action) => action.id === actionId)
            if (!step || !isFunctionAction(step)) {
                return
            }
            const currentMode = slackRecipientMode(step.config.template_id)
            if (!currentMode || currentMode === mode) {
                return
            }
            if (savesOutput(step.output_variable)) {
                lemonToast.error(
                    'This step saves its result to a variable. Remove it under Output variables before you switch.'
                )
                return
            }
            const sourceSchema = values.hogFunctionTemplatesById[step.config.template_id]?.inputs_schema
            const target = values.hogFunctionTemplatesById[TEMPLATE_ID_BY_MODE[mode]]
            if (!sourceSchema || !target) {
                return
            }
            const targetSchema = target.inputs_schema ?? []
            const dropped = droppedSlackSettings(step, sourceSchema)
            if (dropped.length === 0) {
                actions.setWorkflowAction(actionId, switchSlackStep(step, mode, targetSchema))
                return
            }
            LemonDialog.open({
                title: 'Switch Slack recipient?',
                description: `Switching removes ${dropped.join(', ')} from this step. The workspace and plain text message stay.`,
                primaryButton: {
                    children: 'Switch',
                    onClick: () => {
                        // A reload from another editor's save can still replace the step, so ask again after it.
                        const current = values.workflow.actions.find((action) => action.id === actionId)
                        if (!values.isSyncingExternalEdit && objectsEqual(current, step)) {
                            actions.setWorkflowAction(actionId, switchSlackStep(step, mode, targetSchema))
                        } else {
                            actions.switchSlackRecipientMode(actionId, mode)
                        }
                    },
                },
                secondaryButton: { children: 'Cancel' },
            })
        },
        setWorkflowAction: async ({ actionId, action }) => {
            if (values.isViewOnly) {
                return
            }
            const newActions = values.workflow.actions.map((a) => (a.id === actionId ? action : a))
            actions.setWorkflowValues({ actions: newActions })
            actions.autoSaveWorkflow()
            const templateId = 'template_id' in action.config ? action.config.template_id : undefined
            if (templateId) {
                actions.loadHogFunctionTemplateOnce(templateId)
            }
        },
        setWorkflowActionEdges: async ({ actionId, edges }) => {
            if (values.isViewOnly) {
                return
            }
            // Helper method - Replaces all edges related to the action with the new edges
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

            // Active workflows auto-save too: their content edits route into the staged draft
            // (stage_draft in the saveWorkflow loader), so nothing deploys without an explicit publish.
            const shouldSkip =
                !values.autoSaveEnabled ||
                values.isViewOnly ||
                !props.id ||
                props.id === 'new' ||
                !!props.editTemplateId ||
                !values.workflowChanged ||
                values.autoSaveBlockedByValidation ||
                values.isSyncingExternalEdit ||
                // The banner asks first, and a save could overwrite the newer copy without it.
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
                // An authenticated call, so only a user who can edit the workflow starts a run.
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
    // A sender verified or added in another tab then clears its step error on return, without a reload.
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
