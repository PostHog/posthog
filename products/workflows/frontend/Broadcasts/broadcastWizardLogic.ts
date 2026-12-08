import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import { LemonDialog, lemonToast } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { humanFriendlyDuration } from 'lib/utils/durations'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { objectsEqual } from 'lib/utils/objects'
import { withEmailEditorOpen } from 'scenes/hog-functions/email-templater/emailTemplaterLogic'
import { projectLogic } from 'scenes/projectLogic'
import { Scene } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { TodayAutomateRecent } from '~/layout/today/todayAutomateRecents'
import { TODAY_RECENT_KEY } from '~/layout/today/todayRecents'
import {
    AnyPropertyFilter,
    Breadcrumb,
    IntegrationType,
    PropertyFilterType,
    PropertyOperator,
    ResourceEditedEvent,
    TeamPublicType,
    TeamType,
} from '~/types'

import { cohortsRetrieve } from 'products/cohorts/frontend/generated/api'
import { resourceEditedLogic } from 'products/notifications/frontend/resourceEditedLogic'
import {
    hogFlowsBatchJobsCancelCreate,
    hogFlowsBatchJobsCreate,
    hogFlowsBatchJobsList,
    hogFlowsCreate,
    hogFlowsPartialUpdate,
    hogFlowsRetrieve,
    hogFlowsSchedulesCreate,
    hogFlowsSchedulesDestroy,
    hogFlowsUserBlastRadiusCreate,
} from 'products/workflows/frontend/generated/api'
import type {
    BlastRadiusApi,
    BlastRadiusRequestApi,
    HogFlowApi,
    HogFlowBatchJobApi,
    HogFlowConversionApi,
    EmailDraftRequestApi,
    HogFlowEmailSendingRateLimitApi,
    HogFlowScheduleApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { resolveDefaultEmailSender } from '../Channels/defaultEmailSender'
import { UNVERIFIED_SENDER_MESSAGE } from '../Channels/emailSendingMessages'
import {
    AiEmailDraftResult,
    DRAFT_SOURCE_PARAM,
    aiEmailDraftFailureMessage,
    captureAiEmailDraft,
    parseEmailDraftSource,
    requestAiEmailDraft,
} from '../MessageAudience/aiEmailDraft'
import type { AiEmailDraftStatusProps } from '../MessageAudience/AiEmailDraftStatus'
import { EmailBrand, applyEmailBrand, loadEmailBrand } from '../MessageAudience/emailBrand'
import { ATTEMPT_PREFILL_PARAM, parseAttemptPrefill } from '../MessageAudience/messageAudienceAttempts'
import {
    EMAIL_PREFILL_PARAM,
    MessageDraft,
    messageDraftEmail,
    parseMessageDraftPrefill,
} from '../MessageAudience/messageDrafts'
import type { MissingRecipientEmailBannerProps } from '../Workflows/hogflows/steps/components/MissingRecipientEmailBanner'
import {
    DEFAULT_STATE,
    ONE_TIME_RRULE,
    ScheduleState,
    buildSummary,
    isOneTimeSchedule,
    parseRRuleToState,
    stateToRRule,
} from '../Workflows/hogflows/steps/components/rrule-helpers'
import { getTeamUtmDefaults, newEmailUtmConfig } from '../Workflows/hogflows/steps/components/utmDefaults'
import type { UtmTagKey, UtmTagValues } from '../Workflows/hogflows/steps/components/UtmTagFields'
import {
    REALTIME_COHORT_STATUS_POLL_MS,
    isRealtimeCohortUnresolved,
    keepOnlyRealtimeCohort,
} from '../Workflows/hogflows/steps/realtimeCohortStatus'
import { recipientEmailProperty } from '../Workflows/hogflows/steps/recipientEmail'
import { isRejectedAudience } from '../Workflows/hogflows/steps/rejectedAudience'
import { getTemplatingError } from '../Workflows/hogflows/steps/templatingError'
import { ResourceSaveQueue } from '../Workflows/resourceSaveQueue'
import {
    type AudienceCohortLaunchError,
    audienceCohortIds,
    audienceCohortLaunchError,
    blockingCohortLaunchErrors,
    toAudienceCohort,
} from './audience/audienceList'
import {
    AUDIENCE_PREFILL_PARAM,
    type BroadcastPrefill,
    NAME_PREFILL_PARAM,
    parseBroadcastAudiencePrefill,
    parseSourceRecordPrefill,
    SOURCE_PREFILL_PARAM,
    SOURCE_RECORD_PREFILL_PARAM,
} from './broadcastAudiencePrefill'
import {
    confirmArchiveBroadcast,
    confirmDeleteBroadcast,
    confirmOpenInWorkflowEditor,
    restoreBroadcast,
} from './broadcastLifecycle'
import {
    BROADCAST_MESSAGE_ACTION_TYPES,
    BroadcastChannel,
    BroadcastStatus,
    StoppableBroadcast,
    canEditInWizard,
    canMoveToDraft,
    getBroadcastChannel,
    getBroadcastStatus,
    opensAsBroadcast,
} from './broadcastsLogic'
import {
    advanceAgentDraft,
    broadcastPath,
    COMPOSER_DRAFT_PARAM,
    COMPOSER_DRAFT_VALUE,
    editedFields,
    loadComposerDraft,
    loadEntrySource,
    saveComposerDraft,
    saveEntrySource,
    snapshotBroadcast,
} from './broadcastUsage'

export type BroadcastWizardStep = 'recipients' | 'goal' | 'content' | 'schedule' | 'review'

const DEFAULT_BROADCAST_NAME = 'New broadcast'
const EMAIL_AUTOSAVE_RETRIES = 3
const EMAIL_AUTOSAVE_RETRY_MS = 2000

export const BROADCAST_WIZARD_STEPS: BroadcastWizardStep[] = ['recipients', 'goal', 'content', 'schedule', 'review']

// Shown in the stepper, and named to PostHog AI so it points the user at the step they can see.
export const BROADCAST_WIZARD_STEP_LABELS: Record<BroadcastWizardStep, string> = {
    recipients: 'Recipients',
    goal: 'Goal',
    content: 'Content',
    schedule: 'Schedule',
    review: 'Review',
}

export type BroadcastScheduleMode = 'now' | 'later' | 'recurring'

// The value stored in the email action's `inputs.email.value`, mirroring the
// `template-email` hog function template's default input shape.
export interface BroadcastEmailValue {
    to: { email: string; name?: string }
    from: { integrationId?: number | null; integrationIds?: number[] }
    replyTo?: string
    cc?: string
    bcc?: string
    subject: string
    preheader?: string
    text: string
    html: string
    design: Record<string, any> | null
}

export const DEFAULT_BROADCAST_EMAIL: BroadcastEmailValue = {
    to: { email: '{{ person.properties.email }}', name: '' },
    from: {},
    replyTo: '',
    cc: '',
    bcc: '',
    subject: '',
    preheader: '',
    text: '',
    html: '',
    design: null,
}

export type BroadcastABTestMode = 'split' | 'pilot'
export type BroadcastEditingVariant = 'a' | 'b'

/** A broadcast A/B test: variant B's email and how the two variants are judged. Variant A is `email`. */
export interface BroadcastABTest {
    email: BroadcastEmailValue
    metric: 'clicks' | 'conversion'
    // Null leaves the deadline at its default: 4 hours for clicks and 24 for a goal.
    deadlineHours: number | null
    mode: BroadcastABTestMode
}

/** Settings on the email step that the email content itself does not carry. */
export interface BroadcastEmailSettings {
    /** The opt-out category. People who opted out of it are skipped. */
    messageCategoryId: string | null
    messageCategoryType: string | null
    trackingEnabled: boolean
    /** Connects tracked clicks to the sessions they start, unless the project turned that off. */
    runLinkTagEnabled: boolean
    utmTagsEnabled: boolean
    /** Sends a marketing email past the team's frequency cap, for time-sensitive email. */
    skipFrequencyCap: boolean
    utmParams: UtmTagValues
    /** The utmParams keys that still follow the team default. Absent on broadcasts saved before team defaults. */
    utmParamsFromDefault?: UtmTagKey[]
}

export const DEFAULT_BROADCAST_EMAIL_SETTINGS: BroadcastEmailSettings = {
    messageCategoryId: null,
    messageCategoryType: null,
    trackingEnabled: true,
    runLinkTagEnabled: true,
    utmTagsEnabled: false,
    skipFrequencyCap: false,
    utmParams: {},
}

/** The push step's inputs the wizard edits, mirroring the `template-native-push` template. */
export interface BroadcastPushValue {
    /** Firebase and Apple push integrations to send through. */
    channels: number[]
    title: string
    body: string
}

export const DEFAULT_BROADCAST_PUSH: BroadcastPushValue = { channels: [], title: '', body: '' }

export const PUSH_INTEGRATION_KINDS = ['firebase', 'apns']
export const NO_PUSH_CHANNELS_REASON = "Your project doesn't have push set up yet"
export const PUSH_CHANNELS_LOAD_FAILED_REASON = "Couldn't check your push setup"

// A person with any registered device has a person property under this prefix.
const PUSH_SUBSCRIBED_HOGQL =
    "arrayExists(k -> startsWith(k, '$device_push_subscription_'), JSONExtractKeys(properties))"

export interface BroadcastChannelReach {
    channel: BroadcastChannel
    /** People who match the audience. */
    total: number
    /** People who match and can get the message: an email address, or a device registered for push. */
    reachable: number
}

interface BroadcastChannelReachCounts extends Omit<BroadcastChannelReach, 'total'> {
    /** Null for push, whose total is the blast radius count. */
    total: number | null
}

export function findPushInputs(broadcast: HogFlowApi | null): Record<string, any> | undefined {
    return broadcast ? findAction(broadcast, BROADCAST_MESSAGE_ACTION_TYPES.push)?.config?.inputs : undefined
}

function readPush(broadcast: HogFlowApi): BroadcastPushValue | null {
    const inputs = findPushInputs(broadcast)
    if (!inputs) {
        return null
    }
    return {
        channels: inputs.channels?.value ?? [],
        title: inputs.title?.value ?? '',
        body: inputs.body?.value ?? '',
    }
}

// A saved input without `templating` renders as Hog in the worker, so only a new input defaults to Liquid.
function inputTemplating(existing: { templating?: string } | undefined): string {
    return existing ? (existing.templating ?? 'hog') : 'liquid'
}

export type BroadcastTemplatingErrors = Partial<
    Record<'subject' | 'preheader' | 'body' | 'to' | 'title' | 'message', string>
>

// The worker parses the template for each recipient, so one that can't parse fails every send.
export function getBroadcastTemplatingErrors(
    channel: BroadcastChannel,
    email: BroadcastEmailValue,
    push: BroadcastPushValue,
    broadcast: HogFlowApi | null
): BroadcastTemplatingErrors {
    if (channel === 'push') {
        const inputs = findPushInputs(broadcast)
        return {
            title: getTemplatingError(push.title, inputTemplating(inputs?.title)),
            message: getTemplatingError(push.body, inputTemplating(inputs?.body)),
        }
    }
    const templating = inputTemplating(
        broadcast ? findAction(broadcast, 'function_email')?.config?.inputs?.email : undefined
    )
    return {
        subject: getTemplatingError(email.subject, templating),
        preheader: getTemplatingError(email.preheader ?? '', templating),
        body: getTemplatingError(email.html, templating) ?? getTemplatingError(email.text, templating),
        to: getTemplatingError(email.to?.email ?? '', templating),
    }
}

// Inputs the wizard does not show, such as a custom recipient or extra data keys set in the workflow
// editor, keep their saved values.
export function pushInputs(push: BroadcastPushValue, existing: Record<string, any> = {}): Record<string, any> {
    return {
        ...existing,
        // A batch run's person is the recipient, as in the template's default.
        distinctId: existing.distinctId ?? { value: '{event.distinct_id}' },
        channels: { value: push.channels },
        title: { value: push.title, templating: inputTemplating(existing.title) },
        body: { value: push.body, templating: inputTemplating(existing.body) },
        data: existing.data ?? { value: {} },
    }
}

export function hasMessageContent(
    channel: BroadcastChannel,
    email: BroadcastEmailValue,
    push: BroadcastPushValue
): boolean {
    return channel === 'push'
        ? !!(push.title || push.body)
        : !!(email.subject || email.html || email.text || email.design)
}

function readChannel(broadcast: HogFlowApi): BroadcastChannel {
    return getBroadcastChannel(broadcast.actions as any)
}

function readEmailSettings(broadcast: HogFlowApi): BroadcastEmailSettings | null {
    const config =
        findAction(broadcast, 'function_email')?.config ??
        findAction(broadcast, BROADCAST_MESSAGE_ACTION_TYPES.push)?.config
    if (!config) {
        return null
    }
    return {
        messageCategoryId: config.message_category_id ?? null,
        messageCategoryType: config.message_category_type ?? null,
        trackingEnabled: config.tracking_enabled !== false,
        runLinkTagEnabled: config.run_link_tag_enabled !== false,
        utmTagsEnabled: config.utm_tags_enabled === true,
        skipFrequencyCap: config.skip_frequency_cap === true,
        utmParams: config.utm_params ?? {},
        utmParamsFromDefault: config.utm_params_from_default,
    }
}

function emailSettingsConfig(settings: BroadcastEmailSettings | undefined): Record<string, any> {
    if (!settings) {
        return {}
    }
    return {
        message_category_id: settings.messageCategoryId ?? undefined,
        message_category_type: settings.messageCategoryType ?? undefined,
        tracking_enabled: settings.trackingEnabled,
        run_link_tag_enabled: settings.runLinkTagEnabled,
        utm_tags_enabled: settings.utmTagsEnabled,
        skip_frequency_cap: settings.skipFrequencyCap,
        utm_params: settings.utmParams,
        utm_params_from_default: settings.utmParamsFromDefault,
    }
}

export const DEFAULT_BROADCAST_CONVERSION: HogFlowConversionApi = {
    events: [],
    filters: [],
    window: '7d',
}

// pinned: action node ids referenced by saved broadcasts — renaming breaks resume of existing drafts
const TRIGGER_ACTION_ID = 'trigger_node'
export const EMAIL_ACTION_ID = 'email_node'
const PUSH_ACTION_ID = 'push_node'
const EXIT_ACTION_ID = 'exit_node'

function findAction(broadcast: HogFlowApi, type: string): Record<string, any> | undefined {
    const flowActions = (broadcast.actions ?? []) as unknown as Record<string, any>[]
    // In an A/B test the broadcast's email is variant A, on the test's first branch.
    return (type === 'function_email' && abTestVariantAction(broadcast, 0)) || flowActions.find((a) => a.type === type)
}

export function hasABTestGoal(goal: Record<string, any> | null | undefined): boolean {
    return !!(goal?.events?.length || goal?.filters?.length)
}

function abTestVariantAction(broadcast: HogFlowApi, index: number): Record<string, any> | undefined {
    const flowActions = (broadcast.actions ?? []) as unknown as Record<string, any>[]
    const abTest = flowActions.find((action) => action.type === 'ab_test')
    const edge =
        abTest && broadcast.edges?.find((e) => e.from === abTest.id && e.type === 'branch' && e.index === index)
    return edge ? flowActions.find((action) => action.id === edge.to) : undefined
}

export function readABTest(broadcast: HogFlowApi): BroadcastABTest | null {
    const config = findAction(broadcast, 'ab_test')?.config
    if (!config) {
        return null
    }
    const variantB = abTestVariantAction(broadcast, 1)?.config?.inputs?.email?.value
    return {
        email: { ...DEFAULT_BROADCAST_EMAIL, ...variantB },
        metric: config.metric === 'conversion' ? 'conversion' : 'clicks',
        deadlineHours: config.deadline_hours ?? null,
        mode: config.mode === 'pilot' ? 'pilot' : 'split',
    }
}

function readAudience(broadcast: HogFlowApi): AnyPropertyFilter[] | undefined {
    return findAction(broadcast, 'trigger')?.config?.filters?.properties as AnyPropertyFilter[] | undefined
}

// The wizard never edits this setting, but a broadcast created through the API can carry it, and the send applies it.
export function readFilterTestAccounts(broadcast: HogFlowApi | null): boolean {
    return !!broadcast && findAction(broadcast, 'trigger')?.config?.filters?.filter_test_accounts === true
}

function previewFilters(
    properties: AnyPropertyFilter[],
    broadcast: HogFlowApi | null
): BlastRadiusRequestApi['filters'] {
    return readFilterTestAccounts(broadcast) ? { properties, filter_test_accounts: true } : { properties }
}

// Compares two server copies, so derived keys the server adds (such as bytecode) match on both sides.
// A field the other edit changed must follow the saved copy, or the next save sends the stale value back
// under a fresh base and overwrites that edit without a conflict. A field it did not change keeps the
// local value, so an unsaved local edit (a rename, an audience change) is not lost.
function changedElsewhere<T>(latest: HogFlowApi, base: HogFlowApi | null, read: (broadcast: HogFlowApi) => T): boolean {
    return !base || !objectsEqual(read(latest), read(base))
}

export type BroadcastSummaryTab = 'overview' | 'content' | 'runs' | 'history'

/** About how long `remaining` emails take at `limit`. Empty when nothing is left or no limit applies. */
export function remainingSendDuration(remaining: number | null, limit: HogFlowEmailSendingRateLimitApi | null): string {
    if (!limit || !remaining) {
        return ''
    }
    // An estimate: the worker holds sends under the limit by rescheduling them, and it
    // retries on a jittered delay, so the real send runs a little longer than this.
    const perSecond = limit.count / (limit.period === 'hour' ? 3600 : 60)
    return humanFriendlyDuration(Math.ceil(remaining / perSecond), { maxUnits: 2 })
}

export interface BroadcastWizardLogicProps {
    id: string // 'new' for new broadcasts, or a UUID for editing/viewing
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastWizardLogicValues {
    integrations: IntegrationType[] | null // integrationsLogic
    integrationsLoading: boolean // integrationsLogic
    currentProjectId: number | null // projectLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    abTest: BroadcastABTest | null
    abTestTemplatingErrors: BroadcastTemplatingErrors
    aiEmailDraft: AiEmailDraftResult | null
    aiEmailDraftApplied: boolean
    aiEmailDraftLoading: boolean
    aiEmailDraftStatus: AiEmailDraftStatusProps | null
    audienceCohortLaunchErrors: AudienceCohortLaunchError[]
    audienceLimit: number | null
    audienceProperties: AnyPropertyFilter[]
    batchJobs: HogFlowBatchJobApi[]
    batchJobsFailed: boolean
    batchJobsLoading: boolean
    blastRadius: BlastRadiusApi | null
    blastRadiusError: string | null
    blastRadiusLoading: boolean
    breadcrumbs: Breadcrumb[]
    broadcast: HogFlowApi | null
    broadcastAsWorkflow: HogFlowApi | null
    broadcastId: string | null
    broadcastLoading: boolean
    canEditContent: boolean
    canMoveToDraft: boolean
    channel: BroadcastChannel
    channelReach: BroadcastChannelReach | null
    channelReachCounts: BroadcastChannelReachCounts | null
    channelReachCountsLoading: boolean
    conversion: HogFlowConversionApi
    currentStep: BroadcastWizardStep
    currentStepHasErrors: boolean
    duplicating: boolean
    editingVariant: BroadcastEditingVariant
    effectiveTimezone: string
    email: BroadcastEmailValue
    emailBrand: EmailBrand | null
    emailBrandLoading: boolean
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null
    emailSettings: BroadcastEmailSettings
    emailStepSensitive: boolean
    entryAttemptId: string | null
    entrySource: string | null
    expandedRunIds: string[]
    expandedRunOverride: string[] | null
    firstInvalidStep: BroadcastWizardStep | null
    goalEnabled: boolean
    hasHydrated: boolean
    hasLoadedBatchJobs: boolean
    hasPushChannels: boolean
    isReadOnly: boolean
    launching: boolean
    linkAudienceRejected: boolean
    missingRecipientEmail: MissingRecipientEmailBannerProps | null
    movingToDraft: boolean
    name: string
    push: BroadcastPushValue
    pushUnavailableReason: "Couldn't check your push setup" | "Your project doesn't have push set up yet" | null
    rateLimitErrors: {
        review: string | null
        schedule: string | null
    }
    rateLimitMessage: string | null
    rateLimitNeeded: RateLimitNeeded | null
    rateLimitedSendDuration: string
    recipientEmailProperty: string | null
    recipientsWithoutEmail: number | null
    recipientsWithoutEmailLoading: boolean
    recurringRepeating: boolean
    recurringStartsAt: string | null
    saving: boolean
    savingForEmailEditor: boolean
    scheduleMode: BroadcastScheduleMode
    scheduleState: ScheduleState
    scheduleSummary: string
    scheduleTimezone: string | null
    selectedSender: IntegrationType | null
    sendAt: string | null
    sourceRecord: string | null
    stepValidationErrors: Record<BroadcastWizardStep, string[]>
    stepValidationErrorsWithoutTest: Record<BroadcastWizardStep, string[]>
    summaryStatus: BroadcastStatus
    summaryTab: BroadcastSummaryTab
    tags: string[]
    templatingErrors: BroadcastTemplatingErrors
    todayRecent: TodayAutomateRecent | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastWizardLogicActions {
    resourceEdited: (event: ResourceEditedEvent) => {
        event: ResourceEditedEvent
    } // resourceEditedLogic
    applyAiEmailDraft: (draft: MessageDraft) => {
        draft: MessageDraft
    }
    applyDefaultSender: () => {
        value: true
    }
    applyExternalEdit: (
        broadcast: HogFlowApi,
        base: HogFlowApi | null
    ) => {
        base: HogFlowApi | null
        broadcast: HogFlowApi
    }
    applySuggestedRateLimit: () => {
        value: true
    }
    archiveBroadcast: () => {
        value: true
    }
    brandApplied: (content: Pick<BroadcastEmailValue, 'design' | 'html'>) => {
        content: Pick<BroadcastEmailValue, 'design' | 'html'>
    }
    collapseRun: (runId: string) => {
        runId: string
    }
    continueStep: () => {
        value: true
    }
    defaultSenderApplied: (integrationId: number) => {
        integrationId: number
    }
    deleteBroadcast: () => {
        value: true
    }
    draftAutosaved: (broadcast: HogFlowApi) => {
        broadcast: HogFlowApi
    }
    duplicateBroadcast: () => {
        value: true
    }
    duplicateBroadcastFinished: () => {
        value: true
    }
    editEmailContent: () => {
        value: true
    }
    ensureDraft: () => {
        value: true
    }
    expandRun: (runId: string) => {
        runId: string
    }
    hydrateFromBroadcast: (broadcast: HogFlowApi) => {
        broadcast: HogFlowApi
    }
    landOnPrefilledStep: () => {
        value: true
    }
    landOnStep: (step: BroadcastWizardStep) => {
        step: BroadcastWizardStep
    }
    launchBroadcast: () => {
        value: true
    }
    launchBroadcastFinished: () => {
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
    loadBatchJobs: () => any
    loadBatchJobsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadBatchJobsSuccess: (
        batchJobs: HogFlowBatchJobApi[],
        payload?: any
    ) => {
        batchJobs: HogFlowBatchJobApi[]
        payload?: any
    }
    loadBlastRadius: () => {
        value: true
    }
    loadBlastRadiusFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadBlastRadiusSuccess: (
        blastRadius: BlastRadiusApi | null,
        payload?: {
            value: true
        }
    ) => {
        blastRadius: BlastRadiusApi | null
        payload?: {
            value: true
        }
    }
    loadBroadcast: () => any
    loadBroadcastFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadBroadcastSuccess: (
        broadcast: HogFlowApi | null,
        payload?: any
    ) => {
        broadcast: HogFlowApi | null
        payload?: any
    }
    loadChannelReach: (_: any) => any
    loadChannelReachFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadChannelReachSuccess: (
        channelReachCounts: {
            channel: BroadcastChannel
            reachable: number
            total: number
        } | null,
        payload?: any
    ) => {
        channelReachCounts: {
            channel: BroadcastChannel
            reachable: number
            total: number
        } | null
        payload?: any
    }
    loadEmailBrand: () => any
    loadEmailBrandFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadEmailBrandSuccess: (
        emailBrand: EmailBrand | null,
        payload?: any
    ) => {
        emailBrand: EmailBrand | null
        payload?: any
    }
    loadExternalEdit: () => {
        value: true
    }
    loadRecipientsWithoutEmail: (_: any) => any
    loadRecipientsWithoutEmailFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadRecipientsWithoutEmailSuccess: (
        recipientsWithoutEmail: number | null,
        payload?: any
    ) => {
        recipientsWithoutEmail: number | null
        payload?: any
    }
    moveToDraft: () => {
        value: true
    }
    moveToDraftFinished: () => {
        value: true
    }
    nextStep: () => {
        value: true
    }
    openInWorkflowEditor: () => {
        value: true
    }
    openInWorkflowEditorConfirmed: () => {
        value: true
    }
    prefillFromLink: (prefill: BroadcastPrefill) => {
        prefill: BroadcastPrefill
    }
    prevStep: () => {
        value: true
    }
    rejectLinkAudience: () => {
        value: true
    }
    replayDeferredEdit: () => {
        value: true
    }
    reportReviewVisit: () => {
        value: true
    }
    requestChannel: (channel: BroadcastChannel) => {
        channel: BroadcastChannel
    }
    restoreBroadcast: () => {
        value: true
    }
    saveBroadcastFinished: (broadcast: HogFlowApi | null) => {
        broadcast: HogFlowApi | null
    }
    saveName: () => {
        value: true
    }
    seedTeamUtmDefaults: (
        settings: Pick<BroadcastEmailSettings, 'utmParams' | 'utmParamsFromDefault' | 'utmTagsEnabled'>
    ) => {
        settings: Pick<BroadcastEmailSettings, 'utmParams' | 'utmParamsFromDefault' | 'utmTagsEnabled'>
    }
    sendToEveryoneAfterRejectedLink: () => {
        value: true
    }
    setABTest: (abTest: BroadcastABTest | null) => {
        abTest: BroadcastABTest | null
    }
    setAudienceCohortLaunchErrors: (errors: AudienceCohortLaunchError[]) => {
        errors: AudienceCohortLaunchError[]
    }
    setAudienceProperties: (properties: AnyPropertyFilter[]) => {
        properties: AnyPropertyFilter[]
    }
    setBlastRadiusError: (error: string | null) => {
        error: string | null
    }
    setChannel: (channel: BroadcastChannel) => {
        channel: BroadcastChannel
    }
    setConversion: (conversion: HogFlowConversionApi) => {
        conversion: HogFlowConversionApi
    }
    setEditingVariant: (variant: BroadcastEditingVariant) => {
        variant: BroadcastEditingVariant
    }
    setEmail: (email: BroadcastEmailValue) => {
        email: BroadcastEmailValue
    }
    setEmailRateLimit: (emailRateLimit: HogFlowEmailSendingRateLimitApi | null) => {
        emailRateLimit: HogFlowEmailSendingRateLimitApi | null
    }
    setEmailSettings: (settings: Partial<BroadcastEmailSettings>) => {
        settings: Partial<BroadcastEmailSettings>
    }
    setExpandedRunOverride: (runIds: string[]) => {
        runIds: string[]
    }
    setGoalEnabled: (enabled: boolean) => {
        enabled: boolean
    }
    setName: (name: string) => {
        name: string
    }
    setPush: (push: BroadcastPushValue) => {
        push: BroadcastPushValue
    }
    setRecurringRepeating: (repeating: boolean) => {
        repeating: boolean
    }
    setRecurringStartsAt: (startsAt: string | null) => {
        startsAt: string | null
    }
    setRecurringStartsAtFromPicker: (pickerDate: string | null) => {
        pickerDate: string | null
    }
    setSavingForEmailEditor: (saving: boolean) => {
        saving: boolean
    }
    setScheduleMode: (mode: BroadcastScheduleMode) => {
        mode: BroadcastScheduleMode
    }
    setScheduleState: (
        state: ScheduleState,
        source?: 'natural_language' | 'picker'
    ) => {
        source: 'natural_language' | 'picker'
        state: ScheduleState
    }
    setScheduleTimezone: (
        timezone: string,
        previousTimezone?: string
    ) => {
        previousTimezone: string | undefined
        timezone: string
    }
    setSendAt: (sendAt: string | null) => {
        sendAt: string | null
    }
    setSendAtFromPicker: (pickerDate: string | null) => {
        pickerDate: string | null
    }
    setStep: (step: BroadcastWizardStep) => {
        step: BroadcastWizardStep
    }
    setSummaryTab: (tab: BroadcastSummaryTab) => {
        tab: BroadcastSummaryTab
    }
    setTags: (tags: string[]) => {
        tags: string[]
    }
    showSavedDraftUrl: () => {
        value: true
    }
    stayOnRecipients: () => {
        value: true
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface broadcastWizardLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        emailStepSensitive: (broadcast: HogFlowApi | null) => boolean
        channelReach: (
            channelReachCounts: BroadcastChannelReachCounts | null,
            blastRadius: BlastRadiusApi | null
        ) => BroadcastChannelReach | null
        aiEmailDraftStatus: (
            aiEmailDraftLoading: boolean,
            aiEmailDraftApplied: boolean,
            aiEmailDraft: AiEmailDraftResult | null
        ) => AiEmailDraftStatusProps | null
        broadcastAsWorkflow: (
            broadcast: HogFlowApi | null,
            name: string,
            audienceProperties: AnyPropertyFilter[],
            goalEnabled: boolean,
            conversion: HogFlowConversionApi,
            email: BroadcastEmailValue,
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null,
            emailSettings: BroadcastEmailSettings,
            channel: BroadcastChannel,
            push: BroadcastPushValue
        ) => HogFlowApi | null
        broadcastId: (broadcast: HogFlowApi | null, id: string) => string | null
        expandedRunIds: (expandedRunOverride: string[] | null, batchJobs: HogFlowBatchJobApi[]) => string[]
        canMoveToDraft: (
            broadcast: HogFlowApi | null,
            batchJobs: HogFlowBatchJobApi[],
            hasLoadedBatchJobs: boolean
        ) => boolean
        canEditContent: (broadcast: HogFlowApi | null) => boolean
        summaryStatus: (
            broadcast: HogFlowApi | null,
            batchJobs: HogFlowBatchJobApi[],
            hasLoadedBatchJobs: boolean
        ) => BroadcastStatus
        isReadOnly: (broadcast: HogFlowApi | null) => boolean
        effectiveTimezone: (scheduleTimezone: string | null, currentTeam: TeamPublicType | TeamType | null) => string
        recipientEmailProperty: (email: BroadcastEmailValue, channel: BroadcastChannel) => string | null
        hasPushChannels: (integrations: IntegrationType[] | null) => boolean
        pushUnavailableReason: (
            hasPushChannels: boolean,
            integrations: IntegrationType[] | null,
            integrationsLoading: boolean
        ) => "Couldn't check your push setup" | "Your project doesn't have push set up yet" | null
        missingRecipientEmail: (
            recipientEmailProperty: string | null,
            recipientsWithoutEmail: number | null,
            blastRadius: BlastRadiusApi | null
        ) => MissingRecipientEmailBannerProps | null
        selectedSender: (email: BroadcastEmailValue, integrations: IntegrationType[] | null) => IntegrationType | null
        templatingErrors: (
            channel: BroadcastChannel,
            email: BroadcastEmailValue,
            push: BroadcastPushValue,
            broadcast: HogFlowApi | null
        ) => BroadcastTemplatingErrors
        abTestTemplatingErrors: (
            abTest: BroadcastABTest | null,
            push: BroadcastPushValue,
            broadcast: HogFlowApi | null
        ) => BroadcastTemplatingErrors
        audienceLimit: (
            blastRadius: BlastRadiusApi | null,
            channel: BroadcastChannel,
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null
        ) => number | null
        rateLimitNeeded: (
            blastRadius: BlastRadiusApi | null,
            channel: BroadcastChannel,
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null
        ) => RateLimitNeeded | null
        rateLimitMessage: (
            rateLimitNeeded: RateLimitNeeded | null,
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null
        ) => string | null
        rateLimitErrors: (
            rateLimitMessage: string | null,
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null
        ) => {
            review: string | null
            schedule: string | null
        }
        stepValidationErrorsWithoutTest: (
            goalEnabled: boolean,
            conversion: HogFlowConversionApi,
            email: BroadcastEmailValue,
            scheduleMode: BroadcastScheduleMode,
            sendAt: string | null,
            recurringStartsAt: string | null,
            integrations: IntegrationType[] | null,
            integrationsLoading: boolean,
            linkAudienceRejected: boolean,
            audienceProperties: AnyPropertyFilter[],
            audienceCohortLaunchErrors: AudienceCohortLaunchError[],
            blastRadius: BlastRadiusApi | null,
            channel: BroadcastChannel,
            push: BroadcastPushValue,
            templatingErrors: Partial<Record<'body' | 'message' | 'preheader' | 'subject' | 'title' | 'to', string>>,
            rateLimitErrors: {
                review: string | null
                schedule: string | null
            }
        ) => Record<BroadcastWizardStep, string[]>
        stepValidationErrors: (
            stepValidationErrorsWithoutTest: Record<BroadcastWizardStep, string[]>,
            abTest: BroadcastABTest | null,
            abTestTemplatingErrors: Partial<
                Record<'body' | 'message' | 'preheader' | 'subject' | 'title' | 'to', string>
            >,
            goalEnabled: boolean,
            broadcast: HogFlowApi | null,
            scheduleMode: BroadcastScheduleMode,
            recurringRepeating: boolean
        ) => Record<BroadcastWizardStep, string[]>
        currentStepHasErrors: (
            stepValidationErrors: Record<BroadcastWizardStep, string[]>,
            currentStep: BroadcastWizardStep
        ) => boolean
        firstInvalidStep: (stepValidationErrors: Record<BroadcastWizardStep, string[]>) => BroadcastWizardStep | null
        scheduleSummary: (
            scheduleMode: BroadcastScheduleMode,
            sendAt: string | null,
            scheduleState: ScheduleState,
            recurringStartsAt: string | null,
            recurringRepeating: boolean,
            effectiveTimezone: string
        ) => string
        rateLimitedSendDuration: (
            emailRateLimit: HogFlowEmailSendingRateLimitApi | null,
            blastRadius: BlastRadiusApi | null,
            channel: BroadcastChannel
        ) => string
        breadcrumbs: (name: string) => Breadcrumb[]
        todayRecent: (arg: BroadcastWizardLogicProps['id'], broadcast: HogFlowApi | null) => TodayAutomateRecent | null
    }
}

export type broadcastWizardLogicType = MakeLogicType<
    broadcastWizardLogicValues,
    broadcastWizardLogicActions,
    BroadcastWizardLogicProps,
    broadcastWizardLogicMeta
>

export const broadcastWizardLogic = kea<broadcastWizardLogicType>([
    path(['products', 'workflows', 'frontend', 'Broadcasts', 'broadcastWizardLogic']),
    props({} as BroadcastWizardLogicProps),
    key((props) => props.id),

    connect(() => ({
        values: [
            projectLogic,
            ['currentProjectId'],
            teamLogic,
            ['currentTeam'],
            integrationsLogic,
            ['integrations', 'integrationsLoading'],
        ],
        actions: [resourceEditedLogic, ['resourceEdited']],
    })),

    actions({
        setStep: (step: BroadcastWizardStep) => ({ step }),
        editEmailContent: true,
        landOnStep: (step: BroadcastWizardStep) => ({ step }),
        landOnPrefilledStep: true,
        stayOnRecipients: true,
        nextStep: true,
        prevStep: true,
        continueStep: true,
        reportReviewVisit: true,
        setName: (name: string) => ({ name }),
        prefillFromLink: (prefill: BroadcastPrefill) => ({ prefill }),
        saveName: true,
        setAudienceProperties: (properties: AnyPropertyFilter[]) => ({ properties }),
        setAudienceCohortLaunchErrors: (errors: AudienceCohortLaunchError[]) => ({ errors }),
        loadBlastRadius: true,
        setBlastRadiusError: (error: string | null) => ({ error }),
        rejectLinkAudience: true,
        sendToEveryoneAfterRejectedLink: true,
        setGoalEnabled: (enabled: boolean) => ({ enabled }),
        setConversion: (conversion: HogFlowConversionApi) => ({ conversion }),
        setEmailRateLimit: (emailRateLimit: HogFlowEmailSendingRateLimitApi | null) => ({ emailRateLimit }),
        applySuggestedRateLimit: true,
        setEmailSettings: (settings: Partial<BroadcastEmailSettings>) => ({ settings }),
        seedTeamUtmDefaults: (
            settings: Pick<BroadcastEmailSettings, 'utmTagsEnabled' | 'utmParams' | 'utmParamsFromDefault'>
        ) => ({ settings }),
        setEmail: (email: BroadcastEmailValue) => ({ email }),
        setABTest: (abTest: BroadcastABTest | null) => ({ abTest }),
        setEditingVariant: (variant: BroadcastEditingVariant) => ({ variant }),
        setChannel: (channel: BroadcastChannel) => ({ channel }),
        requestChannel: (channel: BroadcastChannel) => ({ channel }),
        setSavingForEmailEditor: (saving: boolean) => ({ saving }),
        setPush: (push: BroadcastPushValue) => ({ push }),
        brandApplied: (content: Pick<BroadcastEmailValue, 'html' | 'design'>) => ({ content }),
        applyAiEmailDraft: (draft: MessageDraft) => ({ draft }),
        applyDefaultSender: true,
        defaultSenderApplied: (integrationId: number) => ({ integrationId }),
        setScheduleMode: (mode: BroadcastScheduleMode) => ({ mode }),
        setSendAt: (sendAt: string | null) => ({ sendAt }),
        setSendAtFromPicker: (pickerDate: string | null) => ({ pickerDate }),
        setScheduleState: (state: ScheduleState, source: 'picker' | 'natural_language' = 'picker') => ({
            state,
            source,
        }),
        setRecurringStartsAt: (startsAt: string | null) => ({ startsAt }),
        setRecurringStartsAtFromPicker: (pickerDate: string | null) => ({ pickerDate }),
        setScheduleTimezone: (timezone: string, previousTimezone?: string) => ({ timezone, previousTimezone }),
        setRecurringRepeating: (repeating: boolean) => ({ repeating }),
        hydrateFromBroadcast: (broadcast: HogFlowApi) => ({ broadcast }),
        saveBroadcastFinished: (broadcast: HogFlowApi | null) => ({ broadcast }),
        ensureDraft: true,
        showSavedDraftUrl: true,
        draftAutosaved: (broadcast: HogFlowApi) => ({ broadcast }),
        applyExternalEdit: (broadcast: HogFlowApi, base: HogFlowApi | null) => ({ broadcast, base }),
        replayDeferredEdit: true,
        loadExternalEdit: true,
        expandRun: (runId: string) => ({ runId }),
        collapseRun: (runId: string) => ({ runId }),
        setExpandedRunOverride: (runIds: string[]) => ({ runIds }),
        setSummaryTab: (tab: BroadcastSummaryTab) => ({ tab }),
        setTags: (tags: string[]) => ({ tags }),
        launchBroadcast: true,
        launchBroadcastFinished: true,
        moveToDraft: true,
        moveToDraftFinished: true,
        duplicateBroadcast: true,
        archiveBroadcast: true,
        openInWorkflowEditor: true,
        openInWorkflowEditorConfirmed: true,
        restoreBroadcast: true,
        deleteBroadcast: true,
        duplicateBroadcastFinished: true,
    }),

    loaders(({ actions, props, values, cache }) => ({
        broadcast: [
            null as HogFlowApi | null,
            {
                loadBroadcast: async () => {
                    if (props.id === 'new' || !values.currentProjectId) {
                        return values.broadcast
                    }
                    return await hogFlowsRetrieve(String(values.currentProjectId), props.id)
                },
            },
        ],
        blastRadius: [
            null as BlastRadiusApi | null,
            {
                loadBlastRadius: async (_, breakpoint) => {
                    if (!values.currentProjectId) {
                        return null
                    }
                    try {
                        return await hogFlowsUserBlastRadiusCreate(
                            String(values.currentProjectId),
                            audiencePreviewRequest(values.audienceProperties, values.channel, values.broadcast)
                        )
                    } catch (error) {
                        if (!isRejectedAudience(error)) {
                            throw error
                        }
                        breakpoint()
                        actions.setBlastRadiusError(error.detail)
                        return null
                    }
                },
            },
        ],
        channelReachCounts: [
            null as BroadcastChannelReachCounts | null,
            {
                loadChannelReach: async (_, breakpoint) => {
                    await breakpoint(500)
                    // Never for an unfiltered audience, where both counts would scan every person in the project.
                    if (!values.currentProjectId || values.audienceProperties.length === 0) {
                        return null
                    }
                    const projectId = String(values.currentProjectId)
                    const reachableFilter: AnyPropertyFilter =
                        values.channel === 'push'
                            ? ({ type: PropertyFilterType.HogQL, key: PUSH_SUBSCRIBED_HOGQL } as AnyPropertyFilter)
                            : {
                                  key: values.recipientEmailProperty ?? 'email',
                                  type: PropertyFilterType.Person,
                                  operator: PropertyOperator.IsSet,
                              }
                    const channel = values.channel
                    // The push audience size is the blast radius count already, so only email asks for its total.
                    const countRequests =
                        channel === 'push'
                            ? [[...values.audienceProperties, reachableFilter]]
                            : [[...values.audienceProperties, reachableFilter], values.audienceProperties]
                    try {
                        const [reachable, all] = await Promise.all(
                            countRequests.map((properties) =>
                                hogFlowsUserBlastRadiusCreate(projectId, {
                                    filters: previewFilters(properties, values.broadcast),
                                    sends_email: false,
                                })
                            )
                        )
                        breakpoint()
                        return { channel, reachable: reachable.affected, total: all?.affected ?? null }
                    } catch {
                        breakpoint()
                        // Only an estimate, so a failed count drops the line rather than blocking anything.
                        return null
                    }
                },
            },
        ],
        recipientsWithoutEmail: [
            null as number | null,
            {
                loadRecipientsWithoutEmail: async (_, breakpoint) => {
                    await breakpoint(300)
                    const key = values.recipientEmailProperty
                    cache.checkedRecipientEmailProperty = key
                    // Checked only right before launch, and never for an unfiltered audience: its size is a
                    // cached total, and this count would be a scan of every person in the project.
                    if (
                        !values.currentProjectId ||
                        !key ||
                        values.currentStep !== 'review' ||
                        values.audienceProperties.length === 0
                    ) {
                        return null
                    }
                    try {
                        const missing = await hogFlowsUserBlastRadiusCreate(String(values.currentProjectId), {
                            filters: previewFilters(
                                [
                                    ...values.audienceProperties,
                                    { key, type: PropertyFilterType.Person, operator: PropertyOperator.IsNotSet },
                                ],
                                values.broadcast
                            ),
                        })
                        breakpoint()
                        return missing.affected
                    } catch {
                        breakpoint()
                        // A failed check must not block the send; it only drops the warning.
                        return null
                    }
                },
            },
        ],
        emailBrand: [
            null as EmailBrand | null,
            {
                loadEmailBrand: async () => {
                    if (!values.currentProjectId) {
                        return null
                    }
                    return await loadEmailBrand(String(values.currentProjectId), values.email)
                },
            },
        ],
        aiEmailDraft: [
            null as AiEmailDraftResult | null,
            {
                loadAiEmailDraft: async (request: EmailDraftRequestApi) =>
                    await requestAiEmailDraft(String(values.currentProjectId), request),
            },
        ],
        batchJobs: [
            [] as HogFlowBatchJobApi[],
            {
                loadBatchJobs: async () => {
                    if (!values.broadcastId || !values.currentProjectId) {
                        return []
                    }
                    return await hogFlowsBatchJobsList(String(values.currentProjectId), values.broadcastId)
                },
            },
        ],
    })),

    reducers(({ props }) => ({
        blastRadius: {
            // A stale result would keep a realtime cohort's restrictions on an audience that no longer has one.
            loadBlastRadiusFailure: () => null,
        },
        blastRadiusError: [
            null as string | null,
            {
                loadBlastRadius: () => null,
                setBlastRadiusError: (_, { error }) => error,
            },
        ],
        broadcast: {
            saveBroadcastFinished: (state: HogFlowApi | null, { broadcast }: { broadcast: HogFlowApi | null }) =>
                broadcast ?? state,
            draftAutosaved: (_, { broadcast }) => broadcast,
            applyExternalEdit: (_, { broadcast }) => broadcast,
        },
        // Null until the sender expands or collapses a run; until then the latest run shows open.
        summaryTab: [
            'overview' as BroadcastSummaryTab,
            {
                setSummaryTab: (_, { tab }) => tab,
            },
        ],
        expandedRunOverride: [
            null as string[] | null,
            {
                setExpandedRunOverride: (_, { runIds }) => runIds,
            },
        ],
        currentStep: [
            'recipients' as BroadcastWizardStep,
            {
                setStep: (_, { step }) => step,
                landOnStep: (_, { step }) => step,
                nextStep: (state) => {
                    const index = BROADCAST_WIZARD_STEPS.indexOf(state)
                    return BROADCAST_WIZARD_STEPS[Math.min(index + 1, BROADCAST_WIZARD_STEPS.length - 1)]
                },
                prevStep: (state) => {
                    const index = BROADCAST_WIZARD_STEPS.indexOf(state)
                    return BROADCAST_WIZARD_STEPS[Math.max(index - 1, 0)]
                },
            },
        ],
        name: [
            DEFAULT_BROADCAST_NAME as string,
            {
                setName: (_, { name }) => name,
                prefillFromLink: (state, { prefill }) => prefill.name || state,
                hydrateFromBroadcast: (state, { broadcast }) => broadcast.name || state,
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, (b) => b.name) ? broadcast.name || state : state,
            },
        ],
        aiEmailDraftApplied: [
            false,
            {
                applyAiEmailDraft: () => true,
            },
        ],
        // Kept for the launch event, so a launch counts toward the product it started from.
        // Set when a link's audience couldn't be used. While the audience is empty, sending to everyone needs an explicit choice.
        linkAudienceRejected: [
            false,
            {
                rejectLinkAudience: () => true,
                sendToEveryoneAfterRejectedLink: () => false,
            },
        ],
        entrySource: [
            null as string | null,
            {
                prefillFromLink: (_, { prefill }) => prefill.source ?? null,
            },
        ],
        entryAttemptId: [
            null as string | null,
            {
                prefillFromLink: (_, { prefill }) => prefill.attemptId ?? null,
            },
        ],
        sourceRecord: [
            null as string | null,
            {
                prefillFromLink: (_, { prefill }) => prefill.sourceRecord ?? null,
            },
        ],
        audienceCohortLaunchErrors: [
            [] as AudienceCohortLaunchError[],
            {
                setAudienceCohortLaunchErrors: (_, { errors }) => errors,
            },
        ],
        audienceProperties: [
            [] as AnyPropertyFilter[],
            {
                setAudienceProperties: (_, { properties }) => properties,
                prefillFromLink: (_, { prefill }) => prefill.properties,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const trigger = findAction(broadcast, 'trigger')
                    return (trigger?.config?.filters?.properties as AnyPropertyFilter[]) ?? state
                },
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, readAudience) ? (readAudience(broadcast) ?? state) : state,
            },
        ],
        goalEnabled: [
            false,
            {
                setGoalEnabled: (_, { enabled }) => enabled,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const conversion = broadcast.conversion
                    if (!conversion) {
                        return state
                    }
                    return (conversion.events?.length ?? 0) > 0 || (conversion.filters?.length ?? 0) > 0
                },
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, (b) => b.conversion)
                        ? (broadcast.conversion?.events?.length ?? 0) > 0 ||
                          (broadcast.conversion?.filters?.length ?? 0) > 0
                        : state,
            },
        ],
        conversion: [
            DEFAULT_BROADCAST_CONVERSION,
            {
                setConversion: (_, { conversion }) => conversion,
                hydrateFromBroadcast: (state, { broadcast }) =>
                    broadcast.conversion ? { ...DEFAULT_BROADCAST_CONVERSION, ...broadcast.conversion } : state,
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, (b) => b.conversion) && broadcast.conversion
                        ? { ...DEFAULT_BROADCAST_CONVERSION, ...broadcast.conversion }
                        : state,
            },
        ],
        tags: [
            [] as string[],
            {
                setTags: (_, { tags }) => tags,
                hydrateFromBroadcast: (state, { broadcast }) => (broadcast.tags ? [...broadcast.tags] : state),
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, (b) => b.tags) ? [...(broadcast.tags ?? [])] : state,
            },
        ],
        emailRateLimit: [
            null as HogFlowEmailSendingRateLimitApi | null,
            {
                setEmailRateLimit: (_, { emailRateLimit }) => emailRateLimit,
                hydrateFromBroadcast: (state, { broadcast }) => broadcast.email_sending_rate_limit ?? state,
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, (b) => b.email_sending_rate_limit)
                        ? (broadcast.email_sending_rate_limit ?? null)
                        : state,
            },
        ],
        emailSettings: [
            DEFAULT_BROADCAST_EMAIL_SETTINGS,
            {
                setEmailSettings: (state, { settings }) => ({ ...state, ...settings }),
                // Not setEmailSettings: that one autosaves, and opening /broadcasts/new must not create a draft.
                seedTeamUtmDefaults: (state, { settings }) => ({ ...state, ...settings }),
                hydrateFromBroadcast: (state, { broadcast }) => readEmailSettings(broadcast) ?? state,
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, readEmailSettings)
                        ? (readEmailSettings(broadcast) ?? state)
                        : state,
            },
        ],
        email: [
            DEFAULT_BROADCAST_EMAIL,
            {
                setEmail: (_, { email }) => email,
                setChannel: (state, { channel }) =>
                    channel === 'email' ? state : { ...DEFAULT_BROADCAST_EMAIL, from: state.from },
                brandApplied: (state, { content }) => ({ ...state, ...content }),
                prefillFromLink: (state, { prefill }) =>
                    prefill.email ? { ...state, ...messageDraftEmail(prefill.email) } : state,
                applyAiEmailDraft: (state, { draft }) => ({ ...state, ...messageDraftEmail(draft) }),
                defaultSenderApplied: (state, { integrationId }) =>
                    state.from?.integrationId ? state : { ...state, from: { ...state.from, integrationId } },
                applyExternalEdit: (state, { broadcast }) => {
                    const value = findAction(broadcast, 'function_email')?.config?.inputs?.email?.value
                    return value ? { ...DEFAULT_BROADCAST_EMAIL, ...value } : state
                },
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const emailAction = findAction(broadcast, 'function_email')
                    const value = emailAction?.config?.inputs?.email?.value
                    return value ? { ...DEFAULT_BROADCAST_EMAIL, ...value } : state
                },
            },
        ],
        abTest: [
            null as BroadcastABTest | null,
            {
                setABTest: (_, { abTest }) => abTest,
                // Only an email broadcast can test variants.
                setChannel: (state, { channel }) => (channel === 'email' ? state : null),
                hydrateFromBroadcast: (_, { broadcast }) => readABTest(broadcast),
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, readABTest) ? readABTest(broadcast) : state,
            },
        ],
        editingVariant: [
            'a' as BroadcastEditingVariant,
            {
                setEditingVariant: (_, { variant }) => variant,
                setABTest: (state, { abTest }) => (abTest ? state : 'a'),
            },
        ],
        channel: [
            'email' as BroadcastChannel,
            {
                setChannel: (_, { channel }) => channel,
                hydrateFromBroadcast: (_, { broadcast }) => readChannel(broadcast),
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, readChannel) ? readChannel(broadcast) : state,
            },
        ],
        push: [
            DEFAULT_BROADCAST_PUSH,
            {
                setPush: (_, { push }) => push,
                // Switching away drops the content, as the switch dialog says. The chosen apps stay.
                setChannel: (state, { channel }) =>
                    channel === 'push' ? state : { ...DEFAULT_BROADCAST_PUSH, channels: state.channels },
                hydrateFromBroadcast: (state, { broadcast }) => readPush(broadcast) ?? state,
                applyExternalEdit: (state, { broadcast, base }) =>
                    changedElsewhere(broadcast, base, readPush) ? (readPush(broadcast) ?? state) : state,
            },
        ],
        scheduleMode: [
            'now' as BroadcastScheduleMode,
            {
                setScheduleMode: (_, { mode }) => mode,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const schedule = broadcast.schedules?.[0]
                    if (!schedule) {
                        return state
                    }
                    return isOneTimeSchedule(schedule.rrule) ? 'later' : 'recurring'
                },
            },
        ],
        sendAt: [
            null as string | null,
            {
                setSendAt: (_, { sendAt }) => sendAt,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const schedule = broadcast.schedules?.[0]
                    return schedule && isOneTimeSchedule(schedule.rrule) ? schedule.starts_at : state
                },
            },
        ],
        scheduleState: [
            DEFAULT_STATE,
            {
                setScheduleState: (_, { state }) => state,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const schedule = broadcast.schedules?.[0]
                    return schedule && !isOneTimeSchedule(schedule.rrule) ? parseRRuleToState(schedule.rrule) : state
                },
            },
        ],
        recurringStartsAt: [
            null as string | null,
            {
                setRecurringStartsAt: (_, { startsAt }) => startsAt,
                hydrateFromBroadcast: (state, { broadcast }) => {
                    const schedule = broadcast.schedules?.[0]
                    return schedule && !isOneTimeSchedule(schedule.rrule) ? schedule.starts_at : state
                },
            },
        ],
        recurringRepeating: [
            true,
            {
                setRecurringRepeating: (_, { repeating }) => repeating,
            },
        ],
        scheduleTimezone: [
            null as string | null,
            {
                setScheduleTimezone: (_, { timezone }) => timezone,
                hydrateFromBroadcast: (state, { broadcast }) => broadcast.schedules?.[0]?.timezone ?? state,
            },
        ],
        saving: [
            false,
            {
                continueStep: () => true,
                openInWorkflowEditorConfirmed: () => true,
                saveBroadcastFinished: () => false,
            },
        ],
        launching: [
            false,
            {
                launchBroadcast: () => true,
                launchBroadcastFinished: () => false,
            },
        ],
        savingForEmailEditor: [
            false,
            {
                setSavingForEmailEditor: (_, { saving }) => saving,
            },
        ],
        hasLoadedBatchJobs: [
            // A broadcast this wizard creates has no runs to load.
            props.id === 'new',
            {
                loadBatchJobs: () => false,
                loadBatchJobsSuccess: () => true,
            },
        ],
        batchJobsFailed: [
            false,
            {
                loadBatchJobs: () => false,
                loadBatchJobsSuccess: () => false,
                loadBatchJobsFailure: () => true,
            },
        ],
        movingToDraft: [
            false,
            {
                moveToDraft: () => true,
                moveToDraftFinished: () => false,
            },
        ],
        duplicating: [
            false,
            {
                duplicateBroadcast: () => true,
                duplicateBroadcastFinished: () => false,
            },
        ],
        // Set once the initial load of an existing draft has hydrated the reducers, so the wizard can
        // resume at the first incomplete step exactly once.
        hasHydrated: [
            props.id !== 'new' ? false : true,
            {
                hydrateFromBroadcast: () => true,
            },
        ],
    })),

    selectors({
        // Read from the saved email step: the API sets it, and those sends never connect clicks to sessions.
        emailStepSensitive: [
            (s) => [s.broadcast],
            (broadcast: HogFlowApi | null): boolean =>
                !!broadcast && findAction(broadcast, 'function_email')?.config?.sensitive === true,
        ],
        channelReach: [
            (s) => [s.channelReachCounts, s.blastRadius],
            (
                counts: BroadcastChannelReachCounts | null,
                blastRadius: BlastRadiusApi | null
            ): BroadcastChannelReach | null => {
                const total = counts?.total ?? blastRadius?.affected
                return counts && total != null ? { ...counts, total } : null
            },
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
        // The saved broadcast overlaid with the editor's unsaved state, in the shape the AI assistant reads.
        broadcastAsWorkflow: [
            (s) => [
                s.broadcast,
                s.name,
                s.audienceProperties,
                s.goalEnabled,
                s.conversion,
                s.email,
                s.emailRateLimit,
                s.emailSettings,
                s.channel,
                s.push,
            ],
            (
                broadcast: HogFlowApi | null,
                name: string,
                audienceProperties: AnyPropertyFilter[],
                goalEnabled: boolean,
                conversion: HogFlowConversionApi,
                email: BroadcastEmailValue,
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null,
                emailSettings: BroadcastEmailSettings,
                channel: BroadcastChannel,
                push: BroadcastPushValue
            ): HogFlowApi | null =>
                broadcast
                    ? ({
                          ...broadcast,
                          ...buildBroadcastPayload({
                              name,
                              audienceProperties,
                              goalEnabled,
                              conversion,
                              email,
                              emailRateLimit,
                              emailSettings,
                              channel,
                              push,
                              // A workflow shaped like a broadcast keeps its own step ids in the agent's view.
                              broadcast,
                          }),
                          status: broadcast.status,
                      } as HogFlowApi)
                    : null,
        ],
        broadcastId: [
            (s, p) => [s.broadcast, p.id],
            (broadcast: HogFlowApi | null, id: string): string | null => broadcast?.id ?? (id !== 'new' ? id : null),
        ],
        // The latest run is what a sender opens a sent broadcast to read, so it starts expanded.
        expandedRunIds: [
            (s) => [s.expandedRunOverride, s.batchJobs],
            (override: string[] | null, batchJobs: HogFlowBatchJobApi[]): string[] =>
                override ?? (batchJobs[0]?.id ? [batchJobs[0].id] : []),
        ],
        canMoveToDraft: [
            (s) => [s.broadcast, s.batchJobs, s.hasLoadedBatchJobs],
            (broadcast: HogFlowApi | null, batchJobs: HogFlowBatchJobApi[], hasLoadedBatchJobs: boolean): boolean =>
                canMoveToDraft(broadcast as StoppableBroadcast | null, hasLoadedBatchJobs ? batchJobs : null),
        ],
        canEditContent: [
            (s) => [s.broadcast],
            (broadcast: HogFlowApi | null): boolean =>
                !!broadcast && canEditInWizard(broadcast.actions as any, broadcast.edges as any),
        ],
        summaryStatus: [
            (s) => [s.broadcast, s.batchJobs, s.hasLoadedBatchJobs],
            (
                broadcast: HogFlowApi | null,
                batchJobs: HogFlowBatchJobApi[],
                hasLoadedBatchJobs: boolean
            ): BroadcastStatus =>
                broadcast
                    ? getBroadcastStatus(
                          broadcast,
                          hasLoadedBatchJobs
                              ? {
                                    latestBatchJob: batchJobs[0] ?? null,
                                    totals: null,
                                    hasPendingSchedule: !!broadcast.schedules?.some(
                                        (schedule) => schedule.status === 'active'
                                    ),
                                }
                              : undefined
                      )
                    : 'unknown',
        ],
        isReadOnly: [
            (s) => [s.broadcast],
            (broadcast: HogFlowApi | null): boolean => !!broadcast && broadcast.status !== 'draft',
        ],
        effectiveTimezone: [
            (s) => [s.scheduleTimezone, s.currentTeam],
            (scheduleTimezone: string | null, currentTeam: TeamPublicType | TeamType | null): string =>
                scheduleTimezone ?? currentTeam?.timezone ?? dayjs.tz.guess(),
        ],
        recipientEmailProperty: [
            (s) => [s.email, s.channel],
            (email: BroadcastEmailValue, channel: BroadcastChannel): string | null =>
                channel === 'email' ? recipientEmailProperty(email.to?.email) : null,
        ],
        hasPushChannels: [
            (s) => [s.integrations],
            (integrations: IntegrationType[] | null): boolean =>
                !!integrations?.some((integration) => PUSH_INTEGRATION_KINDS.includes(integration.kind)),
        ],
        pushUnavailableReason: [
            (s) => [s.hasPushChannels, s.integrations, s.integrationsLoading],
            (hasPushChannels: boolean, integrations: IntegrationType[] | null, integrationsLoading: boolean) =>
                hasPushChannels || integrationsLoading
                    ? null
                    : integrations === null
                      ? PUSH_CHANNELS_LOAD_FAILED_REASON
                      : NO_PUSH_CHANNELS_REASON,
        ],
        missingRecipientEmail: [
            (s) => [s.recipientEmailProperty, s.recipientsWithoutEmail, s.blastRadius],
            (
                property: string | null,
                missing: number | null,
                blastRadius: BlastRadiusApi | null
            ): MissingRecipientEmailBannerProps | null =>
                property && missing ? { property, missing, audienceSize: blastRadius?.affected } : null,
        ],
        selectedSender: [
            (s) => [s.email, s.integrations],
            (email: BroadcastEmailValue, integrations: IntegrationType[] | null): IntegrationType | null =>
                integrations?.find(
                    (integration) => integration.kind === 'email' && integration.id === email.from?.integrationId
                ) ?? null,
        ],
        templatingErrors: [
            (s) => [s.channel, s.email, s.push, s.broadcast],
            (
                channel: BroadcastChannel,
                email: BroadcastEmailValue,
                push: BroadcastPushValue,
                broadcast: HogFlowApi | null
            ): BroadcastTemplatingErrors => getBroadcastTemplatingErrors(channel, email, push, broadcast),
        ],
        abTestTemplatingErrors: [
            (s) => [s.abTest, s.push, s.broadcast],
            (
                abTest: BroadcastABTest | null,
                push: BroadcastPushValue,
                broadcast: HogFlowApi | null
            ): BroadcastTemplatingErrors =>
                abTest ? getBroadcastTemplatingErrors('email', abTest.email, push, broadcast) : {},
        ],
        audienceLimit: [
            (s) => [s.blastRadius, s.channel, s.emailRateLimit],
            (
                blastRadius: BlastRadiusApi | null,
                channel: BroadcastChannel,
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null
            ): number | null =>
                blastRadius
                    ? audienceLimitWithRateLimit(blastRadius, channel === 'email' ? emailRateLimit : null)
                    : null,
        ],
        rateLimitNeeded: [
            (s) => [s.blastRadius, s.channel, s.emailRateLimit],
            (
                blastRadius: BlastRadiusApi | null,
                channel: BroadcastChannel,
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null
            ): RateLimitNeeded | null =>
                channel === 'email' ? rateLimitNeededForAudience(blastRadius, emailRateLimit) : null,
        ],
        rateLimitMessage: [
            (s) => [s.rateLimitNeeded, s.emailRateLimit],
            (
                rateLimitNeeded: RateLimitNeeded | null,
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null
            ): string | null => (rateLimitNeeded ? rateLimitNeededMessage(rateLimitNeeded, emailRateLimit) : null),
        ],
        rateLimitErrors: [
            (s) => [s.rateLimitMessage, s.emailRateLimit],
            (
                rateLimitMessage: string | null,
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null
            ): { schedule: string | null; review: string | null } => ({
                // A rate limit that is set and still can't reach everyone is the schedule step's to fix. With no
                // rate limit at all the schedule step only suggests one, and launch is what waits for it.
                schedule: emailRateLimit ? rateLimitMessage : null,
                review: rateLimitMessage,
            }),
        ],
        stepValidationErrorsWithoutTest: [
            (s) => [
                s.goalEnabled,
                s.conversion,
                s.email,
                s.scheduleMode,
                s.sendAt,
                s.recurringStartsAt,
                s.integrations,
                s.integrationsLoading,
                s.linkAudienceRejected,
                s.audienceProperties,
                s.audienceCohortLaunchErrors,
                s.blastRadius,
                s.channel,
                s.push,
                s.templatingErrors,
                s.rateLimitErrors,
            ],
            (
                goalEnabled: boolean,
                conversion: HogFlowConversionApi,
                email: BroadcastEmailValue,
                scheduleMode: BroadcastScheduleMode,
                sendAt: string | null,
                recurringStartsAt: string | null,
                integrations: IntegrationType[] | null,
                integrationsLoading: boolean,
                linkAudienceRejected: boolean,
                audienceProperties: AnyPropertyFilter[],
                audienceCohortLaunchErrors: AudienceCohortLaunchError[],
                blastRadius: BlastRadiusApi | null,
                channel: BroadcastChannel,
                push: BroadcastPushValue,
                templatingErrors: BroadcastTemplatingErrors,
                rateLimitErrors: { schedule: string | null; review: string | null }
            ): Record<BroadcastWizardStep, string[]> => {
                const errors: Record<BroadcastWizardStep, string[]> = {
                    recipients: [],
                    goal: [],
                    content: [],
                    schedule: [],
                    review: [],
                }

                if (linkAudienceRejected && audienceProperties.length === 0) {
                    errors.recipients.push('Choose who gets this email')
                }

                if (goalEnabled) {
                    const hasEventGoal = (conversion.events?.[0]?.filters?.events?.length ?? 0) > 0
                    const hasPropertyGoal = (conversion.filters?.length ?? 0) > 0
                    if (!hasEventGoal && !hasPropertyGoal) {
                        errors.goal.push('Add a conversion event or property, or choose no goal')
                    }
                }

                if (channel === 'push') {
                    if (push.channels.length === 0) {
                        errors.content.push('Choose a push channel')
                    } else if (
                        integrations &&
                        push.channels.some((id) => !integrations.some((integration) => integration.id === id))
                    ) {
                        errors.content.push(DELETED_PUSH_CHANNEL_ERROR)
                    }
                    if (!push.title.trim()) {
                        errors.content.push('Add a notification title')
                    }
                } else {
                    if (!email.from?.integrationId) {
                        errors.content.push('Choose an email sender')
                    } else if (integrations && getMissingSenderIds(email.from, integrations).length > 0) {
                        // Shown on the content step, where the sender is picked, rather than first at launch.
                        errors.content.push(DELETED_SENDER_ERROR)
                    }
                    if (!email.subject) {
                        errors.content.push('Add a subject line')
                    }
                    if (!email.html && !email.text && !email.design) {
                        errors.content.push('Add email content')
                    }
                }
                errors.content.push(...Object.values(templatingErrors).filter((error): error is string => !!error))

                if (scheduleMode === 'later') {
                    if (!sendAt) {
                        errors.schedule.push('Pick a send date and time')
                    } else if (dayjs(sendAt).isBefore(dayjs())) {
                        errors.schedule.push('The send time must be in the future')
                    }
                }
                if (scheduleMode === 'recurring' && !recurringStartsAt) {
                    errors.schedule.push('Pick a start date and time')
                }
                if (rateLimitErrors.schedule) {
                    errors.schedule.push(rateLimitErrors.schedule)
                }

                errors.review = [...errors.recipients, ...errors.goal, ...errors.content, ...errors.schedule]
                const senderError =
                    channel === 'email' ? getSenderLaunchError(email.from, integrations, integrationsLoading) : null
                if (senderError && !errors.review.includes(senderError)) {
                    errors.review.push(senderError)
                }
                if (rateLimitErrors.review && !errors.review.includes(rateLimitErrors.review)) {
                    errors.review.push(rateLimitErrors.review)
                }
                // Only launch waits for a list to match. Editing the other steps can go on meanwhile.
                errors.review.push(
                    ...blockingCohortLaunchErrors(audienceCohortLaunchErrors, blastRadius?.realtime_cohort?.id)
                )

                return errors
            },
        ],
        stepValidationErrors: [
            (s) => [
                s.stepValidationErrorsWithoutTest,
                s.abTest,
                s.abTestTemplatingErrors,
                s.goalEnabled,
                s.broadcast,
                s.scheduleMode,
                s.recurringRepeating,
            ],
            (
                errors: Record<BroadcastWizardStep, string[]>,
                abTest: BroadcastABTest | null,
                abTestTemplatingErrors: BroadcastTemplatingErrors,
                goalEnabled: boolean,
                broadcast: HogFlowApi | null,
                scheduleMode: BroadcastScheduleMode,
                recurringRepeating: boolean
            ): Record<BroadcastWizardStep, string[]> => {
                if (!abTest) {
                    return errors
                }
                const savedGoal = hasABTestGoal(broadcast ? findAction(broadcast, 'ab_test')?.config?.goal : undefined)
                const content = [
                    !abTest.email.subject && 'Add a subject line to variant B',
                    !abTest.email.html && !abTest.email.text && !abTest.email.design && 'Add content to variant B',
                    ...Object.values(abTestTemplatingErrors),
                    abTest.metric === 'conversion' &&
                        !goalEnabled &&
                        !savedGoal &&
                        'Add a goal to judge the test on, or judge it on link clicks',
                ].filter((error): error is string => !!error)
                const schedule =
                    scheduleMode === 'recurring' && recurringRepeating
                        ? ['A broadcast with an A/B test can only send once']
                        : []
                return {
                    ...errors,
                    content: [...errors.content, ...content],
                    schedule: [...errors.schedule, ...schedule],
                    review: [...errors.review, ...content, ...schedule],
                }
            },
        ],
        currentStepHasErrors: [
            (s) => [s.stepValidationErrors, s.currentStep],
            (errors: Record<BroadcastWizardStep, string[]>, currentStep: BroadcastWizardStep): boolean =>
                errors[currentStep].length > 0,
        ],
        firstInvalidStep: [
            (s) => [s.stepValidationErrors],
            (errors: Record<BroadcastWizardStep, string[]>): BroadcastWizardStep | null =>
                BROADCAST_WIZARD_STEPS.find((step) => step !== 'review' && errors[step].length > 0) ?? null,
        ],
        scheduleSummary: [
            (s) => [
                s.scheduleMode,
                s.sendAt,
                s.scheduleState,
                s.recurringStartsAt,
                s.recurringRepeating,
                s.effectiveTimezone,
            ],
            (
                scheduleMode: BroadcastScheduleMode,
                sendAt: string | null,
                scheduleState: ScheduleState,
                recurringStartsAt: string | null,
                recurringRepeating: boolean,
                effectiveTimezone: string
            ): string => {
                if (scheduleMode === 'now') {
                    return 'Sends immediately'
                }
                if (scheduleMode === 'later') {
                    return sendAt
                        ? `Sends once on ${dayjs(sendAt).tz(effectiveTimezone).format('MMMM D, YYYY h:mm A')} (${effectiveTimezone})`
                        : 'No send time set'
                }
                if (!recurringStartsAt) {
                    return 'No start time set'
                }
                if (!recurringRepeating) {
                    return `Sends once on ${dayjs(recurringStartsAt).tz(effectiveTimezone).format('MMMM D, YYYY h:mm A')} (${effectiveTimezone})`
                }
                return buildSummary(scheduleState, recurringStartsAt, effectiveTimezone)
            },
        ],
        rateLimitedSendDuration: [
            (s) => [s.emailRateLimit, s.blastRadius, s.channel],
            (
                emailRateLimit: HogFlowEmailSendingRateLimitApi | null,
                blastRadius: BlastRadiusApi | null,
                channel: BroadcastChannel
            ): string => {
                return channel === 'email' ? remainingSendDuration(blastRadius?.affected ?? null, emailRateLimit) : ''
            },
        ],
        breadcrumbs: [
            (s) => [s.name],
            (name: string): Breadcrumb[] => [
                {
                    key: Scene.Broadcasts,
                    name: 'Broadcasts',
                    path: urls.broadcasts(),
                    iconType: 'broadcasts',
                },
                {
                    key: [Scene.Broadcast, name],
                    name,
                    iconType: 'broadcasts',
                },
            ],
        ],
        [TODAY_RECENT_KEY]: [
            (s) => [(_, props) => props.id as BroadcastWizardLogicProps['id'], s.broadcast],
            (id: BroadcastWizardLogicProps['id'], broadcast: HogFlowApi | null): TodayAutomateRecent | null =>
                id !== 'new' && broadcast?.id === id && opensAsBroadcast(broadcast)
                    ? { type: 'broadcast', name: broadcast.name || 'Broadcast', href: urls.broadcast(id) }
                    : null,
        ],
    }),

    listeners(({ actions, values, props, cache }) => ({
        loadBlastRadiusSuccess: ({ blastRadius }) => {
            // A realtime cohort has to be the only condition, so picking one replaces the others.
            const mixed = blastRadius?.realtime_cohort_with_other_conditions
            const onlyCohort = mixed ? keepOnlyRealtimeCohort(values.audienceProperties, mixed.id) : null
            if (onlyCohort) {
                actions.setAudienceProperties(onlyCohort)
            }
        },
        applyDefaultSender: () => {
            // Only fills an empty sender on a broadcast that is still being written. It is not an
            // edit, so it does not autosave; the next save or launch carries it.
            if (values.email.from?.integrationId || (values.broadcast && values.broadcast.status !== 'draft')) {
                return
            }
            const team = values.currentTeam
            const sender = resolveDefaultEmailSender(
                values.integrations,
                team && 'workflows_config' in team ? team.workflows_config?.default_email_integration_id : null
            )
            if (!sender) {
                return
            }
            actions.defaultSenderApplied(sender.integrationId)
            // pinned: analytics event name
            posthog.capture('email sender preselected', { surface: 'broadcast', reason: sender.reason })
        },
        [integrationsLogic.actionTypes.loadIntegrationsSuccess]: () => {
            actions.applyDefaultSender()
            actions.landOnPrefilledStep()
        },
        [teamLogic.actionTypes.loadCurrentTeamSuccess]: ({ currentTeam }) => {
            // A new broadcast that mounted before the team loaded still shows the built-in settings.
            // Anything the user changed since replaced that object, so it is left alone.
            if (props.id === 'new' && currentTeam && values.emailSettings === DEFAULT_BROADCAST_EMAIL_SETTINGS) {
                seedTeamUtmDefaults(actions, currentTeam)
            }
            actions.applyDefaultSender()
            actions.landOnPrefilledStep()
        },
        stayOnRecipients: () => {
            // A person editing the audience keeps their place, so the landing never runs.
            cache.landOnPrefilledStep = false
            cache.landingAwaitsAiDraft = false
        },
        landOnPrefilledStep: () => {
            // A link that filled the audience skips ahead to the first step that still needs input,
            // or to Review when nothing does. It waits for the senders, because the default sender
            // decides whether the email is complete, and it runs once.
            if (!cache.landOnPrefilledStep || values.integrations === null || values.integrationsLoading) {
                return
            }
            // A drafted email can complete the content step, so the landing waits for it.
            if (cache.landingAwaitsAiDraft) {
                return
            }
            if (!values.currentTeam) {
                return
            }
            cache.landOnPrefilledStep = false
            if (values.currentStep !== 'recipients') {
                return
            }
            const step = values.firstInvalidStep ?? 'review'
            if (step !== 'recipients') {
                actions.landOnStep(step)
            }
        },
        loadAiEmailDraftSuccess: ({ aiEmailDraft, payload: request }) => {
            if (!aiEmailDraft || !request) {
                return
            }
            let skipped: 'edited' | 'saved' | null = null
            if (aiEmailDraft.draft) {
                // Once the person edits the email or a draft broadcast exists, their version wins.
                if (
                    values.broadcastId ||
                    values.saving ||
                    values.launching ||
                    getSaveQueue(cache, values).inFlight > 0
                ) {
                    skipped = 'saved'
                } else if (!prefilledEmailUnchanged(cache.prefilledEmail ?? DEFAULT_BROADCAST_EMAIL, values.email)) {
                    skipped = 'edited'
                } else {
                    if (values.name === (cache.prefilledName ?? DEFAULT_BROADCAST_NAME)) {
                        // The name was written for the template, so it follows the new subject until someone renames it.
                        actions.setName(aiEmailDraft.draft.subject)
                    }
                    actions.applyAiEmailDraft(aiEmailDraft.draft)
                    cache.prefilledEmail = { ...DEFAULT_BROADCAST_EMAIL, ...messageDraftEmail(aiEmailDraft.draft) }
                    cache.prefilledEmailGeneratedBy = 'ai'
                    // The draft arrives unstyled, so it takes the brand the template already had.
                    const branded = values.emailBrand ? applyEmailBrand(values.email, values.emailBrand) : null
                    if (branded) {
                        actions.brandApplied(branded)
                        cache.prefilledEmail = { ...cache.prefilledEmail, ...branded }
                    } else if (cache.brandAwaitsAiDraft) {
                        cache.brandAwaitsAiDraft = false
                        actions.loadEmailBrand()
                    }
                }
            }
            captureAiEmailDraft('broadcast', request, aiEmailDraft, skipped)
        },
        landOnStep: ({ step }) => {
            // Unlike setStep, this doesn't create a draft on the content step: following a link must
            // not leave one behind. Continue or launch saves it.
            if (step === 'review') {
                actions.loadBlastRadius()
            }
            actions.reportReviewVisit()
        },
        loadEmailBrandSuccess: ({ emailBrand }) => {
            // Only a draft nobody has touched yet takes the brand, so it never overwrites an edit.
            if (
                !emailBrand ||
                cache.brandClosed ||
                !cache.prefilledEmail ||
                !prefilledEmailUnchanged(cache.prefilledEmail, values.email)
            ) {
                return
            }
            const branded = applyEmailBrand(values.email, emailBrand)
            if (!branded) {
                return
            }
            actions.brandApplied(branded)
            cache.prefilledEmail = { ...cache.prefilledEmail, ...branded }
            // pinned: analytics event name
            posthog.capture('broadcast email branded', { source: emailBrand.source })
        },
        expandRun: ({ runId }) => {
            actions.setExpandedRunOverride([...values.expandedRunIds.filter((id) => id !== runId), runId])
        },
        collapseRun: ({ runId }) => {
            actions.setExpandedRunOverride(values.expandedRunIds.filter((id) => id !== runId))
        },
        setAudienceProperties: async (_, breakpoint) => {
            // Debounce so each filter keystroke doesn't fire a preview query.
            await breakpoint(500)
            actions.loadBlastRadius()
        },
        applySuggestedRateLimit: () => {
            if (values.rateLimitNeeded) {
                actions.setEmailRateLimit({ count: values.rateLimitNeeded.maxPerHour, period: 'hour' })
            }
        },
        editEmailContent: async () => {
            if (props.id !== 'new') {
                const { pathname, searchParams, hashParams } = router.values.currentLocation
                router.actions.push(pathname, withEmailEditorOpen(searchParams), hashParams)
                actions.setStep('content')
                return
            }
            if (values.launching || values.savingForEmailEditor || !values.currentProjectId) {
                return
            }
            const projectId = String(values.currentProjectId)
            cache.openEmailEditorOnDraftUrl = true
            actions.setSavingForEmailEditor(true)
            try {
                const savedEditGeneration = cache.emailEditGeneration
                actions.draftAutosaved(
                    await getSaveQueue(cache, values).run(() => saveDraftAndSchedule(projectId, values, actions))
                )
                if (cache.emailEditGeneration === savedEditGeneration) {
                    cache.emailEditPending = false
                }
                actions.showSavedDraftUrl()
            } catch (error: any) {
                cache.openEmailEditorOnDraftUrl = false
                if (error instanceof EditedElsewhereError) {
                    actions.applyExternalEdit(error.latest, values.broadcast)
                    lemonToast.info(EDITED_ELSEWHERE_MESSAGE)
                } else {
                    lemonToast.error(
                        `Couldn't save the broadcast: ${error?.detail || error?.message || 'unknown error'}`
                    )
                }
            } finally {
                actions.setSavingForEmailEditor(false)
            }
        },
        setStep: ({ step }) => {
            cache.openEmailEditorOnDraftUrl = false
            if (step === 'review') {
                // A fresh preview mints the confirm token launch needs and shows an up-to-date count.
                actions.loadBlastRadius()
            }
            if (step === 'content') {
                actions.ensureDraft()
            }
            actions.reportReviewVisit()
        },
        nextStep: () => {
            cache.openEmailEditorOnDraftUrl = false
            // Listeners run after reducers, so this sees the step just navigated to.
            if (values.currentStep === 'review') {
                actions.loadBlastRadius()
            }
            if (values.currentStep === 'content') {
                actions.ensureDraft()
            }
            actions.reportReviewVisit()
        },
        prevStep: () => {
            cache.openEmailEditorOnDraftUrl = false
            actions.reportReviewVisit()
        },
        reportReviewVisit: async (_, breakpoint) => {
            if (values.currentStep !== 'review') {
                cache.reviewBlockReported = false
                return
            }
            if (cache.reviewBlockReported) {
                return
            }
            // Senders load after the step renders, so let the blocking issues settle before reading them.
            await breakpoint(2000)
            const issues = values.stepValidationErrors.review
            if (values.currentStep !== 'review' || issues.length === 0 || values.integrationsLoading) {
                return
            }
            cache.reviewBlockReported = true
            // pinned: analytics event name
            posthog.capture('broadcast launch blocked', {
                broadcast_id: values.broadcastId,
                path: broadcastPath(values.broadcastId),
                blocking_issues: issues,
            })
        },
        applyExternalEdit: ({ broadcast, base }) => {
            // PostHog AI can change the recipients, so the audience size shown must follow.
            if (changedElsewhere(broadcast, base, readAudience)) {
                actions.loadBlastRadius()
            }
            const composerDraft = loadComposerDraft(broadcast.id)
            if (!composerDraft) {
                return
            }
            saveComposerDraft(broadcast.id, {
                agentDraft: advanceAgentDraft(
                    composerDraft.agentDraft,
                    snapshotBroadcast(broadcast),
                    base ? snapshotBroadcast(base) : null
                ),
                agentEdits: composerDraft.agentEdits + 1,
            })
        },
        ensureDraft: async () => {
            // The AI assistant edits the saved broadcast, so the content step needs one to exist even
            // when the stepper skipped past the Continue that would have created it. A Continue or launch
            // save still in flight creates the draft itself, so a create here would make a second one.
            const saves = getSaveQueue(cache, values)
            if (
                values.broadcastId ||
                saves.inFlight > 0 ||
                values.saving ||
                values.launching ||
                props.id !== 'new' ||
                !values.currentProjectId
            ) {
                return
            }
            const projectId = String(values.currentProjectId)
            try {
                await saves.run(async () => {
                    const created = await createDraft(projectId, values)
                    actions.draftAutosaved(created)
                    actions.draftAutosaved(await saveDraftSchedule(projectId, created, values))
                })
                actions.showSavedDraftUrl()
            } catch (error: any) {
                lemonToast.error(`Couldn't save the broadcast: ${error?.detail || error?.message || 'unknown error'}`)
            }
        },
        showSavedDraftUrl: () => {
            // On /broadcasts/new a reload starts over and orphans the saved draft. The new URL remounts the
            // wizard from the saved copy, so an unsaved email edit moves it only once its autosave lands.
            // A launch holds this logic mounted after the person leaves, so check they are still on the page.
            if (
                props.id === 'new' &&
                router.values.location.pathname.endsWith(urls.broadcast('new')) &&
                !cache.handedOffToWorkflowEditor &&
                !cache.emailEditPending &&
                values.broadcastId &&
                values.broadcast?.status === 'draft'
            ) {
                if (values.entrySource) {
                    saveEntrySource(values.broadcastId, values.entrySource)
                }
                const draftUrl = urls.broadcast(values.broadcastId)
                if (cache.openEmailEditorOnDraftUrl) {
                    cache.openEmailEditorOnDraftUrl = false
                    router.actions.replace(draftUrl, { step: 'content' })
                    router.actions.push(draftUrl, withEmailEditorOpen({ step: 'content' }))
                } else {
                    router.actions.replace(draftUrl, { step: values.currentStep })
                }
            }
        },
        setEmailSettings: () => {
            // Tracking and category live on the email step, so they share its autosave and pending flag.
            actions.setEmail(values.email)
        },
        setABTest: () => {
            // Variant B and the test's settings save with the email.
            actions.setEmail(values.email)
        },
        requestChannel: ({ channel }) => {
            const current = values.channel
            if (channel === current) {
                return
            }
            if (!hasMessageContent(current, values.email, values.push)) {
                actions.setChannel(channel)
                return
            }
            LemonDialog.open({
                title: `Switch to ${channel}?`,
                description: `A broadcast sends on one channel, so the ${
                    current === 'email' ? 'email' : 'push notification'
                } you wrote is removed from this broadcast.`,
                primaryButton: {
                    children: 'Switch',
                    status: 'danger',
                    onClick: () => actions.setChannel(channel),
                    'data-attr': 'broadcast-channel-switch-confirm',
                },
                secondaryButton: { children: 'Cancel' },
            })
        },
        setPush: () => {
            // The push step saves through the same autosave as the email.
            actions.setEmail(values.email)
        },
        setChannel: () => {
            // The audience limit and its count depend on the channel.
            actions.loadBlastRadius()
            actions.setEmail(values.email)
        },
        setEmail: async (_, breakpoint) => {
            // Keeps the saved draft in step with the editor, so an AI edit starts from what the user
            // sees rather than from the last Continue.
            // The editor is live while the draft is still being created, so wait for it before the
            // draft check. Otherwise edits made during the create never reach the saved draft.
            // Overlapping autosaves share the pending flag, so only the latest edit may clear it. It is set
            // before the wait, so a draft created meanwhile does not leave /broadcasts/new without this edit.
            const generation = (cache.emailEditGeneration = (cache.emailEditGeneration ?? 0) + 1)
            const clearPending = (): void => {
                if (cache.emailEditGeneration === generation) {
                    cache.emailEditPending = false
                }
            }
            cache.emailEditPending = true
            // Read before the wait: a Continue in flight moves the step on, but its save may not carry this edit.
            // The review step edits the subject and preheader in place, so its edits save the same way.
            const editedInPlace = values.currentStep === 'content' || values.currentStep === 'review'
            const saves = getSaveQueue(cache, values)
            await saves.whenIdle()
            if (!editedInPlace || values.broadcast?.status !== 'draft') {
                clearPending()
                return
            }
            await breakpoint(1000)
            if (
                cache.handedOffToWorkflowEditor ||
                !values.broadcastId ||
                !values.currentProjectId ||
                values.broadcast?.status !== 'draft'
            ) {
                // Launch, or the save before the workflow editor opens, saves this edit instead.
                clearPending()
                return
            }
            const projectId = String(values.currentProjectId)
            try {
                // Queued behind any save still in flight, and fenced on the copy that save wrote, so the
                // assistant's edit between two keystrokes comes back as a conflict instead of being lost.
                await saves.run(async () => {
                    actions.draftAutosaved(await saveWithoutClobbering(projectId, values.broadcastId!, values))
                    clearPending()
                })
                cache.emailAutosaveRetries = 0
                actions.showSavedDraftUrl()
            } catch (error: any) {
                if (error instanceof EditedElsewhereError) {
                    clearPending()
                    cache.autosaveConflict = true
                    actions.applyExternalEdit(error.latest, values.broadcast)
                    lemonToast.info(EDITED_ELSEWHERE_MESSAGE)
                } else if ((cache.emailAutosaveRetries ?? 0) < EMAIL_AUTOSAVE_RETRIES) {
                    // The edit stays pending, which keeps a new draft on /broadcasts/new until it saves, so retry
                    // a failed save rather than wait for Continue. Continue saves it and reports a lasting failure.
                    cache.emailAutosaveRetries = (cache.emailAutosaveRetries ?? 0) + 1
                    actions.replayDeferredEdit()
                    await breakpoint(EMAIL_AUTOSAVE_RETRY_MS)
                    actions.setEmail(values.email)
                    return
                }
            }
            actions.replayDeferredEdit()
        },
        saveName: async () => {
            // A new broadcast has no draft yet, and a live one is not renamed in place.
            if (
                !values.name.trim() ||
                !values.broadcastId ||
                !values.currentProjectId ||
                values.broadcast?.status !== 'draft' ||
                values.name === values.broadcast.name
            ) {
                return
            }
            const projectId = String(values.currentProjectId)
            try {
                await getSaveQueue(cache, values).run(async () => {
                    actions.draftAutosaved(
                        await patchWithoutClobbering(
                            projectId,
                            values.broadcastId!,
                            { name: values.name },
                            values.broadcast?.updated_at
                        )
                    )
                })
            } catch (error: any) {
                if (error instanceof EditedElsewhereError) {
                    // The rename stays local unless the other edit renamed it too, and the next save carries it.
                    const attempted = values.name
                    actions.applyExternalEdit(error.latest, values.broadcast)
                    if (values.name !== attempted) {
                        lemonToast.info("This broadcast was renamed somewhere else, so your new name wasn't saved.")
                    }
                } else {
                    lemonToast.error(`Couldn't save the name: ${error?.detail || error?.message || 'unknown error'}`)
                }
            }
            actions.replayDeferredEdit()
        },
        saveBroadcastFinished: () => {
            actions.replayDeferredEdit()
        },
        launchBroadcastFinished: () => {
            actions.replayDeferredEdit()
        },
        replayDeferredEdit: () => {
            const deferred = getSaveQueue(cache, values).takeDeferred()
            if (deferred) {
                actions.resourceEdited(deferred)
            }
        },
        resourceEdited: ({ event }) => {
            const broadcast = values.broadcast
            if (
                !broadcast ||
                broadcast.status !== 'draft' ||
                !values.currentProjectId ||
                getSaveQueue(cache, values).classify(event) !== 'external'
            ) {
                return
            }
            actions.loadExternalEdit()
        },
        loadExternalEdit: async (_, breakpoint) => {
            const broadcast = values.broadcast
            if (!broadcast || broadcast.status !== 'draft' || !values.currentProjectId) {
                return
            }
            await getSaveQueue(cache, values).whenIdle()
            await breakpoint(200)
            const fresh = await hogFlowsRetrieve(String(values.currentProjectId), broadcast.id).catch(() => null)
            breakpoint()
            if (!fresh) {
                lemonToast.error("Couldn't load the latest version of the broadcast. Reload the page to see it.")
                return
            }
            // A save can land while the fetch runs. Do not replace that newer state with an older copy.
            if (values.broadcast && !dayjs(fresh.updated_at).isAfter(dayjs(values.broadcast.updated_at))) {
                return
            }
            if (cache.emailEditPending) {
                // The saved version wins, as in the workflow editor, but not without saying so.
                cache.emailEditPending = false
                lemonToast.info(EDITED_ELSEWHERE_MESSAGE)
            }
            actions.applyExternalEdit(fresh, values.broadcast)
        },
        setSendAtFromPicker: ({ pickerDate }) => {
            if (!pickerDate) {
                actions.setSendAt(null)
                return
            }
            // The picker returns browser-local time; reinterpret it in the schedule timezone.
            const wallClock = dayjs(pickerDate).startOf('minute').format('YYYY-MM-DDTHH:mm:ss')
            actions.setSendAt(dayjs.tz(wallClock, values.effectiveTimezone).toISOString())
        },
        setRecurringStartsAtFromPicker: ({ pickerDate }) => {
            if (!pickerDate) {
                actions.setRecurringStartsAt(null)
                return
            }
            const wallClock = dayjs(pickerDate).startOf('minute').format('YYYY-MM-DDTHH:mm:ss')
            actions.setRecurringStartsAt(dayjs.tz(wallClock, values.effectiveTimezone).toISOString())
        },
        setScheduleTimezone: ({ timezone, previousTimezone }) => {
            // Keep the wall-clock time when the timezone changes, matching the workflow editor.
            const oldTz = previousTimezone ?? dayjs.tz.guess()
            if (values.sendAt) {
                const wallClock = dayjs(values.sendAt).tz(oldTz).format('YYYY-MM-DDTHH:mm:ss')
                actions.setSendAt(dayjs.tz(wallClock, timezone).toISOString())
            }
            if (values.recurringStartsAt) {
                const wallClock = dayjs(values.recurringStartsAt).tz(oldTz).format('YYYY-MM-DDTHH:mm:ss')
                actions.setRecurringStartsAt(dayjs.tz(wallClock, timezone).toISOString())
            }
        },
        continueStep: async (_, breakpoint) => {
            if (values.currentStepHasErrors || !values.currentProjectId) {
                actions.saveBroadcastFinished(null)
                return
            }
            // A draft create or autosave still in flight must land first: the create so this doesn't make
            // a second draft, the autosave so a conflict it found stops this save.
            cache.autosaveConflict = false
            const saves = getSaveQueue(cache, values)
            await saves.whenIdle()
            breakpoint()
            if (cache.autosaveConflict) {
                // That autosave loaded an edit made elsewhere and said so. Let the user review it first.
                actions.saveBroadcastFinished(null)
                return
            }
            const projectId = String(values.currentProjectId)
            let savedEditGeneration: number | undefined
            try {
                const saved = await saves.run(async () => {
                    savedEditGeneration = cache.emailEditGeneration
                    return await saveDraftAndSchedule(projectId, values, actions)
                })
                actions.saveBroadcastFinished(saved)
                // This save carried the email edits made before it started. A later one keeps its own autosave.
                if (cache.emailEditGeneration === savedEditGeneration) {
                    cache.emailEditPending = false
                }
                actions.nextStep()
                actions.showSavedDraftUrl()
            } catch (error: any) {
                actions.saveBroadcastFinished(null)
                if (error instanceof EditedElsewhereError) {
                    actions.applyExternalEdit(error.latest, values.broadcast)
                    lemonToast.info(
                        'This email changed while you were editing it. Review the latest version, then continue.'
                    )
                    return
                }
                lemonToast.error(`Couldn't save the broadcast: ${error?.detail || error?.message || 'unknown error'}`)
            }
        },
        launchBroadcast: async (_, breakpoint) => {
            // Leaving the page while the launch runs unmounts this logic, and reading `values` from an
            // unmounted logic throws. Hold a mount until the launch ends, so the send still finishes.
            const releaseMount = broadcastWizardLogic(props).mount()
            const launchedFrom = router.values.location.pathname
            try {
                // Launch sends the email as saved, so a brand that arrives after this click must not change the preview.
                cache.brandClosed = true
                if (!values.currentProjectId) {
                    actions.launchBroadcastFinished()
                    return
                }
                if (values.firstInvalidStep) {
                    actions.launchBroadcastFinished()
                    actions.setStep(values.firstInvalidStep)
                    return
                }
                const projectId = String(values.currentProjectId)
                // The cohort cards poll, so a list can finish or fail between the last poll and this click.
                const cohortErrors = await loadAudienceCohortLaunchErrors(projectId, values.audienceProperties)
                breakpoint()
                actions.setAudienceCohortLaunchErrors(cohortErrors)
                const blockingErrors = blockingCohortLaunchErrors(cohortErrors, values.blastRadius?.realtime_cohort?.id)
                if (blockingErrors.length > 0) {
                    lemonToast.error(blockingErrors[0])
                    actions.launchBroadcastFinished()
                    return
                }
                // Same ordering as Continue: a save that trails the content step must land first.
                cache.autosaveConflict = false
                const saves = getSaveQueue(cache, values)
                await saves.whenIdle()
                breakpoint()
                if (cache.autosaveConflict) {
                    captureLaunchFailed(values.broadcastId, 'edited_elsewhere')
                    actions.launchBroadcastFinished()
                    return
                }
                let broadcastId = values.broadcastId
                let activated: HogFlowApi | null = null
                try {
                    // Save the latest edits (creating the draft if the user skipped ahead).
                    const saved = await saves.run(() =>
                        broadcastId
                            ? saveWithoutClobbering(projectId, broadcastId, values)
                            : createDraft(projectId, values)
                    )
                    broadcastId = saved.id
                    actions.saveBroadcastFinished(saved)

                    // A fresh audience preview mints the confirm token the batch dispatch expects.
                    const blastRadius = await hogFlowsUserBlastRadiusCreate(projectId, {
                        ...audiencePreviewRequest(
                            values.audienceProperties,
                            values.channel,
                            values.broadcast,
                            values.emailRateLimit
                        ),
                        refresh: true,
                    })

                    // The resolver silently caps the batch at this limit, so dispatching an audience over
                    // it would confirm N recipients and deliver to the first slice. Stop at the step that
                    // can fix it. Mirrors the guard on the workflow editor's manual trigger.
                    if (blastRadius.limit != null && blastRadius.affected > blastRadius.limit) {
                        const rateLimitNeeded =
                            values.channel === 'email'
                                ? rateLimitNeededForAudience(blastRadius, values.emailRateLimit)
                                : null
                        captureLaunchFailed(broadcastId, 'audience_over_limit')
                        actions.launchBroadcastFinished()
                        actions.setStep(rateLimitNeeded ? 'schedule' : 'recipients')
                        actions.showSavedDraftUrl()
                        if (rateLimitNeeded) {
                            lemonToast.error(rateLimitNeededMessage(rateLimitNeeded, values.emailRateLimit))
                            return
                        }
                        lemonToast.error(
                            `This project can send a broadcast to up to ${humanFriendlyNumber(
                                blastRadius.limit
                            )} people right now.${
                                values.channel === 'email' ? rateLimitedReachSentence(blastRadius.rate_limited) : ''
                            } Add filters to narrow the audience, then launch again.`,
                            {
                                button: {
                                    label: 'See sending limits',
                                    action: () => router.actions.push(urls.workflows('reputation')),
                                    dataAttr: 'broadcast-launch-limit-see-sending-limits',
                                },
                            }
                        )
                        return
                    }

                    // The assistant can edit the draft during the audience request. Activate only the saved
                    // version, so the send never goes out with an email the user did not see. Schedule
                    // changes don't bump the flow's updated_at, so the base stays valid across the swap.
                    const toActivate = broadcastId
                    const activate = (): Promise<HogFlowApi> =>
                        saves.run(() =>
                            patchWithoutClobbering(projectId, toActivate, { status: 'active' }, saved.updated_at)
                        )
                    // An old schedule would fire alongside the new one, and a paused one can't be resumed, so
                    // launch replaces them. The flow stays a draft until the swap is done, and the scheduler
                    // skips drafts, so a failure part way never leaves two live schedules or none.
                    const oldScheduleIds = (values.broadcast?.schedules ?? []).map((existing) => existing.id)
                    // Stop before touching schedules if the assistant saved meanwhile. Otherwise the guarded
                    // activation below would 409 after the old schedule is already gone.
                    const current = await hogFlowsRetrieve(projectId, toActivate)
                    if (current.updated_at !== saved.updated_at) {
                        throw new EditedElsewhereError(current)
                    }
                    if (values.scheduleMode === 'now') {
                        for (const id of oldScheduleIds) {
                            await hogFlowsSchedulesDestroy(projectId, broadcastId, id)
                        }
                        activated = await activate()
                        const batchJob = await hogFlowsBatchJobsCreate(projectId, broadcastId, {
                            hog_flow: broadcastId,
                            variables: {},
                            confirm_token: blastRadius.confirm_token,
                        } as any)
                        lemonToast.success(
                            batchJob.status === 'waiting'
                                ? 'Broadcast will send once its cohort finishes calculating'
                                : 'Broadcast is sending'
                        )
                    } else {
                        await hogFlowsSchedulesCreate(projectId, broadcastId, wizardSchedule(values) as any)
                        for (const id of oldScheduleIds) {
                            await hogFlowsSchedulesDestroy(projectId, broadcastId, id)
                        }
                        activated = await activate()
                        lemonToast.success('Broadcast scheduled')
                    }
                } catch (error: any) {
                    if (error instanceof EditedElsewhereError) {
                        captureLaunchFailed(broadcastId, 'edited_elsewhere')
                        actions.applyExternalEdit(error.latest, values.broadcast)
                        actions.launchBroadcastFinished()
                        lemonToast.info(
                            'This email changed while you were editing it. Review the latest version, then launch.'
                        )
                        actions.showSavedDraftUrl()
                        return
                    }
                    if (activated && broadcastId) {
                        // Activation landed but the send did not. An active broadcast with no job and no
                        // schedule is read-only, so leaving it there would strand it with no way to retry.
                        try {
                            await hogFlowsPartialUpdate(projectId, broadcastId, { status: 'draft' })
                        } catch {
                            lemonToast.error(
                                'The broadcast is still active but has nothing scheduled. Reload the page.'
                            )
                        }
                    }
                    captureLaunchFailed(broadcastId, 'error')
                    actions.launchBroadcastFinished()
                    lemonToast.error(
                        `Couldn't launch the broadcast: ${error?.detail || error?.message || 'unknown error'}`
                    )
                    // The launch saved the draft first, so a reload of /broadcasts/new would orphan it.
                    actions.showSavedDraftUrl()
                    return
                }
                // The send is out from here on. Moving the broadcast back to draft now would cancel every
                // queued recipient run, so the steps below stay outside the rollback above.
                // Resuming a draft launches from the broadcast's own URL, so the router push below is a
                // no-op there. Store the activated broadcast so the scene swaps to the read-only summary
                // instead of leaving a live send button on a broadcast that already went out.
                actions.saveBroadcastFinished(activated)
                const composerDraft = loadComposerDraft(broadcastId)
                // pinned: analytics event name
                posthog.capture('broadcast launched', {
                    broadcast_id: broadcastId,
                    channel: values.channel,
                    path: broadcastPath(broadcastId),
                    schedule_mode: values.scheduleMode,
                    audience_filter_count: values.audienceProperties.length,
                    excluded_cohort_count: values.audienceProperties.filter(
                        (filter) =>
                            filter.type === PropertyFilterType.Cohort && filter.operator === PropertyOperator.NotIn
                    ).length,
                    has_goal: values.goalEnabled,
                    skip_frequency_cap: values.emailSettings.skipFrequencyCap,
                    entry_source: values.entrySource ?? loadEntrySource(broadcastId),
                    ...(cache.prefilledEmail
                        ? {
                              prefilled_email_edited: !prefilledEmailUnchanged(cache.prefilledEmail, values.email),
                              prefilled_email_generated_by: cache.prefilledEmailGeneratedBy ?? 'template',
                          }
                        : {}),
                    seconds_since_created: activated
                        ? Math.round((Date.now() - new Date(activated.created_at).getTime()) / 1000)
                        : null,
                    ...(composerDraft
                        ? {
                              edited_fields: editedFields(
                                  composerDraft.agentDraft,
                                  snapshotBroadcast(buildBroadcastPayload(values))
                              ),
                              agent_edits_after_draft: composerDraft.agentEdits,
                          }
                        : {}),
                })
                actions.loadBatchJobs()
                actions.launchBroadcastFinished()
                if (router.values.location.pathname === launchedFrom) {
                    router.actions.push(urls.broadcast(broadcastId))
                }
            } finally {
                releaseMount()
            }
        },
        moveToDraft: async () => {
            if (!values.currentProjectId || !values.broadcastId) {
                actions.moveToDraftFinished()
                return
            }
            const projectId = String(values.currentProjectId)
            const broadcastId = values.broadcastId
            try {
                // The scheduler skips a draft flow; the schedule stays so the wizard shows its timing.
                const draft = await hogFlowsPartialUpdate(projectId, broadcastId, { status: 'draft' })
                actions.setStep('review')
                actions.saveBroadcastFinished(draft)
            } catch (error: any) {
                lemonToast.error(
                    `Couldn't move the broadcast to draft: ${error?.detail || error?.message || 'unknown error'}`
                )
                actions.moveToDraftFinished()
                return
            }
            try {
                // A run the scheduler started before the stop landed is still live, so stop it too.
                const jobs = await hogFlowsBatchJobsList(projectId, broadcastId)
                const started = jobs.filter((job) => ['waiting', 'queued', 'active'].includes(job.status ?? ''))
                for (const job of started) {
                    await hogFlowsBatchJobsCancelCreate(projectId, broadcastId, job.id)
                }
                if (started.length) {
                    lemonToast.warning(
                        'A send had just started, so it was cancelled. Any emails it already sent are not recalled.'
                    )
                } else {
                    lemonToast.success('Broadcast moved to draft')
                }
            } catch (error: any) {
                lemonToast.error(
                    `The broadcast is a draft, but a send that had just started couldn't be cancelled: ${
                        error?.detail || error?.message || 'unknown error'
                    }`
                )
            }
            actions.moveToDraftFinished()
        },
        openInWorkflowEditor: () => {
            confirmOpenInWorkflowEditor(actions.openInWorkflowEditorConfirmed)
        },
        openInWorkflowEditorConfirmed: async (_, breakpoint) => {
            if ((!values.broadcastId && props.id !== 'new') || !values.currentProjectId) {
                actions.saveBroadcastFinished(null)
                return
            }
            // The editor loads the saved workflow, so the latest edits must land first, as on Continue.
            cache.autosaveConflict = false
            const saves = getSaveQueue(cache, values)
            await saves.whenIdle()
            breakpoint()
            if (cache.autosaveConflict) {
                actions.saveBroadcastFinished(null)
                return
            }
            const projectId = String(values.currentProjectId)
            let broadcastId = values.broadcastId
            try {
                // The email stays editable while the save runs, so save again until a save carries the latest edit.
                let savedEditGeneration: number | undefined
                do {
                    const saved = await saves.run(() => {
                        savedEditGeneration = cache.emailEditGeneration
                        // The stepper can reach Review before any Continue created the draft.
                        return broadcastId
                            ? saveWithoutClobbering(projectId, broadcastId, values)
                            : createDraft(projectId, values)
                    })
                    if (!broadcastId && values.entrySource) {
                        saveEntrySource(saved.id, values.entrySource)
                    }
                    broadcastId = saved.id
                    actions.draftAutosaved(saved)
                } while (cache.emailEditGeneration !== savedEditGeneration)
                cache.emailEditPending = false
                actions.saveBroadcastFinished(
                    await saves.run(() => saveDraftSchedule(projectId, values.broadcast!, values))
                )
            } catch (error: any) {
                actions.saveBroadcastFinished(null)
                if (error instanceof EditedElsewhereError) {
                    actions.applyExternalEdit(error.latest, values.broadcast)
                    lemonToast.info(
                        'This broadcast changed while you were editing it. Review the latest version first.'
                    )
                    return
                }
                lemonToast.error(`Couldn't save the broadcast: ${error?.detail || error?.message || 'unknown error'}`)
                return
            }
            // An autosave still waiting would save again and move the page back to the broadcast.
            cache.handedOffToWorkflowEditor = true
            // pinned: analytics event name - renaming breaks dashboards
            posthog.capture('broadcast opened in workflow editor', {
                broadcast_id: broadcastId,
                step: values.currentStep,
            })
            router.actions.push(urls.workflow(broadcastId, 'workflow'))
        },
        archiveBroadcast: () => {
            if (values.currentProjectId && values.broadcast) {
                confirmArchiveBroadcast(String(values.currentProjectId), values.broadcast, actions.loadBroadcast)
            }
        },
        restoreBroadcast: async () => {
            if (values.currentProjectId && values.broadcast) {
                await restoreBroadcast(String(values.currentProjectId), values.broadcast, actions.loadBroadcast)
            }
        },
        deleteBroadcast: () => {
            if (values.currentProjectId && values.broadcast) {
                confirmDeleteBroadcast(String(values.currentProjectId), values.broadcast, () =>
                    router.actions.push(urls.broadcasts())
                )
            }
        },
        duplicateBroadcast: async () => {
            if (!values.currentProjectId) {
                actions.duplicateBroadcastFinished()
                return
            }
            try {
                // A fresh broadcast with this one's audience and email, so sending again goes through
                // the wizard's review and launch like any other send.
                const copy = await hogFlowsCreate(
                    String(values.currentProjectId),
                    buildBroadcastPayload({ ...values, name: `${values.name} (copy)`, broadcast: null }) as any
                )
                actions.duplicateBroadcastFinished()
                router.actions.push(urls.broadcast(copy.id))
            } catch (error: any) {
                actions.duplicateBroadcastFinished()
                lemonToast.error(`Couldn't copy the broadcast: ${error?.detail || error?.message || 'unknown error'}`)
            }
        },
        loadBroadcastSuccess: ({ broadcast }) => {
            if (!broadcast || values.hasHydrated) {
                return
            }
            actions.hydrateFromBroadcast(broadcast)
            actions.loadBatchJobs()
        },
        hydrateFromBroadcast: ({ broadcast }) => {
            if (values.broadcast?.status !== 'draft') {
                return
            }
            actions.applyDefaultSender()
            // A draft just saved from /broadcasts/new carries the step it was on, and a composer draft says so.
            // Otherwise resume at the first incomplete step; complete drafts land on review.
            const { step, [COMPOSER_DRAFT_PARAM]: from, ...searchParams } = router.values.searchParams
            if (from === COMPOSER_DRAFT_VALUE && !loadComposerDraft(broadcast.id)) {
                // What the agent drafted, so the launch can report which fields the person changed.
                saveComposerDraft(broadcast.id, { agentDraft: snapshotBroadcast(broadcast), agentEdits: 0 })
            }
            const landingStep: BroadcastWizardStep = BROADCAST_WIZARD_STEPS.includes(step)
                ? step
                : (values.firstInvalidStep ?? 'review')
            actions.setStep(landingStep)
            if (landingStep !== 'review') {
                // Only the review step previews the audience on its own, and the recipients size and the
                // schedule step's rate limit check both need it.
                actions.loadBlastRadius()
            }
            if (step !== undefined || from !== undefined) {
                router.actions.replace(router.values.location.pathname, searchParams, router.values.hashParams)
            }
        },
        loadBroadcastFailure: ({ errorObject }) => {
            // The scene renders NotFound for a broadcast that never loaded, and a refresh cannot fix a 404
            if (errorObject?.status === 404 && !values.broadcast) {
                return
            }
            lemonToast.error("Couldn't load the broadcast. Refresh the page to try again.")
        },
    })),

    listeners(({ actions, values, cache }) => ({
        // Registered after the listener that applies the draft, so the landing sees the drafted email.
        loadAiEmailDraftSuccess: () => {
            if (cache.landingAwaitsAiDraft) {
                cache.landingAwaitsAiDraft = false
                actions.landOnPrefilledStep()
            }
        },
        loadAiEmailDraftFailure: () => {
            if (cache.landingAwaitsAiDraft) {
                cache.landingAwaitsAiDraft = false
                actions.landOnPrefilledStep()
            }
        },
        loadBlastRadius: () => {
            actions.loadRecipientsWithoutEmail(null)
            actions.loadChannelReach(null)
        },
        loadBlastRadiusSuccess: async ({ blastRadius }, breakpoint) => {
            // The send button reads the realtime cohort's status from the audience size, and the cohort can
            // finish or recover while the page stays open. Only the size is refreshed, not the recipient check.
            if (!values.currentProjectId || !isRealtimeCohortUnresolved(blastRadius?.realtime_cohort)) {
                return
            }
            for (;;) {
                await breakpoint(REALTIME_COHORT_STATUS_POLL_MS)
                let refreshed: BlastRadiusApi | null = null
                try {
                    refreshed = await hogFlowsUserBlastRadiusCreate(
                        String(values.currentProjectId),
                        audiencePreviewRequest(values.audienceProperties, values.channel, values.broadcast)
                    )
                } catch {
                    // A failed check tries again on the next interval.
                }
                breakpoint()
                if (refreshed) {
                    actions.loadBlastRadiusSuccess(refreshed)
                    return
                }
            }
        },
        setEmail: () => {
            if (
                values.currentStep === 'review' &&
                values.recipientEmailProperty !== cache.checkedRecipientEmailProperty
            ) {
                actions.loadRecipientsWithoutEmail(null)
            }
        },
    })),

    afterMount(({ actions, props, values, cache }) => {
        if (props.id !== 'new') {
            // A copied activity link only adds `?activity=`, and the summary tab isn't in the URL, so the
            // entry it points at would sit on a hidden tab.
            if (router.values.searchParams.activity) {
                actions.setSummaryTab('history')
            }
            actions.loadBroadcast()
            return
        }
        if (values.currentTeam) {
            seedTeamUtmDefaults(actions, values.currentTeam)
        }
        actions.applyDefaultSender()
        const {
            [AUDIENCE_PREFILL_PARAM]: audience,
            [NAME_PREFILL_PARAM]: name,
            [SOURCE_PREFILL_PARAM]: source,
            [SOURCE_RECORD_PREFILL_PARAM]: sourceRecordParam,
            [EMAIL_PREFILL_PARAM]: emailParam,
            [DRAFT_SOURCE_PARAM]: draftSourceParam,
            [ATTEMPT_PREFILL_PARAM]: attemptParam,
        } = router.values.searchParams
        const properties = parseBroadcastAudiencePrefill(audience)
        const email = parseMessageDraftPrefill(emailParam)
        const fromLink =
            audience !== undefined ||
            name !== undefined ||
            source !== undefined ||
            sourceRecordParam !== undefined ||
            emailParam !== undefined ||
            draftSourceParam !== undefined
        if (fromLink) {
            const prefill: BroadcastPrefill = {
                properties: properties ?? [],
                name: typeof name === 'string' ? name : undefined,
                source: typeof source === 'string' ? source : undefined,
                sourceRecord: parseSourceRecordPrefill(sourceRecordParam),
                email: email ?? undefined,
                attemptId: parseAttemptPrefill(attemptParam),
            }
            // Not setAudienceProperties: opening /broadcasts/new must not create a draft.
            actions.prefillFromLink(prefill)
            cache.prefilledName = values.name
            if (email) {
                cache.prefilledEmail = { ...DEFAULT_BROADCAST_EMAIL, ...messageDraftEmail(email) }
                actions.loadEmailBrand()
            }
            if (properties) {
                cache.landOnPrefilledStep = true
                // pinned: analytics event name
                posthog.capture('broadcast prefilled from link', {
                    entry_source: prefill.source ?? null,
                    audience_filter_count: properties.length,
                    has_email: !!email,
                })
            }
        }
        if (audience !== undefined && !properties) {
            actions.rejectLinkAudience()
        }
        // The link stays in the URL until the draft exists, so a reload before Continue opens the same prefill.
        actions.loadBlastRadius()
        const draftSource = parseEmailDraftSource(draftSourceParam)
        if (draftSource) {
            cache.landingAwaitsAiDraft = !email
            actions.loadAiEmailDraft(draftSource)
            if (!email) {
                // The lookup checks each brand against the draft's text, so it waits until the draft exists.
                cache.brandAwaitsAiDraft = true
            }
        }
        actions.landOnPrefilledStep()
    }),
])

function wizardSchedule(values: broadcastWizardLogicType['values']): Partial<HogFlowScheduleApi> {
    return {
        rrule:
            values.scheduleMode === 'recurring' && values.recurringRepeating
                ? stateToRRule(values.scheduleState, values.recurringStartsAt)
                : ONE_TIME_RRULE,
        starts_at: (values.scheduleMode === 'recurring' ? values.recurringStartsAt : values.sendAt)!,
        timezone: values.effectiveTimezone,
        // The wizard has no variables step, so keep any overrides the old schedule carried.
        ...(values.broadcast?.schedules?.[0]?.variables ? { variables: values.broadcast.schedules[0].variables } : {}),
    }
}

async function saveDraftAndSchedule(
    projectId: string,
    values: broadcastWizardLogicType['values'],
    actions: broadcastWizardLogicType['actions']
): Promise<HogFlowApi> {
    const draft = values.broadcastId
        ? await saveWithoutClobbering(projectId, values.broadcastId, values)
        : await createDraft(projectId, values)
    actions.draftAutosaved(draft)
    return await saveDraftSchedule(projectId, draft, values)
}

/**
 * Stores the timing picked in the wizard on the draft, so the workflow editor and a reload open with it.
 * The scheduler skips drafts. Returns the draft with the schedules it now has.
 */
async function saveDraftSchedule(
    projectId: string,
    broadcast: HogFlowApi,
    values: broadcastWizardLogicType['values']
): Promise<HogFlowApi> {
    if (values.stepValidationErrors.schedule.length > 0) {
        return broadcast
    }
    const existing = broadcast.schedules ?? []
    const wanted = values.scheduleMode === 'now' ? null : wizardSchedule(values)
    const unchanged = wanted
        ? existing.length === 1 &&
          existing[0].rrule === wanted.rrule &&
          dayjs(existing[0].starts_at).isSame(dayjs(wanted.starts_at)) &&
          existing[0].timezone === wanted.timezone
        : existing.length === 0
    if (unchanged) {
        return broadcast
    }
    const created = wanted ? await hogFlowsSchedulesCreate(projectId, broadcast.id, wanted as any) : null
    for (const schedule of existing) {
        await hogFlowsSchedulesDestroy(projectId, broadcast.id, schedule.id)
    }
    return { ...broadcast, schedules: created ? [created] : [] }
}

function seedTeamUtmDefaults(
    actions: broadcastWizardLogicType['actions'],
    currentTeam: TeamPublicType | TeamType
): void {
    const utm = newEmailUtmConfig(getTeamUtmDefaults(currentTeam.workflows_config))
    actions.seedTeamUtmDefaults({
        utmTagsEnabled: utm.utm_tags_enabled,
        utmParams: utm.utm_params,
        utmParamsFromDefault: utm.utm_params_from_default,
    })
}

async function createDraft(projectId: string, values: broadcastWizardLogicType['values']): Promise<HogFlowApi> {
    const created = await hogFlowsCreate(projectId, {
        ...buildBroadcastPayload(values),
        ...(values.sourceRecord ? { source_record: values.sourceRecord } : {}),
        ...(values.entryAttemptId ? { entry_attempt_id: values.entryAttemptId } : {}),
    } as any)
    // pinned: analytics event name
    posthog.capture('broadcast draft created', { broadcast_id: created.id, entry_source: values.entrySource })
    return created
}

async function loadAudienceCohortLaunchErrors(
    projectId: string,
    audienceProperties: AnyPropertyFilter[]
): Promise<AudienceCohortLaunchError[]> {
    const ids = audienceCohortIds(audienceProperties)
    const results = await Promise.allSettled(ids.map((id) => cohortsRetrieve(projectId, id)))
    // A cohort that fails to load doesn't block launch, so a lookup error can't stop every send.
    return results.flatMap((result, index) => {
        const message =
            result.status === 'fulfilled' ? audienceCohortLaunchError(toAudienceCohort(ids[index], result.value)) : null
        return message ? [{ cohortId: ids[index], message }] : []
    })
}

function captureLaunchFailed(
    broadcastId: string | null | undefined,
    reason: 'audience_over_limit' | 'edited_elsewhere' | 'error'
): void {
    // pinned: analytics event name
    posthog.capture('broadcast launch failed', { broadcast_id: broadcastId, path: broadcastPath(broadcastId), reason })
}

function getSaveQueue(cache: Record<string, any>, values: broadcastWizardLogicType['values']): ResourceSaveQueue {
    return (cache.saveQueue ??= new ResourceSaveQueue({
        resourceType: 'HogFlow',
        getResourceId: () => values.broadcast?.id,
        getLoadedStamp: () => values.broadcast?.updated_at,
        // Continue and launch save outside an autosave, and their echo can arrive before they finish.
        isBusy: () => values.saving || values.launching,
    }))
}

const EDITED_ELSEWHERE_MESSAGE = 'This email changed elsewhere, so your last few seconds of edits were replaced.'

class EditedElsewhereError extends Error {
    constructor(public latest: HogFlowApi) {
        super('The broadcast was edited elsewhere')
    }
}

// Saves with the updated_at last loaded, so an edit saved elsewhere since (e.g. by PostHog AI) comes
// back as a conflict instead of being overwritten by an editor that has not shown it yet.
async function saveWithoutClobbering(
    projectId: string,
    broadcastId: string,
    values: Parameters<typeof buildBroadcastPayload>[0] & { broadcast: HogFlowApi | null }
): Promise<HogFlowApi> {
    return await patchWithoutClobbering(
        projectId,
        broadcastId,
        buildBroadcastPayload(values),
        values.broadcast?.updated_at
    )
}

async function patchWithoutClobbering(
    projectId: string,
    broadcastId: string,
    payload: Record<string, any>,
    baseUpdatedAt: string | undefined
): Promise<HogFlowApi> {
    try {
        return await hogFlowsPartialUpdate(projectId, broadcastId, {
            ...payload,
            base_updated_at: baseUpdatedAt,
        } as any)
    } catch (error: any) {
        if (error?.status === 409) {
            throw new EditedElsewhereError(await hogFlowsRetrieve(projectId, broadcastId))
        }
        throw error
    }
}

export const SENDERS_LOAD_FAILED_ERROR = "Couldn't load your email senders. Reload them to launch."
export const DELETED_SENDER_ERROR = 'The chosen sender was deleted. Choose another sender.'
export const DELETED_PUSH_CHANNEL_ERROR = 'A chosen push channel was deleted. Choose another channel.'

/** The email channel counts each address once and is held to the email sending limit. Push is not. */
function audiencePreviewRequest(
    audienceProperties: AnyPropertyFilter[],
    channel: BroadcastChannel,
    broadcast: HogFlowApi | null,
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null = null
): BlastRadiusRequestApi {
    const filters = previewFilters(audienceProperties, broadcast)
    return channel === 'push'
        ? { filters, sends_email: false }
        : {
              filters,
              dedupe_key: 'email',
              sends_email: true,
              email_sending_rate_limit: emailRateLimit,
          }
}

export interface RateLimitNeeded {
    affected: number
    minPerHour: number
    maxPerHour: number
    /** Days a send at maxPerHour takes to reach everyone. */
    days: number
}

/**
 * The hourly sending rate limits that let an audience over the normal limit go out, or null when the
 * audience fits already or is too large for any rate. A slower rate takes too many days to reach everyone,
 * and a faster one uses too much of the project's daily email allowance.
 */
const RATE_LIMIT_PERIODS_PER_DAY: Record<HogFlowEmailSendingRateLimitApi['period'], number> = {
    minute: 24 * 60,
    hour: 24,
}

/**
 * The audience limit with this sending rate limit, mirroring resolve_batch_audience_limit on the server. Worked
 * out here so editing the rate doesn't recount the audience.
 */
export function audienceLimitWithRateLimit(
    blastRadius: BlastRadiusApi,
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null
): number {
    const rateLimited = blastRadius.rate_limited
    if (!rateLimited || !emailRateLimit) {
        return blastRadius.limit
    }
    const perDay = emailRateLimit.count * RATE_LIMIT_PERIODS_PER_DAY[emailRateLimit.period]
    if (perDay > rateLimited.max_emails_per_hour * 24) {
        return blastRadius.limit
    }
    return Math.max(blastRadius.limit, perDay * rateLimited.max_days)
}

export function rateLimitNeededForAudience(
    blastRadius: BlastRadiusApi | null,
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null
): RateLimitNeeded | null {
    const rateLimited = blastRadius?.rate_limited
    if (
        !blastRadius ||
        !rateLimited ||
        blastRadius.affected <= audienceLimitWithRateLimit(blastRadius, emailRateLimit)
    ) {
        return null
    }
    if (blastRadius.affected > rateLimited.limit) {
        return null
    }
    const maxPerHour = rateLimited.max_emails_per_hour
    return {
        affected: blastRadius.affected,
        minPerHour: Math.ceil(blastRadius.affected / (24 * rateLimited.max_days)),
        maxPerHour,
        days: Math.ceil(blastRadius.affected / (24 * maxPerHour)),
    }
}

/** What a sending rate limit can do for an email audience that is too large even for it. */
export function rateLimitedReachSentence(rateLimited: BlastRadiusApi['rate_limited']): string {
    return rateLimited
        ? ` With a sending rate limit, a broadcast can reach up to ${humanFriendlyNumber(rateLimited.limit)} people over ${rateLimited.max_days} days.`
        : ' A slower sending rate does not raise this limit.'
}

export function rateLimitNeededMessage(
    needed: RateLimitNeeded,
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null
): string {
    const range =
        needed.minPerHour === needed.maxPerHour
            ? humanFriendlyNumber(needed.maxPerHour)
            : `between ${humanFriendlyNumber(needed.minPerHour)} and ${humanFriendlyNumber(needed.maxPerHour)}`
    return emailRateLimit
        ? `At ${humanFriendlyNumber(emailRateLimit.count)} emails per ${emailRateLimit.period}, this broadcast can't reach all ${humanFriendlyNumber(needed.affected)} people. Use ${range} emails per hour.`
        : `To reach all ${humanFriendlyNumber(needed.affected)} people, limit the sending rate to ${range} emails per hour.`
}

/**
 * Why the chosen sender can't send yet, if it can't. A draft can be written with any sender, but a
 * launch whose sender is unverified, deleted, or not yet known would fail every email it sends.
 */
export function getSenderLaunchError(
    from: BroadcastEmailValue['from'] | undefined,
    integrations: IntegrationType[] | null,
    integrationsLoading: boolean
): string | null {
    const senderIds = getSenderIds(from)
    if (senderIds.length === 0) {
        return null
    }
    if (!integrations) {
        return integrationsLoading ? 'Checking the email sender. Try again in a moment.' : SENDERS_LOAD_FAILED_ERROR
    }
    if (getMissingSenderIds(from, integrations).length > 0) {
        return DELETED_SENDER_ERROR
    }
    const allVerified = senderIds.every(
        (id) =>
            integrations.find((integration) => integration.kind === 'email' && integration.id === id)?.config
                ?.verified === true
    )
    return allVerified ? null : UNVERIFIED_SENDER_MESSAGE
}

export function getSenderIds(from: BroadcastEmailValue['from'] | undefined): number[] {
    if (from?.integrationIds?.length) {
        return from.integrationIds
    }
    return from?.integrationId ? [from.integrationId] : []
}

export function getMissingSenderIds(
    from: BroadcastEmailValue['from'] | undefined,
    integrations: IntegrationType[]
): number[] {
    return getSenderIds(from).filter(
        (id) => !integrations.some((integration) => integration.kind === 'email' && integration.id === id)
    )
}

function messageAction(
    channel: BroadcastChannel,
    values: { email: BroadcastEmailValue; emailSettings?: BroadcastEmailSettings; push?: BroadcastPushValue },
    existing?: Record<string, any>
): Record<string, any> {
    if (channel === 'push') {
        const settings = values.emailSettings
        const config = existing?.type === BROADCAST_MESSAGE_ACTION_TYPES.push ? existing.config : {}
        return {
            ...(existing?.type === BROADCAST_MESSAGE_ACTION_TYPES.push
                ? existing
                : {
                      created_at: 0,
                      updated_at: 0,
                      // Step-level settings such as conditions do not depend on the channel.
                      ...existing,
                      id: existing?.id ?? PUSH_ACTION_ID,
                      name: 'Send push',
                      description: 'The broadcast push notification.',
                  }),
            type: BROADCAST_MESSAGE_ACTION_TYPES.push,
            config: {
                ...config,
                template_id: 'template-native-push',
                message_category_id: settings?.messageCategoryId ?? undefined,
                message_category_type: settings?.messageCategoryType ?? undefined,
                inputs: pushInputs(values.push ?? DEFAULT_BROADCAST_PUSH, config?.inputs),
            },
        }
    }
    if (existing?.type === 'function_email') {
        return {
            ...existing,
            config: {
                ...existing.config,
                ...emailSettingsConfig(values.emailSettings),
                inputs: {
                    ...existing.config?.inputs,
                    email: { ...existing.config?.inputs?.email, value: values.email },
                },
            },
        }
    }
    return {
        created_at: 0,
        updated_at: 0,
        ...existing,
        id: existing?.id ?? EMAIL_ACTION_ID,
        type: 'function_email',
        name: 'Send email',
        description: 'The broadcast email.',
        config: {
            template_id: 'template-email',
            ...emailSettingsConfig(values.emailSettings),
            inputs: {
                email: { value: values.email },
            },
        },
    }
}

const MESSAGE_ACTION_TYPES = Object.values(BROADCAST_MESSAGE_ACTION_TYPES)

// Serializes the wizard state into the HogFlow the broadcast is stored as: a batch trigger
// (the audience), one email or push action, and an exit node.
export function buildBroadcastPayload(values: {
    name: string
    audienceProperties: AnyPropertyFilter[]
    goalEnabled: boolean
    conversion: HogFlowConversionApi
    email: BroadcastEmailValue
    emailRateLimit: HogFlowEmailSendingRateLimitApi | null
    emailSettings?: BroadcastEmailSettings
    channel?: BroadcastChannel
    push?: BroadcastPushValue
    // Left out of the payload when undefined: the API clears tags on an empty list, so only a
    // caller that carries the wizard's tags state may write them.
    tags?: string[]
    broadcast?: HogFlowApi | null
    // Undefined leaves any A/B test as saved. Null removes it.
    abTest?: BroadcastABTest | null
}): Record<string, any> {
    const payload = buildBroadcastSteps(values)
    if (values.abTest === undefined || (values.abTest === null && !payload.actions.some(isABTestStep))) {
        return payload
    }
    return { ...payload, ...abTestSteps(payload.actions, values) }
}

const AB_TEST_ACTION_ID = 'ab_test_node'
const VARIANT_B_ACTION_ID = 'email_b'

function isABTestStep(action: Record<string, any>): boolean {
    return action.type === 'ab_test'
}

// Rebuilds the steps around variant A: trigger, test, one email per variant, exit. Without a test, trigger, email, exit.
function abTestSteps(
    actions: Record<string, any>[],
    values: Parameters<typeof buildBroadcastSteps>[0] & { abTest?: BroadcastABTest | null }
): { actions: Record<string, any>[]; edges: Record<string, any>[] } {
    const variantBId = values.broadcast ? abTestVariantAction(values.broadcast, 1)?.id : undefined
    const trigger = actions.find((action) => action.type === 'trigger')!
    const exit = actions.find((action) => action.type === 'exit')!
    const variantA = actions.find((action) => MESSAGE_ACTION_TYPES.includes(action.type) && action.id !== variantBId)!
    const toExit = (from: string): Record<string, any> => ({ from, to: exit.id, type: 'continue' })
    if (!values.abTest) {
        return {
            actions: [trigger, variantA, exit],
            edges: [{ from: trigger.id, to: variantA.id, type: 'continue' }, toExit(variantA.id)],
        }
    }
    const { abTest } = values
    const existingTest = actions.find(isABTestStep)
    // A goal saved on the test, such as one set over the API, stays until the broadcast's own goal is edited.
    const keepSavedGoal =
        hasABTestGoal(existingTest?.config?.goal) &&
        (!values.goalEnabled || objectsEqual(values.conversion, values.broadcast?.conversion ?? null))
    const test = {
        created_at: 0,
        updated_at: 0,
        id: AB_TEST_ACTION_ID,
        name: 'A/B test',
        description: 'Splits the audience between the two variants.',
        ...existingTest,
        type: 'ab_test',
        config: {
            ...existingTest?.config,
            arms: [
                { key: 'control', weight: 50 },
                { key: 'test', weight: 50 },
            ],
            metric: abTest.metric,
            ...(abTest.metric === 'conversion' && !keepSavedGoal ? { goal: values.conversion } : {}),
            mode: abTest.mode,
            deadline_hours: abTest.deadlineHours ?? undefined,
        },
    }
    // Variant B sends from the same sender to the same people as variant A.
    const variantB = {
        ...messageAction(
            'email',
            { ...values, email: { ...abTest.email, from: values.email.from, to: values.email.to } },
            // A new variant B copies variant A's step, so it keeps settings such as sensitive and click tracking.
            actions.find((action) => action.id === variantBId) ?? { ...variantA, id: VARIANT_B_ACTION_ID }
        ),
        name: 'Variant B',
    } as Record<string, any>
    return {
        actions: [trigger, test, variantA, variantB, exit],
        edges: [
            { from: trigger.id, to: test.id, type: 'continue' },
            { from: test.id, to: variantA.id, type: 'branch', index: 0 },
            { from: test.id, to: variantB.id, type: 'branch', index: 1 },
            toExit(variantA.id),
            toExit(variantB.id),
        ],
    }
}

function buildBroadcastSteps(values: Parameters<typeof buildBroadcastPayload>[0]): Record<string, any> {
    const existing = values.broadcast
    const channel = values.channel ?? 'email'
    // The email sending limit means nothing to a push send.
    const emailRateLimit = channel === 'email' ? values.emailRateLimit : null
    if (existing) {
        // A saved broadcast keeps its own steps: its ids, names and any setting the wizard does not manage
        // survive, such as step conditions or a test-account exclusion on a workflow moved to broadcasts.
        // origin_product and the exit condition stay as they were. A channel switch replaces the message
        // step under the same id, so the edges still hold.
        const variantBId = abTestVariantAction(existing, 1)?.id
        return {
            name: values.name,
            ...(values.tags !== undefined ? { tags: values.tags } : {}),
            conversion: values.goalEnabled ? values.conversion : null,
            email_sending_rate_limit: emailRateLimit,
            actions: (existing.actions as Record<string, any>[]).map((action) =>
                action.type === 'trigger'
                    ? {
                          ...action,
                          config: {
                              ...action.config,
                              filters: { ...action.config?.filters, properties: values.audienceProperties },
                          },
                      }
                    : MESSAGE_ACTION_TYPES.includes(action.type) && action.id !== variantBId
                      ? messageAction(channel, values, action)
                      : action
            ),
            edges: existing.edges,
        }
    }
    const message = messageAction(channel, values)
    return {
        origin_product: 'broadcasts',
        status: 'draft',
        name: values.name,
        ...(values.tags !== undefined ? { tags: values.tags } : {}),
        exit_condition: 'exit_only_at_end',
        conversion: values.goalEnabled ? values.conversion : null,
        email_sending_rate_limit: emailRateLimit,
        actions: [
            {
                id: TRIGGER_ACTION_ID,
                type: 'trigger',
                name: 'Audience',
                description: 'People this broadcast is sent to.',
                created_at: 0,
                updated_at: 0,
                config: {
                    type: 'batch',
                    filters: { properties: values.audienceProperties },
                },
            },
            message,
            {
                id: EXIT_ACTION_ID,
                type: 'exit',
                name: 'Exit',
                description: 'Broadcast sent.',
                created_at: 0,
                updated_at: 0,
                config: { reason: 'Broadcast sent' },
            },
        ],
        edges: [
            { from: TRIGGER_ACTION_ID, to: message.id, type: 'continue' },
            { from: message.id, to: EXIT_ACTION_ID, type: 'continue' },
        ],
    }
}

function prefilledEmailUnchanged(prefilled: BroadcastEmailValue, current: BroadcastEmailValue): boolean {
    return (
        prefilled.subject === current.subject &&
        (prefilled.preheader ?? '') === (current.preheader ?? '') &&
        prefilled.html === current.html &&
        prefilled.text === current.text
    )
}
