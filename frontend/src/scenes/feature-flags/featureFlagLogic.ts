import { CronExpressionParser } from 'cron-parser'
import {
    MakeLogicType,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    isBreakpoint,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
    sharedListeners,
} from 'kea'
import type { BreakPointFunction } from 'kea'
import { DeepPartialMap, ValidationErrorType, forms } from 'kea-forms'
import type { DeepPartial, FieldName } from 'kea-forms'
import { loaders } from 'kea-loaders'
import { beforeUnload, combineUrl, router, urlToAction } from 'kea-router'
import type { LocationChangedPayload } from 'kea-router/lib/types'
import { CombinedLocation } from 'kea-router/lib/utils'
import posthog from 'posthog-js'

import api, { PaginatedResponse, isAbortError } from 'lib/api'
import { isAccessDeniedError, isApprovalRequiredError, isRollbackReasonRequiredError } from 'lib/api-error'
import { handleApprovalRequired } from 'lib/approvals/utils'
import { ACTIVITY_SEARCH_PARAM } from 'lib/components/ActivityLog/activityLogLogic'
import { tryShowMCPHint } from 'lib/components/MCPHint/mcpHintLogic'
import { SetupTaskId, globalSetupLogic } from 'lib/components/ProductSetup'
import { FEATURE_FLAGS } from 'lib/constants'
import { describeCron, nextCronOccurrence } from 'lib/cron'
import { Dayjs, dayjs } from 'lib/dayjs'
import { scrollToFormError } from 'lib/forms/scrollToFormError'
import { ToastButton, lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic as enabledFeaturesLogic } from 'lib/logic/featureFlagLogic'
import { trackedActionToUrl } from 'lib/logic/scenes/trackedActionToUrl'
import { deleteWithUndo } from 'lib/utils/deleteWithUndo'
import { stringifyWithBigInts } from 'lib/utils/json'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { objectsEqual } from 'lib/utils/objects'
import { capitalizeFirstLetter, humanList, slugify } from 'lib/utils/strings'
import { showApprovalRequiredToast } from 'scenes/approvals/ApprovalRequiredBanner'
import { dispatchChangeRequestCreated } from 'scenes/approvals/utils'
import { experimentLogic } from 'scenes/experiments/experimentLogic'
import {
    FeatureFlagsTab,
    carriedListFilterParams,
    featureFlagsLogic,
    isFeatureFlagsTab,
    listFilterParamsFromCarried,
} from 'scenes/feature-flags/featureFlagsLogic'
import { projectLogic } from 'scenes/projectLogic'
import { Scene } from 'scenes/sceneTypes'
import { NEW_SURVEY, NewSurvey, SURVEY_CREATED_SOURCE } from 'scenes/surveys/constants'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SIDE_PANEL_CONTEXT_KEY, SidePanelSceneContext } from '~/layout/navigation-3000/sidepanel/types'
import { deleteFromTree, refreshTreeItem } from '~/layout/panel-layout/ProjectTree/projectTreeLogic'
import { groupsModel } from '~/models/groupsModel'
import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'
import {
    AccessControlLevel,
    ActivityScope,
    AvailableFeature,
    Breadcrumb,
    CohortPropertyFilter,
    CohortType,
    EarlyAccessFeatureType,
    FeatureFlagBucketingIdentifier,
    FeatureFlagEvaluationRuntime,
    FeatureFlagGroupType,
    FeatureFlagStatus,
    FeatureFlagType,
    FeatureFlagWithV1Config,
    FilterLogicalOperator,
    InsightModel,
    JsonType,
    MultivariateFlagOptions,
    MultivariateFlagVariant,
    NewEarlyAccessFeatureType,
    OrganizationFeatureFlag,
    ProjectTreeRef,
    PropertyFilterType,
    PropertyOperator,
    RecordingUniversalFilters,
    RecurrenceInterval,
    ScheduledChangeOperationType,
    ScheduledChangeRequestState,
    ScheduledChangeType,
    Survey,
    SurveyQuestionType,
} from '~/types'

import { cohortsList, cohortsRetrieve } from 'products/cohorts/frontend/generated/api'
import { cohortsActivityRetrieve } from 'products/cohorts/frontend/generated/api'
import type { CohortApi } from 'products/cohorts/frontend/generated/api.schemas'
import { NEW_EARLY_ACCESS_FEATURE } from 'products/early_access_features/frontend/earlyAccessFeatureLogic'
import { percentageDistribution } from 'products/experiments/frontend/utils'
import { deletedCohortFilters, withCohortAnnotationsFrom } from 'products/feature_flags/frontend/deletedCohortFilters'
import {
    FeatureFlagConfigFormat,
    featureFlagConfigFormat,
    featureFlagDeleteOptions,
    isRulesV2EditableConfig,
    isV1FeatureFlagConfig,
    reloadIfStaleRowVersion,
    rowVersionToken,
} from 'products/feature_flags/frontend/featureFlagConfigFormat'
import { forgetFlagLookup } from 'products/feature_flags/frontend/featureFlagSummaryLogic'
import { TEMPLATE_NAMES } from 'products/feature_flags/frontend/featureFlagTemplateConstants'
import {
    featureFlagsCopyFlagsCreate,
    featureFlagsCopyFlagsDependencyRequirementsCreate,
    featureFlagsCreateStaticCohortForFlagCreate,
    featureFlagsList,
    featureFlagsRetrieve,
    featureFlagsStatusRetrieve,
} from 'products/feature_flags/frontend/generated/api'
import type {
    CopyFlagsDependencyRequirementsResponseApi,
    FeatureFlagStatusResponseApi,
} from 'products/feature_flags/frontend/generated/api.schemas'
import {
    RollbackReasonAnswer,
    RollbackReasonRequestFields,
    rollbackReasonRequestFields,
} from 'products/feature_flags/frontend/rollbackReason'
import { openRollbackReasonDialog } from 'products/feature_flags/frontend/rollbackReasonDialog'
import {
    captureMessageAudienceClicked,
    cohortAudienceProperties,
    messageAudienceAccessDisabledReason,
    messageAudienceUrl,
} from 'products/workflows/frontend/MessageAudience/messageAudience'

import type { CopyFlagsResponseApi } from '../../../../products/feature_flags/frontend/generated/api.schemas'
import type { FeatureFlagsSet } from '../../lib/logic/featureFlagLogic'
import type { ProductIntentProperties } from '../../lib/utils/product-intents'
import type { Noun } from '../../models/groupsModel'
import type { Node } from '../../queries/schema/schema-general'
import type {
    AnyPropertyFilter,
    Experiment,
    FeatureFlagFilters,
    MinimalEarlyAccessFeatureType,
    OrganizationType,
    SidePanelTab,
    TeamBasicType,
    TeamPublicType,
    TeamType,
    UserBasicType,
    UserType,
} from '../../types'
import { organizationLogic } from '../organizationLogic'
import { teamLogic } from '../teamLogic'
import { defaultEvaluationContextsLogic } from './defaultEvaluationContextsLogic'
import type { DefaultEvaluationContextsResponse } from './defaultEvaluationContextsLogic'
import { defaultReleaseConditionsLogic, resolveDefaultReleaseConditions } from './defaultReleaseConditionsLogic'
import type { DefaultReleaseConditionsResponse } from './defaultReleaseConditionsLogic'
import { uniformAggregationGroupTypeIndex } from './defaultReleaseConditionsUtils'
import { FeatureFlagArchivedSource, reportFeatureFlagArchived } from './featureFlagArchiveDialog'
import { checkFeatureFlagConfirmation } from './featureFlagConfirmationLogic'
import type { FlagIntent } from './featureFlagIntentWarningLogic'
import { confirmFeatureFlagKeyChange } from './featureFlagKeyChangeDialog'
import { featureFlagReleaseConditionsLogic } from './featureFlagReleaseConditionsLogic'
import { MAX_VARIANTS } from './featureFlagRulesV2Draft'
import {
    ProjectSelectOption,
    aggregateCopyResponse,
    errorMessageFrom,
    projectSelectOptions,
} from './flagSelectionLogic'
import { PropertySelectError, getConditionSetErrors } from './propertySelectErrorMessages'
import {
    ScheduleOccurrence,
    expandScheduleOccurrences,
    hasDeniedApprovalRequest,
    isSchedulePaused,
} from './scheduleOccurrences'
import { flagToggleKey, updateFlagActiveInProject } from './updateFlagActiveInProject'

const BROADCAST_COHORT_POLL_MS = 2000
const BROADCAST_COHORT_WAIT_MS = 60_000
const BROADCAST_COHORT_PAGE_SIZE = 20
// A flag cohort is a snapshot, so reuse it only while it still reflects who has the flag now.
const REUSABLE_FLAG_COHORT_MAX_AGE_MS = 60 * 60 * 1000
// insert_cohort_from_feature_flag stops at a 4-hour soft limit, so a cohort still calculating after that is stuck.
const FLAG_COHORT_MAX_FILL_MS = 4 * 60 * 60 * 1000
// pinned: sent as the broadcast's entry_source and the click event's source, so renaming it splits the history
const FLAG_BROADCAST_SOURCE = 'feature_flag'
// pinned: the toast offered when a save turns a flag on for everyone
const FLAG_LIVE_BROADCAST_SOURCE = 'feature_flag_live'
export const FINDING_FLAG_PEOPLE_MESSAGE = 'Finding the people who have this flag…'

function flagCohortNamePrefix(flagKey: string): string {
    // Matches the name that create_static_cohort_for_flag gives its cohort. Renaming it there stops reuse here.
    return `Users with feature flag ${flagKey} enabled at`
}

function reusableFlagCohorts(
    cohorts: CohortApi[],
    flag: Pick<FeatureFlagType, 'key' | 'updated_at'>,
    userUuid: string,
    now: number
): CohortApi[] {
    // A cohort made before the flag's last save can hold people the current conditions no longer match.
    if (!flag.updated_at) {
        return []
    }
    const flagUpdatedAt = new Date(flag.updated_at).getTime()
    const prefix = `${flagCohortNamePrefix(flag.key)} `
    const reusable = cohorts.filter(
        (cohort) =>
            !!cohort.name?.startsWith(prefix) &&
            // Any project member can create a cohort with this name, so only the current user's own snapshot is trusted.
            cohort.created_by?.uuid === userUuid &&
            cohort.is_static === true &&
            !cohort.deleted &&
            cohort.errors_calculating === 0 &&
            !!cohort.created_at &&
            new Date(cohort.created_at).getTime() >= flagUpdatedAt &&
            // A cohort still filling shares its running scan, so a later click doesn't start a second one.
            now - new Date(cohort.created_at).getTime() <
                (cohort.is_calculating ? FLAG_COHORT_MAX_FILL_MS : REUSABLE_FLAG_COHORT_MAX_AGE_MS)
    )
    reusable.sort((a, b) => new Date(b.created_at as string).getTime() - new Date(a.created_at as string).getTime())
    return reusable
}

async function flagCohortWasEdited(projectId: string, cohortId: number): Promise<boolean> {
    // Creating and filling the snapshot logs no activity, so any entry means someone edited its people by hand.
    // When the history can't be read, a fresh snapshot is the safe choice.
    try {
        const { results } = await cohortsActivityRetrieve(projectId, cohortId, { limit: 1 })
        return results.length > 0
    } catch {
        return true
    }
}

/** Why a broadcast to this flag's audience would reach no one, if it would. */
export function broadcastNoOneReason(
    flag: Pick<FeatureFlagType, 'deleted' | 'archived' | 'active' | 'filters'> | null | undefined
): string | undefined {
    if (flag?.deleted) {
        return 'This flag is deleted'
    }
    if (flag?.archived) {
        return 'This flag is archived, so no one has it. Unarchive and enable it first.'
    }
    if (!flag?.active) {
        return 'This flag is disabled, so no one has it. Enable it first.'
    }
    // The cohort task skips group-targeted flags, so their cohort stays empty.
    if (flag.filters?.aggregation_group_type_index != null) {
        return 'This flag targets groups, not people, so there is no one to email.'
    }
    return undefined
}

function isOnForEveryone(flag: Pick<FeatureFlagType, 'active' | 'filters'> | null | undefined): boolean {
    if (!flag?.active || !isV1FeatureFlagConfig(flag.filters) || flag.filters.multivariate) {
        return false
    }
    // The matcher checks enrollment before release conditions, so a person who opted out never reaches them.
    if (flag.filters.feature_enrollment || flag.filters.super_groups?.length) {
        return false
    }
    const flagAggregation = flag.filters.aggregation_group_type_index ?? null
    // A set that aggregates by group matches only requests that carry that group, so it can't cover everyone.
    const reachesEveryPerson = (group: FeatureFlagGroupType): boolean =>
        !group.properties?.length &&
        (group.aggregation_group_type_index === undefined ? flagAggregation : group.aggregation_group_type_index) ===
            null
    const groups = flag.filters.groups ?? []
    if (!flag.filters.early_exit) {
        return groups.some((group) => reachesEveryPerson(group) && (group.rollout_percentage ?? 100) === 100)
    }
    // With early exit, a person who matches a set's properties but falls outside its rollout stops there
    // with no match, so a partial set ahead of the untargeted one leaves some people without the flag.
    for (const group of groups) {
        if ((group.rollout_percentage ?? 100) !== 100) {
            return false
        }
        if (reachesEveryPerson(group)) {
            return true
        }
    }
    return false
}

/** True when this save is the one that turned the flag on for everyone, so the launch is worth announcing. */
export function flagWentLive(
    before: Pick<FeatureFlagType, 'id' | 'active' | 'filters'> | null | undefined,
    after: Pick<FeatureFlagType, 'deleted' | 'archived' | 'active' | 'filters'>
): boolean {
    // A never-saved baseline holds the form's starting config, which no one has received yet.
    const savedBefore = before?.id != null ? before : null
    return isOnForEveryone(after) && !broadcastNoOneReason(after) && !isOnForEveryone(savedBefore)
}

function liveFlagToastOptions(
    before: FeatureFlagType | null,
    after: FeatureFlagType,
    cohortCreationEnabled: boolean
): { button: ToastButton; toastId: string } | undefined {
    const flagId = after.id
    if (
        flagId === null ||
        !cohortCreationEnabled ||
        messageAudienceAccessDisabledReason() ||
        !flagWentLive(before, after)
    ) {
        return undefined
    }
    const button: ToastButton = {
        label: "Tell people it's live",
        dataAttr: 'feature-flag-live-broadcast',
        action: () => {
            // The toast outlives the logic that showed it: a create redirects from the 'new' key to the saved ID,
            // and leaving the page unmounts the logic. Bind to the saved ID and hold it mounted for the whole search.
            const logic = featureFlagLogic({ id: flagId })
            const unmount = logic.mount()
            // A search started from the flag's menu is still running. A second one could pass the same reuse
            // check and fill a second cohort.
            if (logic.values.broadcastCohortLoading) {
                unmount()
                return
            }
            void logic.asyncActions.findOrCreateBroadcastCohort(FLAG_LIVE_BROADCAST_SOURCE).finally(unmount)
        },
    }
    // Toasts with the same message share an id and a visible one swallows the next, which would drop this button.
    return { button, toastId: `feature-flag-live-${flagId}` }
}

const COHORT_REFUSAL_ERROR_CODES = new Set([
    'behavioral_cohort_found',
    'realtime_cohort_not_ready',
    'cohort_does_not_exist',
])

function reportFailedToCreateFeatureFlagWithCohort(code: string, detail: string): void {
    posthog.capture('failed to create feature flag with cohort', { detail, code })
}

function reportFeatureFlagCopyFailure(error: string): void {
    posthog.capture('feature flag copy failure', { error })
}

function reportFeatureFlagScheduleSuccess(): void {
    posthog.capture('feature flag scheduled')
}

// A flag opened from the list arrives through refreshFeatureFlag, not loadFeatureFlag.
// Clicking Edit loads the flag again. The cache entry limits the event to one capture per mount.
function reportFlagWithDeletedCohortLoaded(featureFlag: FeatureFlagType | null, cache: Record<string, any>): void {
    if (!featureFlag?.id || cache.hasCapturedDeletedCohortLoad) {
        return
    }
    const filters = deletedCohortFilters(featureFlag.filters)
    if (filters.length === 0) {
        return
    }
    cache.hasCapturedDeletedCohortLoad = true
    posthog.capture('feature flag with deleted cohort loaded', {
        active: featureFlag.active,
        archived: featureFlag.archived,
        deleted: featureFlag.deleted,
        deleted_cohort_count: filters.length,
    })
}

// A collapsed condition-set panel renders none of its children, so an inline release-condition
// error has no element to render into and `scrollToFormError` has nothing to scroll to. Open every
// set that holds a blocking error before the scroll runs.
function openConditionSets(flagId: string, conditionSetErrors: { index: number }[]): void {
    const releaseConditionsLogic = featureFlagReleaseConditionsLogic.findMounted({ id: flagId })
    if (!releaseConditionsLogic) {
        return
    }
    for (const { index } of conditionSetErrors) {
        const sortKey = releaseConditionsLogic.values.filters.groups[index]?.sort_key
        if (sortKey) {
            releaseConditionsLogic.actions.openCondition(sortKey)
        }
    }
}

const VALID_INTENTS: FlagIntent[] = ['local-eval', 'first-page-load']

const TAB_SEARCH_PARAM = 'tab'

export function hasDirectFlagDependency(featureFlag: FeatureFlagType): boolean {
    const groups = featureFlag.filters?.groups
    if (!Array.isArray(groups)) {
        return false
    }

    return groups.some((group) => {
        if (!group || typeof group !== 'object') {
            return false
        }
        const properties = group.properties
        return (
            Array.isArray(properties) &&
            properties.some(
                (property) => !!property && typeof property === 'object' && property.type === PropertyFilterType.Flag
            )
        )
    })
}

export function dependencyActionLabel(
    loading: boolean,
    req: CopyFlagsDependencyRequirementsResponseApi | null
): string {
    if (loading || !req) {
        return 'Copy dependencies: Checking'
    }

    if (req.can_copy_dependencies) {
        return `Copy dependencies: ${req.copied_dependency_keys.length} missing`
    }

    if (req.warnings.length > 0) {
        return 'Copy dependencies: Unavailable'
    }

    return 'Copy dependencies: Already satisfied'
}

export function dependencyDisabledReason(
    loading: boolean,
    req: CopyFlagsDependencyRequirementsResponseApi | null
): string | undefined {
    if (loading || !req) {
        return 'Checking dependency availability'
    }

    return req.can_copy_dependencies ? undefined : req.reason
}

export function hasStaticCohortDependency(featureFlag: FeatureFlagType, cohorts: CohortType[]): boolean {
    const staticCohortIds = new Set(cohorts.filter((cohort) => cohort.is_static).map((cohort) => cohort.id))
    const groups = featureFlag.filters?.groups
    if (!Array.isArray(groups)) {
        return false
    }

    return groups.some((group) => {
        if (!group || typeof group !== 'object' || !Array.isArray(group.properties)) {
            return false
        }

        return group.properties.some((property) => {
            return (
                !!property &&
                typeof property === 'object' &&
                property.type === PropertyFilterType.Cohort &&
                staticCohortIds.has(property.value)
            )
        })
    })
}

const COPY_DEPENDENCY_REQUIREMENTS_UNAVAILABLE: CopyFlagsDependencyRequirementsResponseApi = {
    can_copy_dependencies: false,
    dependency_count: 0,
    copied_dependency_keys: [],
    reused_dependency_keys: [],
    warnings: ['Unable to check dependency availability. Try again or copy this flag without dependencies.'],
    reason: 'Unable to check dependency availability. Try again or copy this flag without dependencies.',
}

function parseUrlIntent(): FlagIntent | undefined {
    const raw = router.values.searchParams.intent
    return VALID_INTENTS.includes(raw) ? (raw as FlagIntent) : undefined
}

/** Apply the intent from the URL param (idempotent — no-ops if already applied). */
function maybeApplyUrlIntent(
    values: { urlIntentApplied: boolean; featureFlag: FeatureFlagType },
    actions: {
        setFlagIntent: (intent: FlagIntent) => void
        applyUrlIntent: () => void
        setFeatureFlag: (flag: FeatureFlagType) => void
    }
): void {
    if (values.urlIntentApplied) {
        return
    }
    const intent = parseUrlIntent()
    if (!intent) {
        return
    }
    actions.setFlagIntent(intent)
    actions.applyUrlIntent()
    if (intent === 'local-eval') {
        actions.setFeatureFlag({
            ...values.featureFlag,
            evaluation_runtime: FeatureFlagEvaluationRuntime.SERVER,
            ensure_experience_continuity: false,
        })
    }
    // 'first-page-load' applies no presets — it only surfaces warnings via featureFlagIntentWarningLogic
}

type FlagType = 'boolean' | 'multivariate' | 'remote_config'

// Paired schedule presets create two complementary enable/disable schedules in one action.
// The backend has no concept of "paired" — this is a frontend convenience.
export type PairedPresetKey = 'business_hours' | 'weekdays_only' | 'custom_pair'

interface PairedPresetDefinition {
    label: string
    description: string
    enableCron: string
    disableCron: string
}

/**
 * Schedule pickers operate on the browser's wall clock, but users expect the time they enter
 * to be interpreted in the project's timezone (shown via `ScheduleTimezoneHint`).
 *
 * These helpers convert between the browser-local Dayjs used by the calendar and the
 * project-timezone UTC ISO string stored on the backend, keeping the displayed wall clock
 * identical in both directions.
 */
export function scheduleDateToProjectTzISO(localDayjs: Dayjs, timezone: string): string {
    // Reinterpret the wall clock as being in the project timezone, then emit as UTC.
    return localDayjs.tz(timezone, true).toISOString()
}

export function scheduleDateFromStoredISO(isoString: string, timezone: string): Dayjs {
    // Convert the stored UTC moment to the project timezone, then present that wall clock
    // as a browser-local Dayjs so the calendar renders the same values the user picked.
    // Sub-second precision is preserved so end-of-day sentinels (.999 ms) round-trip unchanged.
    return dayjs(dayjs.utc(isoString).tz(timezone).format('YYYY-MM-DDTHH:mm:ss.SSS'))
}

// Returns the first cron match after now, or on or after `fromDay` when that day is later, or null for an invalid cron.
// `fromDay` is a browser-local Dayjs whose wall clock shows project time, so `.tz(timezone, true)` reinterprets it.
// Searching from a previously computed run would skip the first match after a second cron edit.
export function nextCronRunDate(cron: string, timezone: string, fromDay: Dayjs | null): Dayjs | null {
    const now = new Date()
    // Step back 1 ms so that a match at exactly midnight of the picked day counts.
    const dayStart = fromDay?.startOf('day').tz(timezone, true).subtract(1, 'millisecond').toDate()
    const nextDate = nextCronOccurrence(cron, timezone, dayStart && dayStart > now ? dayStart : now)
    return nextDate ? scheduleDateFromStoredISO(nextDate.toISOString(), timezone) : null
}

// Order scheduled changes by their `scheduled_at` time, soonest first. `scheduled_at` holds the
// next occurrence for recurring changes too, so it is a uniform sort key across all change types.
// Unparseable/missing dates sort last; ties break by `id` (creation order) for a stable order.
export function byScheduledAt(a: ScheduledChangeType, b: ScheduledChangeType): number {
    const epoch = (sc: ScheduledChangeType): number => {
        if (!sc.scheduled_at) {
            return Number.POSITIVE_INFINITY
        }
        const ms = dayjs(sc.scheduled_at).valueOf()
        return Number.isNaN(ms) ? Number.POSITIVE_INFINITY : ms
    }
    return epoch(a) - epoch(b) || a.id - b.id
}

// Order executed changes by `executed_at`, most recently executed first, so the history reads as a
// real execution timeline even when execution is delayed. Unparseable/missing dates sort last; ties
// break by `id` (creation order) for a stable order.
export function byExecutedAt(a: ScheduledChangeType, b: ScheduledChangeType): number {
    const epoch = (sc: ScheduledChangeType): number => {
        if (!sc.executed_at) {
            return Number.NEGATIVE_INFINITY
        }
        const ms = dayjs(sc.executed_at).valueOf()
        return Number.isNaN(ms) ? Number.NEGATIVE_INFINITY : ms
    }
    return epoch(b) - epoch(a) || b.id - a.id
}

// A one-time schedule whose approval request was rejected or expired will never apply: the
// applier skips it at fire time. It reads as terminal in the UI and sorts with history.
// Recurring schedules are excluded because each occurrence is re-gated with a fresh request.
export function isScheduleDeniedApproval(sc: ScheduledChangeType): boolean {
    return !sc.is_recurring && !sc.recurrence_interval && !sc.cron_expression && hasDeniedApprovalRequest(sc)
}

export const PAIRED_PRESETS: Record<Exclude<PairedPresetKey, 'custom_pair'>, PairedPresetDefinition> = {
    business_hours: {
        label: 'Business hours',
        description: 'Enable at 9:00 AM and disable at 5:00 PM, Monday through Friday',
        enableCron: '0 9 * * 1-5',
        disableCron: '0 17 * * 1-5',
    },
    weekdays_only: {
        label: 'Weekdays only',
        description: 'Enable at midnight Monday and disable at end of day Friday',
        enableCron: '0 0 * * 1',
        disableCron: '59 23 * * 5',
    },
}

/** Resolution state of the schedule creation form: unknown while schedules first load,
 * then collapsed behind a button when the flag already has a plan to read. */
export type ScheduleFormState = 'loading' | 'collapsed' | 'expanded'

export type ScheduleFlagPayload = Pick<FeatureFlagWithV1Config, 'filters' | 'active'> & {
    variants?: MultivariateFlagVariant[]
    payloads?: Record<string, any>
}

export type VariantError = {
    key: string | undefined
}

/** Another flag in the project that uses the key typed in the form. */
export interface FeatureFlagKeyConflict {
    key: string
    existingFlagId: number
    existingFlagKey: string
    /** False when the keys differ only by letter case. The backend rejects only exact matches. */
    exact: boolean
}

export interface DependentFlag {
    id: number
    key: string
    name: string
}

export const NEW_FLAG: FeatureFlagWithV1Config = {
    id: null,
    created_at: null,
    updated_at: null,
    key: '',
    name: '',
    filters: {
        groups: [{ properties: [], rollout_percentage: 0, variant: null }],
        multivariate: null,
        payloads: {},
    },
    deleted: false,
    active: true,
    archived: false,
    created_by: null,
    ensure_experience_continuity: false,
    experiment_set: null,
    experiment_set_metadata: null,
    features: [],
    surveys: null,
    can_edit: true,
    user_access_level: AccessControlLevel.Editor,
    tags: [],
    evaluation_contexts: [],
    is_remote_configuration: false,
    has_encrypted_payloads: false,
    status: 'ACTIVE',
    version: 0,
    last_modified_by: null,
    evaluation_runtime: FeatureFlagEvaluationRuntime.ALL,
    bucketing_identifier: null,
}
const NEW_VARIANT = {
    key: '',
    name: '',
    rollout_percentage: 0,
}
const EMPTY_MULTIVARIATE_OPTIONS: MultivariateFlagOptions = {
    variants: [
        {
            key: 'control',
            name: '',
            rollout_percentage: 50,
        },
        {
            key: 'test',
            name: '',
            rollout_percentage: 50,
        },
    ],
}

/** The `?key=` from a new-flag link, or null when it isn't a valid key. Code examples render it before save-time validation. */
export function prefilledFlagKey(value: unknown): string | null {
    const key = scalarParam(value) ?? ''
    return validateFeatureFlagKey(key) ? null : key
}

// The router JSON-decodes `[...]` and `{...}` params, and `String()` can throw on an object.
function scalarParam(value: unknown): string | null {
    return ['string', 'number', 'boolean'].includes(typeof value) ? String(value) : null
}

function variantsFromSearchParam(value: unknown): MultivariateFlagVariant[] {
    const raw = Array.isArray(value) ? value.map(scalarParam) : (scalarParam(value)?.split(',') ?? [])
    const keys = [...new Set(raw.map((key) => (key ?? '').trim()))]
        .filter((key) => !validateFeatureFlagVariantKey(key))
        .slice(0, MAX_VARIANTS)
    const percentages = percentageDistribution(keys.length)
    return keys.map((key, index) => ({ key, name: '', rollout_percentage: percentages[index] }))
}

const FLAG_DEPENDENCY_TIMEOUT_MS = 2000

// Only returns true when groups are present and ALL explicitly set to 0.
// In feature flags, null/undefined rollout_percentage means "serve to all" (100%), not 0%.
export function hasZeroRollout(filters: FeatureFlagType['filters'] | undefined | null): boolean {
    const groups = filters?.groups
    if (!groups || groups.length === 0) {
        return false
    }
    return groups.every((g) => g.rollout_percentage === 0)
}

// In feature flags, null/undefined rollout_percentage means "serve to all" (100%), so treat as active.
export function hasMultipleVariantsActive(filters: FeatureFlagType['filters'] | undefined | null): boolean {
    const variants = filters?.multivariate?.variants
    if (!variants) {
        return false
    }
    return variants.filter(({ rollout_percentage }) => rollout_percentage !== 0).length > 1
}

// Normalize a value into a valid feature flag key: spaces to dashes, strip invalid chars.
// fromTitleInput: when auto-filling from a name field, downcase and trim both ends.
// Direct key input preserves case and only trims the start (so users can can continue typing with spaces).
// Note that lowercase should not be enforced as users do use camelCase or UPPERCASE
export function slugifyFeatureFlagKey(
    value: string,
    { fromTitleInput = false }: { fromTitleInput?: boolean } = {}
): string {
    return slugify(value, { lowercase: fromTitleInput, trimBothEnds: fromTitleInput })
}

/** Check whether a string is a valid feature flag key. If not, a reason string is returned - otherwise undefined. */
export function validateFeatureFlagKey(key: string): string | undefined {
    return !key
        ? 'Please set a key'
        : key.length > 400
          ? 'Key must be 400 characters or less.'
          : !key.match?.(/^[a-zA-Z0-9_-]+$/)
            ? 'Only letters, numbers, hyphens (-) & underscores (_) are allowed.'
            : undefined
}

// Mirrors RESERVED_NEW_VARIANT_KEYS in products/feature_flags/backend/reserved_variant_keys.py.
const RESERVED_NEW_VARIANT_KEYS: readonly string[] = ['null', 'true', 'false']

/** Check whether a string is a valid variant key. If not, a reason string is returned - otherwise undefined.
 * Wider than flag keys: dots and slashes are allowed because variant keys often carry values SDKs consume
 * directly (e.g. model IDs like "provider/model-1.2"), and the API has always accepted them.
 * `savedKeys` are the saved flag's variant keys. A reserved key passes when the saved flag already has it. */
export function validateFeatureFlagVariantKey(key: string, savedKeys: readonly string[] = []): string | undefined {
    return !key
        ? 'Please set a key'
        : key.length > 400
          ? 'Key must be 400 characters or less.'
          : !key.match?.(/^[a-zA-Z0-9_\-./]+$/)
            ? 'Only letters, numbers, hyphens (-), underscores (_), dots (.) & slashes (/) are allowed.'
            : RESERVED_NEW_VARIANT_KEYS.includes(key) && !savedKeys.includes(key)
              ? `The key "${key}" is reserved. Choose another key.`
              : undefined
}

function getVariantRolloutSum(variants: MultivariateFlagVariant[] = []): number {
    return variants.reduce((sum, { rollout_percentage }) => sum + (rollout_percentage || 0), 0)
}

// Absorbs float drift (0.01/64.04/35.95 adds up to 100.00000000000001) while staying below the
// 0.01 this form can express. Mirrored by products/feature_flags/backend/variant_rollout.py.
export const ROLLOUT_SUM_TOLERANCE = 1e-9

/** Reason string when variant rollouts do not add up, otherwise undefined.
 * Boolean flags carry no variants and are exempt. */
export function validateVariantRolloutSum(variants?: MultivariateFlagVariant[]): string | undefined {
    if (!variants?.length) {
        return undefined
    }
    const rolloutSum = getVariantRolloutSum(variants)
    if (Math.abs(rolloutSum - 100) <= ROLLOUT_SUM_TOLERANCE) {
        return undefined
    }
    // Hides float artifacts (99.05000000000001), but stays finer than the tolerance above so a
    // rejected total never reads as exactly 100.
    const displayedSum = parseFloat(rolloutSum.toFixed(10))
    return `Percentage rollouts for variants must sum to 100 (currently ${displayedSum}).`
}

/** Reason string when the project requires flag tags and none are set, otherwise undefined. */
export function validateFeatureFlagTags(
    tags: string[] | undefined,
    { required, isNewFlag, hadTags }: { required: boolean; isNewFlag: boolean; hadTags: boolean }
): string | undefined {
    // Count named tags, not entries. `cleanTag` trims without dropping empties, so a `['']` would
    // otherwise pass here and be rejected by the server, which normalizes blanks away.
    if (!required || tags?.some((tag) => tag.trim().length > 0)) {
        return undefined
    }
    if (isNewFlag) {
        return 'Add at least one tag. This project requires new feature flags to be tagged.'
    }
    // Flags that predate the setting stay editable, so only block emptying one that already has tags.
    return hadTags ? 'Keep at least one tag. This project requires feature flags to stay tagged.' : undefined
}

function validatePayloadRequired(is_remote_configuration: boolean, payload?: JsonType): string | undefined {
    if (!is_remote_configuration) {
        return undefined
    }
    if (payload === undefined || payload === '') {
        return 'Payload is required for remote configuration flags.'
    }
    return undefined
}

/** The editor the flag scene mounts, if any; a document never reaches the editor of another config format. */
export type FeatureFlagEditorKind = 'v1' | 'rules_v2' | null

export interface FeatureFlagLogicProps {
    id: number | 'new' | 'link'
}

function dismissBroadcastProgress(cache: Record<string, any>): void {
    if (cache.broadcastToastId) {
        lemonToast.dismiss(cache.broadcastToastId)
        cache.broadcastToastId = null
    }
}

function isOnFeatureFlagPage(id: FeatureFlagLogicProps['id']): boolean {
    return removeProjectIdIfPresent(router.values.location.pathname) === urls.featureFlag(id)
}

// Leaving the flag page unmounts its logic, so the wait and its outcome avoid breakpoints and the logic's values.
async function waitForFlagCohort(projectId: string, cohortId: number): Promise<CohortApi> {
    const deadline = Date.now() + BROADCAST_COHORT_WAIT_MS
    // Each request gets what is left of the wait, so a stalled one cannot hold the toast past the deadline.
    const retrieve = async (): Promise<CohortApi> => {
        // A plain abort, because the API client passes AbortError through but wraps a TimeoutError.
        const controller = new AbortController()
        const timer = window.setTimeout(
            () => controller.abort(),
            Math.max(deadline - Date.now(), BROADCAST_COHORT_POLL_MS)
        )
        try {
            return await cohortsRetrieve(projectId, cohortId, { signal: controller.signal })
        } finally {
            window.clearTimeout(timer)
        }
    }
    let status = await retrieve()
    while (status.is_calculating && Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, BROADCAST_COHORT_POLL_MS))
        try {
            status = await retrieve()
        } catch (error) {
            if (isAbortError(error)) {
                return status
            }
            throw error
        }
    }
    return status
}

function showFlagCohortOutcome(
    cohort: CohortApi,
    flagId: FeatureFlagLogicProps['id'],
    flagKey: string,
    source: string,
    attemptId: string
): void {
    if (cohort.errors_calculating > 0) {
        lemonToast.error("Couldn't find the people who have this flag. Try again in a few minutes.")
        return
    }
    if (cohort.is_calculating) {
        lemonToast.info(
            'Still finding the people who have this flag. Send the broadcast from the cohort once it is ready.',
            {
                button: {
                    label: 'View cohort',
                    action: () => router.actions.push(urls.cohort(cohort.id)),
                },
            }
        )
        return
    }
    const broadcastUrl = messageAudienceUrl(
        {
            source,
            properties: cohortAudienceProperties(cohort),
            broadcastName: `${flagKey} announcement`,
        },
        'broadcast',
        attemptId
    )
    if (isOnFeatureFlagPage(flagId)) {
        router.actions.push(broadcastUrl)
        return
    }
    // The wait can outlast the visit, so don't pull someone off the page they moved to.
    lemonToast.success('The people who have this flag are ready for your broadcast.', {
        button: { label: 'Open broadcast', action: () => router.actions.push(broadcastUrl) },
    })
}

/**
 * Copies a just-created flag into the extra projects picked on the creation form.
 * Reports the per-project outcome itself and never throws: the flag already exists,
 * so a copy failure must not fail the save.
 */
async function copyNewFlagToAdditionalProjects(
    organizationId: string | null,
    flagKey: string,
    fromProjectId: number | null,
    selectedProjectIds: number[],
    teams: TeamBasicType[] | null | undefined
): Promise<void> {
    const targetProjectIds = selectedProjectIds.filter((projectId) => projectId !== fromProjectId)
    if (targetProjectIds.length === 0 || !organizationId || !fromProjectId) {
        return
    }
    const projectName = (projectId: number | null): string =>
        (projectId !== null && teams?.find((team) => team.id === projectId)?.name) || `Project ${projectId}`

    let aggregated: ReturnType<typeof aggregateCopyResponse>
    try {
        const response = await featureFlagsCopyFlagsCreate(organizationId, {
            feature_flag_key: flagKey,
            from_project: fromProjectId,
            target_project_ids: targetProjectIds,
        })
        aggregated = aggregateCopyResponse(flagKey, targetProjectIds, response)
    } catch (error) {
        aggregated = {
            copied: null,
            failed: targetProjectIds.map((projectId) => ({
                key: flagKey,
                projectId,
                errorMessage: errorMessageFrom(error),
            })),
            warnings: [],
        }
    }

    const pendingApproval = aggregated.failed.filter((failure) => failure.approvalPending)
    const hardFailures = aggregated.failed.filter((failure) => !failure.approvalPending)
    // The endpoint overwrites a same-key flag in a target project instead of creating one,
    // so overwrites get their own clause and downgrade the toast to a warning.
    const overwritten = aggregated.copied?.updatedProjectIds ?? []
    const created = aggregated.copied?.projectIds.filter((projectId) => !overwritten.includes(projectId)) ?? []
    // Group hard failures that share a message (e.g. one rejected request expanded per
    // target), so the toast says it once instead of once per project.
    const failuresByMessage = new Map<string, string[]>()
    for (const failure of hardFailures) {
        const names = failuresByMessage.get(failure.errorMessage) ?? []
        names.push(projectName(failure.projectId))
        failuresByMessage.set(failure.errorMessage, names)
    }
    const parts = [
        created.length > 0 ? `flag also created in ${humanList(created.map(projectName))}` : null,
        overwritten.length > 0
            ? `an existing flag with this key was overwritten in ${humanList(overwritten.map(projectName))}`
            : null,
        pendingApproval.length > 0
            ? `copy to ${humanList(pendingApproval.map((failure) => projectName(failure.projectId)))} needs approval (a change request was created)`
            : null,
        ...Array.from(
            failuresByMessage,
            ([errorMessage, names]) => `copy to ${humanList(names)} failed: ${errorMessage}`
        ),
    ].filter((part): part is string => part !== null)

    posthog.capture('feature flag created in additional projects', {
        target_count: targetProjectIds.length,
        created_count: created.length,
        overwritten_count: overwritten.length,
        pending_approval_count: pendingApproval.length,
        failed_count: hardFailures.length,
    })

    const level =
        aggregated.failed.length === 0 && overwritten.length === 0
            ? 'success'
            : aggregated.copied || pendingApproval.length > 0
              ? 'warning'
              : 'error'
    lemonToast[level](capitalizeFirstLetter(parts.join(', ')))
    if (aggregated.warnings.length > 0) {
        lemonToast.warning(aggregated.warnings.join(' '))
    }
}

// KLUDGE: Payloads are returned in a <variant-key>: <payload> mapping.
// This doesn't work for forms because variant-keys can be updated too which would invalidate the dictionary entry.
// If a multivariant flag is returned, the payload dictionary will be transformed to be <variant-key-index>: <payload>
export const variantKeyToIndexFeatureFlagPayloads = (flag: FeatureFlagType): FeatureFlagType => {
    if (!isV1FeatureFlagConfig(flag.filters) || !flag.filters.multivariate) {
        return flag
    }

    const newPayloads: Record<number, JsonType> = {}
    flag.filters.multivariate?.variants.forEach((variant, index) => {
        if (flag.filters.payloads?.[variant.key] !== undefined) {
            newPayloads[index] = flag.filters.payloads[variant.key]
        }
    })
    return {
        ...flag,
        filters: {
            ...flag.filters,
            payloads: newPayloads,
        },
    }
}

// Reverse of `variantKeyToIndexFeatureFlagPayloads`: converts form-state payloads
// (keyed by variant index) back to API-shape payloads (keyed by variant key).
// Inputs MUST be index-keyed — passing variant-key-keyed payloads here will drop them.
// This matters when variant keys are numeric strings (e.g. "0", "1"), which would
// otherwise collide with index keys.
export const convertIndexBasedPayloadsToVariantKeys = (
    variants: MultivariateFlagVariant[] = [],
    payloads?: Record<number, JsonType>
): Record<string, JsonType> => {
    const newPayloads: Record<string, JsonType> = {}

    variants.forEach((variant, index) => {
        const payload = payloads?.[index]
        if (payload !== undefined && variant.key) {
            newPayloads[variant.key] = payload
        }
    })

    return newPayloads
}

export const indexToVariantKeyFeatureFlagPayloads = (flag: Partial<FeatureFlagType>): Partial<FeatureFlagType> => {
    if (flag.filters && !isV1FeatureFlagConfig(flag.filters)) {
        return flag
    }
    if (flag.filters?.multivariate) {
        const newPayloads = convertIndexBasedPayloadsToVariantKeys(
            flag.filters.multivariate.variants,
            flag.filters.payloads || {}
        )
        return {
            ...flag,
            filters: {
                ...flag.filters,
                payloads: newPayloads,
            },
        }
    }
    if (flag.filters && !flag.filters.multivariate) {
        let cleanedPayloadValue = {}
        if (flag.filters.payloads?.['true']) {
            cleanedPayloadValue = { true: flag.filters.payloads['true'] }
        }
        return {
            ...flag,
            filters: {
                ...flag.filters,
                payloads: cleanedPayloadValue,
            },
        }
    }
    return flag
}

// Helper function to reorder variant state and synchronize payloads
const reorderVariantState = (
    state: FeatureFlagType,
    variants: MultivariateFlagVariant[],
    fromIndex: number,
    toIndex: number
): FeatureFlagType => {
    if (!isV1FeatureFlagConfig(state.filters)) {
        return state
    }
    // Create new variants array with reordered elements
    const newVariants = [...variants]
    const [movedVariant] = newVariants.splice(fromIndex, 1)
    newVariants.splice(toIndex, 0, movedVariant)

    // Synchronize payloads with the new variant order
    const currentPayloads = { ...state.filters.payloads }
    const newPayloads: Record<string | number, any> = {}

    // Create index mapping from old to new positions
    const indexMapping = new Map<number, number>()
    variants.forEach((_, oldIndex) => {
        let newIndex = oldIndex
        if (oldIndex === fromIndex) {
            newIndex = toIndex
        } else if (fromIndex < toIndex && oldIndex > fromIndex && oldIndex <= toIndex) {
            newIndex = oldIndex - 1
        } else if (fromIndex > toIndex && oldIndex >= toIndex && oldIndex < fromIndex) {
            newIndex = oldIndex + 1
        }
        indexMapping.set(oldIndex, newIndex)
    })

    // Rebuild payloads using the index mapping
    Object.keys(currentPayloads).forEach((key) => {
        const oldIndex = parseInt(key)
        if (Number.isFinite(oldIndex) && indexMapping.has(oldIndex)) {
            const newIndex = indexMapping.get(oldIndex)!
            newPayloads[newIndex] = currentPayloads[oldIndex]
        } else {
            // Preserve non-numeric keys (like 'true' for boolean flags)
            newPayloads[key] = currentPayloads[key]
        }
    })

    return {
        ...state,
        filters: {
            ...state.filters,
            multivariate: {
                ...state.filters.multivariate,
                variants: newVariants,
            },
            payloads: newPayloads,
        },
    }
}

// Helper function to remap openVariants after reordering to handle keyless variants
const remapOpenVariantsAfterReorder = (openVariants: string[], fromIndex: number, toIndex: number): string[] => {
    return openVariants.map((key) => {
        // Check if this is a keyless variant ID (variant-0, variant-1, etc.)
        const match = key.match(/^variant-(\d+)$/)
        if (!match) {
            // Not a keyless variant, return as-is
            return key
        }

        const variantIndex = parseInt(match[1], 10)
        let newIndex = variantIndex

        // Apply the same reordering logic as reorderVariantState
        if (variantIndex === fromIndex) {
            newIndex = toIndex
        } else if (fromIndex < toIndex && variantIndex > fromIndex && variantIndex <= toIndex) {
            newIndex = variantIndex - 1
        } else if (fromIndex > toIndex && variantIndex >= toIndex && variantIndex < fromIndex) {
            newIndex = variantIndex + 1
        }

        return `variant-${newIndex}`
    })
}

export const getRecordingFilterForFlagVariant = (
    flagKey: string,
    variantKey: string | null,
    hasEnrichedAnalytics?: boolean
): Partial<RecordingUniversalFilters> => {
    return {
        filter_group: {
            type: FilterLogicalOperator.And,
            values: [
                {
                    type: FilterLogicalOperator.And,
                    values: [
                        hasEnrichedAnalytics
                            ? {
                                  id: '$feature_interaction',
                                  type: 'events',
                                  order: 0,
                                  name: '$feature_interaction',
                                  properties: [
                                      {
                                          key: 'feature_flag',
                                          value: [flagKey],
                                          operator: PropertyOperator.Exact,
                                          type: PropertyFilterType.Event,
                                      },
                                  ],
                              }
                            : {
                                  type: PropertyFilterType.Event,
                                  key: `$feature/${flagKey}`,
                                  operator: PropertyOperator.Exact,
                                  value: [variantKey ? variantKey : 'true'],
                              },
                    ],
                },
            ],
        },
    }
}

// A v2 write must carry the row version the previous write returned, so inline saves go out one at a time.
function queueInlineSave<T>(cache: Record<string, any>, send: () => Promise<T>): Promise<T> {
    const request = (cache.inlineSaveQueue ?? Promise.resolve()).catch(() => null).then(send)
    cache.inlineSaveQueue = request
    return request
}

// pinned: the `source` property value of the rollback reason events.
export type RollbackReasonSource = 'save' | 'toggle'

/**
 * The answer from the rollback reason question rides on every save from the same source until one succeeds, so a
 * retry after a failed save does not ask again. The success listeners clear it, and so do the listeners that discard
 * the refused edit, so it never rides on an unrelated edit.
 */
function rollbackReasonFields(
    cache: Record<string, any>,
    source: RollbackReasonSource,
    ask: boolean
): RollbackReasonRequestFields {
    const pending: { source: RollbackReasonSource; answer: RollbackReasonAnswer } | undefined =
        cache.rollbackReasonAnswer
    return rollbackReasonRequestFields(pending?.source === source ? pending.answer : undefined, ask)
}

function cleanFlag(flag: Partial<FeatureFlagType>): Partial<FeatureFlagType> {
    const { created_at, id, created_by, last_modified_by, ...cleanedFlag } = flag
    if (cleanedFlag.filters && !isV1FeatureFlagConfig(cleanedFlag.filters)) {
        return cleanedFlag
    }
    return {
        ...cleanedFlag,
        filters: {
            ...cleanedFlag.filters,
            groups: cleanFilterGroups(cleanedFlag.filters?.groups) || [],
        },
    }
}

// Key the agent-change notices to one flag. The default id hashes the message, and neither message
// names a flag, so a notice still open for another flag would swallow this one as a duplicate and
// leave its button reloading that flag.
function agentChangeToastId(id: FeatureFlagLogicProps['id']): string {
    return `feature-flag-agent-change-${id}`
}

// Each raise of the failure notice gets its own id. Its button dismisses the notice on click, and
// react-toastify keeps a dismissed id reserved until the exit animation ends and drops a toast raised
// under it in that window, so a retry that fails fast would re-raise into nothing.
function agentRefreshFailedToastId(id: FeatureFlagLogicProps['id'], attempt: number): string {
    return `feature-flag-agent-refresh-failed-${id}-${attempt}`
}

function dismissAgentNotices(id: FeatureFlagLogicProps['id'], cache: Record<string, any>): void {
    lemonToast.dismiss(agentChangeToastId(id))
    if (cache.agentRefreshFailedToastId) {
        lemonToast.dismiss(cache.agentRefreshFailedToastId)
    }
}

// Each raise gets its own id, for the same react-toastify reason as the agent refresh failure notice.
function saveConflictToastId(id: FeatureFlagLogicProps['id'], attempt: number): string {
    return `feature-flag-save-conflict-${id}-${attempt}`
}

function nextSaveConflictToastId(id: FeatureFlagLogicProps['id'], cache: Record<string, any>): string {
    cache.saveConflictAttempt = (cache.saveConflictAttempt ?? 0) + 1
    cache.saveConflictToastId = saveConflictToastId(id, cache.saveConflictAttempt)
    return cache.saveConflictToastId
}

function dismissSaveConflictNotice(cache: Record<string, any>): void {
    if (cache.saveConflictToastId) {
        lemonToast.dismiss(cache.saveConflictToastId)
    }
}

// Payloads are keyed by variant index in the working copy, so they only make sense with their own variants.
const FILTER_PARTS_KEPT_TOGETHER = [['multivariate', 'payloads']]

function filterParts(...filters: Record<string, unknown>[]): string[][] {
    const together = new Set(FILTER_PARTS_KEPT_TOGETHER.flat())
    const keys = new Set(filters.flatMap((part) => Object.keys(part)))
    return [...FILTER_PARTS_KEPT_TOGETHER, ...[...keys].filter((key) => !together.has(key)).map((key) => [key])]
}

function overridesMissingVariant(filters: Record<string, unknown>): boolean {
    const multivariate = filters.multivariate as { variants?: { key: string }[] } | null | undefined
    const variantKeys = new Set((multivariate?.variants ?? []).map((variant) => variant.key))
    const groups = (filters.groups ?? []) as { variant?: string | null }[]
    return groups.some((group) => !!group.variant && !variantKeys.has(group.variant))
}

function filtersRecord(flag: FeatureFlagType | null): Record<string, unknown> {
    return Object.fromEntries(Object.entries(flag?.filters ?? {}))
}

interface FlagEditsRebase {
    flag: FeatureFlagType
    keptParts: string[]
    replacedParts: string[]
}

// Puts the reader's unsaved edits onto a newer server flag. A part only the reader changed keeps the
// edit. A part the server also changed takes the server's value: the next save carries the server's
// `version`, so the stale-write check can no longer refuse an edit that overwrites that change.
// `filters` is compared part by part, so an edit to the variants does not take back newer release conditions.
function rebaseEditsOntoServerFlag(
    featureFlag: FeatureFlagType,
    baseline: FeatureFlagType,
    serverFlag: FeatureFlagType
): FlagEditsRebase {
    // `local`, `server` and their filters are in the baseline's shape: payloads keyed by variant key and groups
    // without `sort_key`. Kept values come from `featureFlag` and `workingFilters`, which key payloads by
    // variant index, so writing `local[field]` into the form would store variant-keyed payloads.
    const local = toFeatureFlagBaseline(featureFlag)
    const server = toFeatureFlagBaseline(serverFlag)
    const fields = new Set([...Object.keys(local ?? {}), ...Object.keys(baseline)]) as Set<keyof FeatureFlagType>
    fields.delete('version')
    fields.delete('filters')
    const rebased: Record<string, unknown> = { ...serverFlag }
    let keptParts: string[] = []
    let replacedParts: string[] = []
    for (const field of fields) {
        if (objectsEqual(local?.[field], baseline[field])) {
            continue
        }
        if (objectsEqual(server?.[field], baseline[field])) {
            rebased[field] = featureFlag[field]
            keptParts.push(field)
        } else {
            replacedParts.push(field)
        }
    }
    const [localFilters, baselineFilters, serverFilters] = [local, baseline, server].map(filtersRecord)
    const workingFilters = filtersRecord(featureFlag)
    let rebasedFilters = filtersRecord(serverFlag)
    for (const keys of filterParts(localFilters, baselineFilters, serverFilters)) {
        const part = `filters.${keys.join('+')}`
        if (keys.every((key) => objectsEqual(localFilters[key], baselineFilters[key]))) {
            continue
        }
        if (keys.some((key) => !objectsEqual(serverFilters[key], baselineFilters[key]))) {
            replacedParts.push(part)
            continue
        }
        for (const key of keys) {
            if (key in workingFilters) {
                rebasedFilters[key] = workingFilters[key]
            } else {
                delete rebasedFilters[key]
            }
        }
        keptParts.push(part)
    }
    // A kept variant edit and a newer release condition can disagree: the newer condition may override a
    // variant the edit removed. Neither part is valid alone, so the server's whole `filters` wins.
    if (keptParts.some((part) => part.startsWith('filters.')) && overridesMissingVariant(rebasedFilters)) {
        rebasedFilters = filtersRecord(serverFlag)
        keptParts = keptParts.filter((part) => !part.startsWith('filters.'))
        replacedParts = [...replacedParts.filter((part) => !part.startsWith('filters.')), 'filters']
    }
    rebased.filters = rebasedFilters
    return { flag: rebased as unknown as FeatureFlagType, keptParts, replacedParts }
}

// Shape a freshly-loaded server flag into the `originalFeatureFlag` baseline the dirty check
// compares against. Callers must pass server-authoritative state — never the in-progress
// working copy — or an unsaved edit would be folded into the baseline and read as clean.
function toFeatureFlagBaseline(flag: FeatureFlagType | null): FeatureFlagType | null {
    return flag ? (indexToVariantKeyFeatureFlagPayloads(cleanFlag(flag)) as FeatureFlagType) : null
}

type LostSaveOutcome = 'landed' | 'not_landed' | 'lookup_failed'

interface LostSaveLookup {
    outcome: LostSaveOutcome
    flag: FeatureFlagType | null
}

const LOST_SAVE_NOT_LANDED: LostSaveLookup = { outcome: 'not_landed', flag: null }
const LOST_SAVE_LOOKUP_FAILED: LostSaveLookup = { outcome: 'lookup_failed', flag: null }

const LOST_SAVE_LOOKUP_TIMEOUT_MS = 5000

// Checks that every field and filter part the save changed from `baseline` holds the sent value in `stored`.
// Fields that start with `_` are request options that the server does not store.
function storedFlagHoldsEdits(
    sent: Partial<FeatureFlagType>,
    baseline: FeatureFlagType,
    stored: FeatureFlagType
): boolean {
    const local = toFeatureFlagBaseline(sent as FeatureFlagType) as FeatureFlagType
    const server = toFeatureFlagBaseline(stored) as FeatureFlagType
    const holds = (localValue: unknown, baselineValue: unknown, serverValue: unknown): boolean =>
        objectsEqual(localValue, baselineValue) || objectsEqual(serverValue, localValue)
    const fields = Object.keys(local).filter(
        (field) => field !== 'version' && field !== 'filters' && !field.startsWith('_')
    ) as (keyof FeatureFlagType)[]
    const [localFilters, baselineFilters, serverFilters] = [local, baseline, server].map(filtersRecord)
    return (
        fields.every((field) => holds(local[field], baseline[field], server[field])) &&
        filterParts(localFilters, baselineFilters).every((keys) =>
            keys.every((key) => holds(localFilters[key], baselineFilters[key], serverFilters[key]))
        )
    )
}

// A save whose response never arrived can still have been written. A retry of a written create fails on the
// unique key. A retry of a written update can fail with a 409 that names the user's own save. A written update
// sets `version` to the sent version plus one, sets `last_modified_by` to the caller, and changes `updated_at`.
// A change to a flag this flag depends on also raises `version`, but it leaves the other two fields as they
// were. The same user can also write the flag from another tab or through the API, so the stored flag must
// also hold this save's edits. `knownFlagIdWithKey` is a flag that the key check found before the save, so
// this save did not create it.
async function findLostSave(
    projectId: string,
    sent: Partial<FeatureFlagType>,
    baseline: FeatureFlagType,
    userId: number | undefined,
    knownFlagIdWithKey: number | null
): Promise<LostSaveLookup> {
    if (userId === undefined) {
        return LOST_SAVE_LOOKUP_FAILED
    }
    try {
        // The retry toast waits for this lookup, so a stalled request must not hold it back for long.
        const options = { signal: AbortSignal.timeout(LOST_SAVE_LOOKUP_TIMEOUT_MS) }
        const retrieve = async (id: number): Promise<FeatureFlagType> =>
            (await featureFlagsRetrieve(projectId, id, options)) as unknown as FeatureFlagType
        let stored: FeatureFlagType
        if (sent.id) {
            stored = await retrieve(sent.id)
            const written =
                stored.version === (sent.version ?? 0) + 1 &&
                stored.last_modified_by?.id === userId &&
                stored.updated_at !== sent.updated_at
            if (!written) {
                return LOST_SAVE_NOT_LANDED
            }
        } else {
            if (!sent.key) {
                return LOST_SAVE_LOOKUP_FAILED
            }
            const matches = await featureFlagsList(projectId, { key: sent.key }, options)
            const created = matches.results?.find(
                (flag) => flag.key === sent.key && flag.created_by?.id === userId && flag.id !== knownFlagIdWithKey
            )
            if (!created) {
                return LOST_SAVE_NOT_LANDED
            }
            stored = await retrieve(created.id)
        }
        return storedFlagHoldsEdits(sent, baseline, stored) ? { outcome: 'landed', flag: stored } : LOST_SAVE_NOT_LANDED
    } catch {
        return LOST_SAVE_LOOKUP_FAILED
    }
}

// Strip out sort_key from groups before saving. The sort_key is here for React to be able to
// render the release conditions in the correct order.
function cleanFilterGroups(groups?: FeatureFlagGroupType[]): FeatureFlagGroupType[] | undefined {
    if (groups === undefined || groups === null) {
        return undefined
    }
    return groups.map(({ sort_key, ...rest }: FeatureFlagGroupType) => rest)
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface featureFlagLogicValues {
    defaultEvaluationContexts: DefaultEvaluationContextsResponse | null // defaultEvaluationContextsLogic
    defaultReleaseConditions: DefaultReleaseConditionsResponse | null // defaultReleaseConditionsLogic
    enabledFeatures: FeatureFlagsSet // enabledFeaturesLogic
    aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun // groupsModel
    currentOrganization: OrganizationType | null // organizationLogic
    currentOrganizationId: string // organizationLogic
    currentProjectId: number | null // projectLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    currentTeamId: number | null // teamLogic
    hasAvailableFeature: (feature: AvailableFeature, currentUsage?: number) => boolean // userLogic
    user: UserType | null // userLogic
    accessDeniedToFeatureFlag: boolean
    activeRecurringSchedules: ScheduledChangeType[]
    activeSchedules: ScheduledChangeType[]
    activeTab: FeatureFlagsTab
    advancedExpanded: boolean | null
    advancedPanelOpen: boolean
    aggregationTargetName: string
    alsoCreateInProjectOptions: ProjectSelectOption[]
    alsoCreateInProjects: number[]
    asksRollbackReason: boolean
    availableTabs: FeatureFlagsTab[]
    breadcrumbs: Breadcrumb[]
    broadcastCohort: CohortApi | null
    broadcastCohortLoading: boolean
    canCreateEarlyAccessFeature: boolean
    canCreatePairedSchedule: boolean
    completedSchedules: ScheduledChangeType[]
    configFormat: FeatureFlagConfigFormat
    copyDependencies: boolean
    copyDependencyRequirements: CopyFlagsDependencyRequirementsResponseApi | null
    copyDependencyRequirementsLoading: boolean
    copyDestinationProject: number | null
    copySchedule: boolean
    cronExpression: string | null
    cronPreview: string | null
    currentKeyConflict: FeatureFlagKeyConflict | null
    customPairDisableCron: string
    customPairDisableCronPreview: string | null
    customPairEnableCron: string
    customPairEnableCronPreview: string | null
    deletedCohortFilters: CohortPropertyFilter[]
    dependentFlags: DependentFlag[]
    dependentFlagsLoading: boolean
    disableCopiedFlag: boolean
    earlyAccessFeaturesList: MinimalEarlyAccessFeatureType[]
    editorKind: FeatureFlagEditorKind
    emailDomain: string
    endDate: Dayjs | null
    expandAdvancedOnEdit: boolean
    experiment: any
    experimentLoading: boolean
    featureFlag: FeatureFlagType
    featureFlagActiveUpdate: FeatureFlagType | null
    featureFlagActiveUpdateLoading: boolean
    featureFlagAllErrors: Record<string, any>
    featureFlagChanged: boolean
    featureFlagCopy: any
    featureFlagCopyLoading: boolean
    featureFlagErrors: DeepPartialMap<
        {
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        },
        ValidationErrorType
    >
    featureFlagHasErrors: boolean
    featureFlagKey: string
    featureFlagLoadFailed: boolean
    featureFlagLoading: boolean
    featureFlagManualErrors: Record<string, any>
    featureFlagMissing: boolean
    featureFlagRefresh: FeatureFlagType | null
    featureFlagRefreshLoading: boolean
    featureFlagRestore: FeatureFlagType | null
    featureFlagRestoreLoading: boolean
    featureFlagTouched: boolean
    featureFlagTouches: Record<string, boolean>
    featureFlagValidationErrors: DeepPartialMap<
        {
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        },
        ValidationErrorType
    >
    flagIntent: FlagIntent | null
    flagMutationCount: number
    flagReplacementCount: number
    flagStatus: FeatureFlagStatusResponseApi | null
    flagStatusLoading: boolean
    flagType: 'boolean' | 'multivariate' | 'remote_config'
    flagTypeString:
        | 'Multiple variants with rollout percentages (A/B/n test)'
        | 'Release toggle (boolean)'
        | 'Remote configuration (single payload)'
    hasEarlyAccessFeatures: boolean
    hasEncryptedPayloadBeenSaved: boolean | undefined
    hasExperiment: boolean | null
    hasSurveys: boolean | null
    hasUnsavedChanges: boolean
    isDraftExperiment: boolean
    isEditingFlag: boolean
    isFeatureFlagSubmitting: boolean
    isFeatureFlagValid: boolean
    isFormDirty: boolean
    isRecurring: boolean
    keyConflict: FeatureFlagKeyConflict | null
    keyConflictLoading: boolean
    multivariateEnabled: boolean
    newCohort: CohortType | null
    newCohortLoading: boolean
    newEarlyAccessFeature: EarlyAccessFeatureType | null
    newEarlyAccessFeatureLoading: boolean
    newSurvey: Survey | null
    newSurveyLoading: boolean
    nonEmptyVariants: MultivariateFlagVariant[]
    openVariants: string[]
    originalFeatureFlag: FeatureFlagType | null
    pausedRecurringSchedules: ScheduledChangeType[]
    payloadExpanded: boolean
    projectFlagsToggling: Record<string, boolean>
    projectTreeRef: ProjectTreeRef
    projectsWithCurrentFlag: OrganizationFeatureFlag[]
    projectsWithCurrentFlagLoading: boolean
    properties: AnyPropertyFilter[]
    propertySelectErrors: any
    props: any
    recordingFilterForFlag: Partial<RecordingUniversalFilters>
    recurrenceInterval: RecurrenceInterval | null
    relatedInsights: InsightModel[]
    relatedInsightsLoading: boolean
    repeatsValue: RecurrenceInterval | 'cron' | 'none'
    roleBasedAccessEnabled: boolean
    rowVersionToken: {
        version?: number
    }
    rulesV2DraftDirty: boolean
    savedVariantKeys: string[]
    scheduleDateMarker: any
    scheduleDefaultsAppliedFromFlag: boolean
    scheduleFormCollapsible: boolean
    scheduleFormManuallyExpanded: boolean | null
    scheduleFormState: ScheduleFormState
    schedulePayload: ScheduleFlagPayload
    schedulePayloadErrors: any
    schedulePickedDay: Dayjs | null
    schedulePreset: PairedPresetKey | null
    scheduleTimelineOccurrences: ScheduleOccurrence[]
    scheduledChange: ScheduledChangeType
    scheduledChangeLoading: boolean
    scheduledChangeOperation: ScheduledChangeOperationType
    scheduledChanges: ScheduledChangeType[]
    scheduledChangesLoaded: boolean
    scheduledChangesLoading: boolean
    selectedTab: FeatureFlagsTab
    showFeatureFlagErrors: boolean
    showImplementation: boolean
    showStaleFlagBanner: boolean
    sidePanelContext: SidePanelSceneContext | null
    tagsRequired: boolean
    templateExpanded: boolean
    templates: Array<{
        description: string
        getValues: (filters: FeatureFlagFilters) => Partial<FeatureFlagType>
        id: string
        name: string
    }>
    upcomingOneTimeSchedules: ScheduledChangeType[]
    urlIntentApplied: boolean
    urlTemplateApplied: boolean
    variantErrors: VariantError[]
    variants: MultivariateFlagVariant[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface featureFlagLogicActions {
    loadDefaultEvaluationContexts: () => {
        value: true
    } // defaultEvaluationContextsLogic
    loadDefaultReleaseConditions: () => any // defaultReleaseConditionsLogic
    deleteFlag: (id: number) => {
        id: number
    } // featureFlagsLogic
    updateFlag: (flag: FeatureFlagType) => {
        flag: FeatureFlagType
    } // featureFlagsLogic
    closeSidePanel: (tab?: SidePanelTab | undefined) => {
        tab: SidePanelTab | undefined
    } // sidePanelStateLogic
    addProductIntent: (properties: ProductIntentProperties) => ProductIntentProperties // teamLogic
    addVariant: () => {
        value: true
    }
    applyScheduleDefaultsFromFlag: () => {
        value: true
    }
    applyTemplate: (templateId: string) => {
        templateId: string
    }
    applyUrlIntent: () => {
        value: true
    }
    applyUrlTemplate: (templateId: string) => {
        templateId: string
    }
    askRollbackReason: (source: RollbackReasonSource) => {
        source: RollbackReasonSource
    }
    checkKeyConflict: (key: string) => string
    checkKeyConflictFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    checkKeyConflictSuccess: (
        keyConflict: {
            exact: boolean
            existingFlagId: number
            existingFlagKey: string
            key: string
        } | null,
        payload?: string
    ) => {
        keyConflict: {
            exact: boolean
            existingFlagId: number
            existingFlagKey: string
            key: string
        } | null
        payload?: string
    }
    copyFlag: () => any
    copyFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    copyFlagSuccess: (
        featureFlagCopy: CopyFlagsResponseApi | undefined,
        payload?: any
    ) => {
        featureFlagCopy: CopyFlagsResponseApi | undefined
        payload?: any
    }
    createEarlyAccessFeature: () => any
    createEarlyAccessFeatureFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    createEarlyAccessFeatureSuccess: (
        newEarlyAccessFeature: EarlyAccessFeatureType,
        payload?: any
    ) => {
        newEarlyAccessFeature: EarlyAccessFeatureType
        payload?: any
    }
    createPairedSchedule: () => {
        value: true
    }
    createScheduledChange: () => any
    createScheduledChangeFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    createScheduledChangeSuccess: (
        scheduledChange: ScheduledChangeType | undefined,
        payload?: any
    ) => {
        scheduledChange: ScheduledChangeType | undefined
        payload?: any
    }
    createStaticCohort: () => any
    createStaticCohortFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    createStaticCohortSuccess: (
        newCohort: CohortType | null,
        payload?: any
    ) => {
        newCohort: CohortType | null
        payload?: any
    }
    createSurvey: () => any
    createSurveyFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    createSurveySuccess: (
        newSurvey: Survey,
        payload?: any
    ) => {
        newSurvey: Survey
        payload?: any
    }
    deleteFeatureFlag: (featureFlag: Partial<FeatureFlagType>) => {
        featureFlag: Partial<FeatureFlagType>
    }
    deleteScheduledChange: (scheduledChangeId: any) => any
    deleteScheduledChangeFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    deleteScheduledChangeSuccess: (
        scheduledChange:
            | {
                  scheduled_change: ScheduledChangeType
              }
            | undefined,
        payload?: any
    ) => {
        scheduledChange:
            | {
                  scheduled_change: ScheduledChangeType
              }
            | undefined
        payload?: any
    }
    distributeVariantsEqually: () => {
        value: true
    }
    duplicateVariant: (index: number) => {
        index: number
    }
    editFeatureFlag: (
        editing: boolean,
        options?: {
            expandAdvanced?: boolean
        }
    ) => {
        editing: boolean
        expandAdvanced: boolean
    }
    findOrCreateBroadcastCohort: (source?: string) => string
    findOrCreateBroadcastCohortFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    findOrCreateBroadcastCohortSuccess: (
        broadcastCohort: CohortApi | null,
        payload?: string
    ) => {
        broadcastCohort: CohortApi | null
        payload?: string
    }
    loadCopyDependencyRequirements: () => {
        value: true
    }
    loadCopyDependencyRequirementsFailure: (
        error: string,
        errorObject?: unknown
    ) => {
        error: string
        errorObject: unknown
    }
    loadCopyDependencyRequirementsSuccess: (
        copyDependencyRequirements: CopyFlagsDependencyRequirementsResponseApi | null
    ) => {
        copyDependencyRequirements: CopyFlagsDependencyRequirementsResponseApi | null
    }
    loadDependentFlags: () => any
    loadDependentFlagsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadDependentFlagsSuccess: (
        dependentFlags: DependentFlag[],
        payload?: any
    ) => {
        dependentFlags: DependentFlag[]
        payload?: any
    }
    loadExperiment: () => any
    loadExperimentFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadExperimentSuccess: (
        experiment: Experiment | null,
        payload?: any
    ) => {
        experiment: Experiment | null
        payload?: any
    }
    loadFeatureFlag: () => any
    loadFeatureFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadFeatureFlagStatus: (_: void) => void
    loadFeatureFlagStatusFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadFeatureFlagStatusSuccess: (
        flagStatus: FeatureFlagStatusResponseApi | null,
        payload?: void
    ) => {
        flagStatus: FeatureFlagStatusResponseApi | null
        payload?: void
    }
    loadFeatureFlagSuccess: (
        featureFlag: FeatureFlagType,
        payload?: any
    ) => {
        featureFlag: FeatureFlagType
        payload?: any
    }
    loadProjectsWithCurrentFlag: () => any
    loadProjectsWithCurrentFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadProjectsWithCurrentFlagSuccess: (
        projectsWithCurrentFlag: OrganizationFeatureFlag[],
        payload?: any
    ) => {
        projectsWithCurrentFlag: OrganizationFeatureFlag[]
        payload?: any
    }
    loadRelatedInsights: () => any
    loadRelatedInsightsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadRelatedInsightsSuccess: (
        relatedInsights: InsightModel<Node<Record<string, any>>>[],
        payload?: any
    ) => {
        relatedInsights: InsightModel<Node<Record<string, any>>>[]
        payload?: any
    }
    loadScheduledChanges: () => any
    loadScheduledChangesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScheduledChangesSuccess: (
        scheduledChanges: ScheduledChangeType[] | undefined,
        payload?: any
    ) => {
        scheduledChanges: ScheduledChangeType[] | undefined
        payload?: any
    }
    moveVariantDown: (index: number) => {
        index: number
    }
    moveVariantUp: (index: number) => {
        index: number
    }
    projectFlagActiveUpdateFailed: (
        teamId: number,
        flagId: number
    ) => {
        flagId: number
        teamId: number
    }
    projectFlagActiveUpdated: (
        teamId: number,
        flagId: number,
        active: boolean
    ) => {
        active: boolean
        flagId: number
        teamId: number
    }
    refreshFeatureFlag: (payload?: { afterAgentChange?: boolean; afterConflict?: boolean }) => {
        afterAgentChange?: boolean
        afterConflict?: boolean
    }
    refreshFeatureFlagAfterAgentChange: () => {
        value: true
    }
    refreshFeatureFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    refreshFeatureFlagSuccess: (
        featureFlagRefresh: FeatureFlagType | null,
        payload?: {
            afterAgentChange?: boolean
            afterConflict?: boolean
        }
    ) => {
        featureFlagRefresh: FeatureFlagType | null
        payload?: {
            afterAgentChange?: boolean
            afterConflict?: boolean
        }
    }
    removeVariant: (index: number) => {
        index: number
    }
    reorderVariants: (
        fromIndex: number,
        toIndex: number
    ) => {
        fromIndex: number
        toIndex: number
    }
    resetEncryptedPayload: () => {}
    resetFeatureFlag: (values?: {
        _create_in_folder?: string | null
        active: boolean
        archived: boolean
        bucketing_identifier?: FeatureFlagBucketingIdentifier | null
        can_edit: boolean
        created_at: string | null
        created_by: UserBasicType | null
        deleted: boolean
        ensure_experience_continuity: boolean
        evaluation_contexts: string[]
        evaluation_runtime: FeatureFlagEvaluationRuntime
        experiment_set: number[] | null
        experiment_set_metadata:
            | {
                  feature_flag_rule_id?: string | null
                  id: number
                  is_running: boolean
                  name: string
              }[]
            | null
        features: MinimalEarlyAccessFeatureType[] | null
        filters: FeatureFlagFilters
        has_encrypted_payloads: boolean
        has_enriched_analytics?: boolean
        id: number | null
        is_remote_configuration: boolean
        is_used_in_replay_settings?: boolean
        key: string
        last_called_at?: string | null
        last_modified_by: UserBasicType | null
        name: string
        status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
        surveys: Survey[] | null
        tags: string[]
        updated_at: string | null
        usage_dashboard?: number | null
        user_access_level: AccessControlLevel
        version: number | null
    }) => {
        values?: {
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        }
    }
    resetScheduleFormExpanded: () => {
        value: true
    }
    restoreFeatureFlag: (featureFlag: Partial<FeatureFlagType>) => Partial<FeatureFlagType>
    restoreFeatureFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    restoreFeatureFlagSuccess: (
        featureFlagRestore: FeatureFlagType | null,
        payload?: Partial<FeatureFlagType>
    ) => {
        featureFlagRestore: FeatureFlagType | null
        payload?: Partial<FeatureFlagType>
    }
    resumeRecurringScheduledChange: (scheduledChangeId: number) => {
        scheduledChangeId: number
    }
    saveDescriptionInline: (name: string) => {
        name: string
    }
    saveFeatureFlag: (updatedFlag: Partial<FeatureFlagType>) => Partial<FeatureFlagType>
    saveFeatureFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    saveFeatureFlagSuccess: (
        featureFlag: FeatureFlagType,
        payload?: Partial<FeatureFlagType>
    ) => {
        featureFlag: FeatureFlagType
        payload?: Partial<FeatureFlagType>
    }
    saveSidebarExperimentFeatureFlag: (updatedFlag: Partial<FeatureFlagType>) => Partial<FeatureFlagType>
    saveSidebarExperimentFeatureFlagFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    saveSidebarExperimentFeatureFlagSuccess: (
        featureFlag: FeatureFlagType,
        payload?: Partial<FeatureFlagType>
    ) => {
        featureFlag: FeatureFlagType
        payload?: Partial<FeatureFlagType>
    }
    saveSidebarTags: (
        tags: string[],
        evaluationContexts?: string[]
    ) => {
        evaluationContexts: string[] | undefined
        tags: string[]
    }
    saveTagsInline: (tags: string[]) => {
        tags: string[]
    }
    setAccessDeniedToFeatureFlag: () => {
        value: true
    }
    setAdvancedExpanded: (expanded: boolean) => {
        expanded: boolean
    }
    setAlsoCreateInProjects: (projectIds: number[]) => {
        projectIds: number[]
    }
    setBucketingIdentifier: (bucketingIdentifier: FeatureFlagBucketingIdentifier | null) => {
        bucketingIdentifier: FeatureFlagBucketingIdentifier | null
    }
    setCopyDependencies: (copyDependencies: boolean) => {
        copyDependencies: boolean
    }
    setCopyDestinationProject: (id: number | null) => {
        id: number | null
    }
    setCopySchedule: (copySchedule: boolean) => {
        copySchedule: boolean
    }
    setCronExpression: (cronExpression: string | null) => {
        cronExpression: string | null
    }
    setCustomPairCron: (
        which: 'disable' | 'enable',
        expression: string
    ) => {
        expression: string
        which: 'disable' | 'enable'
    }
    setDisableCopiedFlag: (disableCopiedFlag: boolean) => {
        disableCopiedFlag: boolean
    }
    setEndDate: (endDate: Dayjs | null) => {
        endDate: Dayjs | null
    }
    setFeatureFlag: (featureFlag: FeatureFlagType) => {
        featureFlag: FeatureFlagType
    }
    setFeatureFlagFilters: (
        filters: FeatureFlagFilters,
        errors: any
    ) => {
        errors: any
        filters: FeatureFlagFilters
    }
    setFeatureFlagLoadFailed: () => {
        value: true
    }
    setFeatureFlagManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setFeatureFlagMissing: () => {
        value: true
    }
    setFeatureFlagValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setFeatureFlagValues: (
        values: DeepPartial<{
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        }>
    ) => {
        values: DeepPartial<{
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        }>
    }
    setFlagIntent: (intent: FlagIntent | null) => {
        intent: FlagIntent | null
    }
    setIsRecurring: (isRecurring: boolean) => {
        isRecurring: boolean
    }
    setMultivariateEnabled: (enabled: boolean) => {
        enabled: boolean
    }
    setMultivariateOptions: (multivariateOptions: MultivariateFlagOptions | null) => {
        multivariateOptions: MultivariateFlagOptions | null
    }
    setOpenVariants: (openVariants: string[]) => {
        openVariants: string[]
    }
    setOriginalFeatureFlag: (featureFlag: FeatureFlagType | null) => {
        featureFlag: FeatureFlagType | null
    }
    setPayloadExpanded: (expanded: boolean) => {
        expanded: boolean
    }
    setRecurrenceInterval: (interval: RecurrenceInterval | null) => {
        interval: RecurrenceInterval | null
    }
    setRemoteConfigEnabled: (enabled: boolean) => {
        enabled: boolean
    }
    setRepeatsValue: (value: RecurrenceInterval | 'cron' | 'none') => {
        value: RecurrenceInterval | 'cron' | 'none'
    }
    setRulesV2DraftDirty: (dirty: boolean) => {
        dirty: boolean
    }
    setScheduleDateMarker: (dateMarker: any) => {
        dateMarker: any
    }
    setScheduleFormExpanded: (expanded: boolean) => {
        expanded: boolean
    }
    setSchedulePayload: (
        filters: FeatureFlagFilters | null,
        active: FeatureFlagType['active'] | null,
        errors?: any,
        variants?: MultivariateFlagVariant[] | null,
        payloads?: Record<string, any> | null
    ) => {
        active: boolean | null
        errors: any
        filters: FeatureFlagFilters | null
        payloads: Record<string, any> | null | undefined
        variants: MultivariateFlagVariant[] | null | undefined
    }
    setSchedulePickedDay: (day: Dayjs | null) => {
        day: Dayjs | null
    }
    setSchedulePreset: (preset: PairedPresetKey | null) => {
        preset: PairedPresetKey | null
    }
    setScheduledChangeOperation: (changeType: ScheduledChangeOperationType) => {
        changeType: ScheduledChangeOperationType
    }
    setSelectedTab: (tab: FeatureFlagsTab) => {
        tab: FeatureFlagsTab
    }
    setShowImplementation: (show: boolean) => {
        show: boolean
    }
    setTemplateExpanded: (expanded: boolean) => {
        expanded: boolean
    }
    showDependentFlagsConfirmation: (payload: {
        dependentFlags: DependentFlag[]
        isBeingDisabled?: boolean
        onConfirm: () => void
        onDisableAndArchive?: () => void
        originalFlag: FeatureFlagType | null
        requireStatusConfirmation?: boolean
        updatedFlag: Partial<FeatureFlagType>
    }) => {
        dependentFlags: DependentFlag[]
        isBeingDisabled?: boolean
        onConfirm: () => void
        onDisableAndArchive?: () => void
        originalFlag: FeatureFlagType | null
        requireStatusConfirmation?: boolean
        updatedFlag: Partial<FeatureFlagType>
    }
    startNewFlagDisabled: () => {
        value: true
    }
    stopRecurringScheduledChange: (scheduledChangeId: number) => {
        scheduledChangeId: number
    }
    submitFeatureFlag: () => {
        value: boolean
    }
    submitFeatureFlagFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitFeatureFlagRequest: (featureFlag: {
        _create_in_folder?: string | null
        active: boolean
        archived: boolean
        bucketing_identifier?: FeatureFlagBucketingIdentifier | null
        can_edit: boolean
        created_at: string | null
        created_by: UserBasicType | null
        deleted: boolean
        ensure_experience_continuity: boolean
        evaluation_contexts: string[]
        evaluation_runtime: FeatureFlagEvaluationRuntime
        experiment_set: number[] | null
        experiment_set_metadata:
            | {
                  feature_flag_rule_id?: string | null
                  id: number
                  is_running: boolean
                  name: string
              }[]
            | null
        features: MinimalEarlyAccessFeatureType[] | null
        filters: FeatureFlagFilters
        has_encrypted_payloads: boolean
        has_enriched_analytics?: boolean
        id: number | null
        is_remote_configuration: boolean
        is_used_in_replay_settings?: boolean
        key: string
        last_called_at?: string | null
        last_modified_by: UserBasicType | null
        name: string
        status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
        surveys: Survey[] | null
        tags: string[]
        updated_at: string | null
        usage_dashboard?: number | null
        user_access_level: AccessControlLevel
        version: number | null
    }) => {
        featureFlag: {
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        }
    }
    submitFeatureFlagSuccess: (featureFlag: {
        _create_in_folder?: string | null
        active: boolean
        archived: boolean
        bucketing_identifier?: FeatureFlagBucketingIdentifier | null
        can_edit: boolean
        created_at: string | null
        created_by: UserBasicType | null
        deleted: boolean
        ensure_experience_continuity: boolean
        evaluation_contexts: string[]
        evaluation_runtime: FeatureFlagEvaluationRuntime
        experiment_set: number[] | null
        experiment_set_metadata:
            | {
                  feature_flag_rule_id?: string | null
                  id: number
                  is_running: boolean
                  name: string
              }[]
            | null
        features: MinimalEarlyAccessFeatureType[] | null
        filters: FeatureFlagFilters
        has_encrypted_payloads: boolean
        has_enriched_analytics?: boolean
        id: number | null
        is_remote_configuration: boolean
        is_used_in_replay_settings?: boolean
        key: string
        last_called_at?: string | null
        last_modified_by: UserBasicType | null
        name: string
        status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
        surveys: Survey[] | null
        tags: string[]
        updated_at: string | null
        usage_dashboard?: number | null
        user_access_level: AccessControlLevel
        version: number | null
    }) => {
        featureFlag: {
            _create_in_folder?: string | null
            active: boolean
            archived: boolean
            bucketing_identifier?: FeatureFlagBucketingIdentifier | null
            can_edit: boolean
            created_at: string | null
            created_by: UserBasicType | null
            deleted: boolean
            ensure_experience_continuity: boolean
            evaluation_contexts: string[]
            evaluation_runtime: FeatureFlagEvaluationRuntime
            experiment_set: number[] | null
            experiment_set_metadata:
                | {
                      feature_flag_rule_id?: string | null
                      id: number
                      is_running: boolean
                      name: string
                  }[]
                | null
            features: MinimalEarlyAccessFeatureType[] | null
            filters: FeatureFlagFilters
            has_encrypted_payloads: boolean
            has_enriched_analytics?: boolean
            id: number | null
            is_remote_configuration: boolean
            is_used_in_replay_settings?: boolean
            key: string
            last_called_at?: string | null
            last_modified_by: UserBasicType | null
            name: string
            status: 'ACTIVE' | 'ARCHIVED' | 'DELETED' | 'STALE' | 'UNKNOWN'
            surveys: Survey[] | null
            tags: string[]
            updated_at: string | null
            usage_dashboard?: number | null
            user_access_level: AccessControlLevel
            version: number | null
        }
    }
    submitFeatureFlagWithValidation: (featureFlag: Partial<FeatureFlagType>) => {
        featureFlag: Partial<FeatureFlagType>
    }
    toggleFeatureFlagActive: (active: boolean) => {
        active: boolean
    }
    toggleProjectFlagActive: (
        teamId: number,
        flagId: number,
        active: boolean
    ) => {
        active: boolean
        flagId: number
        teamId: number
    }
    touchFeatureFlagField: (key: string) => {
        key: string
    }
    updateFeatureFlagActive: (active: boolean) => boolean
    updateFeatureFlagActiveFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    updateFeatureFlagActiveSuccess: (
        featureFlagActiveUpdate: FeatureFlagType,
        payload?: boolean
    ) => {
        featureFlagActiveUpdate: FeatureFlagType
        payload?: boolean
    }
    updateFeatureFlagArchived: ({
        archived,
        via,
    }: {
        archived: boolean
        /** Telemetry source; only meaningful (and only captured) when archiving, not unarchiving. */
        via?: FeatureFlagArchivedSource
    }) => {
        archived: boolean
        /** Telemetry source; only meaningful (and only captured) when archiving, not unarchiving. */
        via?: FeatureFlagArchivedSource
    }
    updateFeatureFlagArchivedFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    updateFeatureFlagArchivedSuccess: (
        featureFlagActiveUpdate: FeatureFlagType,
        payload?: {
            archived: boolean
            /** Telemetry source; only meaningful (and only captured) when archiving, not unarchiving. */
            via?: FeatureFlagArchivedSource
        }
    ) => {
        featureFlagActiveUpdate: FeatureFlagType
        payload?: {
            archived: boolean
            /** Telemetry source; only meaningful (and only captured) when archiving, not unarchiving. */
            via?: FeatureFlagArchivedSource
        }
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface featureFlagLogicMeta {
    key: number | 'link' | 'new'
    sharedListeners: {
        checkDependentFlagsAndConfirm: (
            payload: {
                onConfirm: () => void
                onDisableAndArchive?: () => void
                originalFlag: FeatureFlagType | null
                requireStatusConfirmation?: boolean
                updatedFlag: Partial<FeatureFlagType>
            },
            breakpoint: BreakPointFunction,
            action: {
                type: string
                payload: {
                    onConfirm: () => void
                    onDisableAndArchive?: () => void
                    originalFlag: FeatureFlagType | null
                    requireStatusConfirmation?: boolean
                    updatedFlag: Partial<FeatureFlagType>
                }
            },
            previousState: any
        ) => void | Promise<void>
        showDependentFlagsConfirmation: (
            payload: {
                dependentFlags: DependentFlag[]
                isBeingDisabled?: boolean
                onConfirm: () => void
                onDisableAndArchive?: () => void
                originalFlag: FeatureFlagType | null
                requireStatusConfirmation?: boolean
                updatedFlag: Partial<FeatureFlagType>
            },
            breakpoint: BreakPointFunction,
            action: {
                type: string
                payload: {
                    dependentFlags: DependentFlag[]
                    isBeingDisabled?: boolean
                    onConfirm: () => void
                    onDisableAndArchive?: () => void
                    originalFlag: FeatureFlagType | null
                    requireStatusConfirmation?: boolean
                    updatedFlag: Partial<FeatureFlagType>
                }
            },
            previousState: any
        ) => void | Promise<void>
    }
    __keaTypeGenInternalSelectorTypes: {
        props: (arg: any) => any
        availableTabs: (featureFlag: FeatureFlagType, props: any, enabledFeatures: FeatureFlagsSet) => FeatureFlagsTab[]
        configFormat: (featureFlag: FeatureFlagType) => FeatureFlagConfigFormat
        asksRollbackReason: (enabledFeatures: FeatureFlagsSet, configFormat: FeatureFlagConfigFormat) => boolean
        editorKind: (
            props: any,
            isEditingFlag: boolean,
            featureFlag: FeatureFlagType,
            enabledFeatures: FeatureFlagsSet,
            searchParams: Record<string, any>
        ) => FeatureFlagEditorKind
        rowVersionToken: (featureFlag: FeatureFlagType) => {
            version?: number
        }
        activeTab: (selectedTab: FeatureFlagsTab, availableTabs: FeatureFlagsTab[]) => FeatureFlagsTab
        hasUnsavedChanges: (featureFlag: FeatureFlagType, originalFeatureFlag: FeatureFlagType | null) => boolean
        isFormDirty: (
            originalFeatureFlag: FeatureFlagType | null,
            hasUnsavedChanges: boolean,
            featureFlagChanged: boolean
        ) => boolean
        multivariateEnabled: (featureFlag: FeatureFlagType) => boolean
        flagType: (featureFlag: FeatureFlagType) => 'boolean' | 'multivariate' | 'remote_config'
        flagTypeString: (
            featureFlag: FeatureFlagType
        ) =>
            | 'Multiple variants with rollout percentages (A/B/n test)'
            | 'Release toggle (boolean)'
            | 'Remote configuration (single payload)'
        roleBasedAccessEnabled: (
            hasAvailableFeature: (feature: AvailableFeature, currentUsage?: number) => boolean
        ) => boolean
        variants: (featureFlag: FeatureFlagType) => MultivariateFlagVariant[]
        nonEmptyVariants: (variants: MultivariateFlagVariant[]) => MultivariateFlagVariant[]
        aggregationTargetName: (
            featureFlag: FeatureFlagType,
            aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun
        ) => string
        breadcrumbs: (featureFlag: FeatureFlagType, searchParams: Record<string, any>) => Breadcrumb[]
        projectTreeRef: (arg: number | 'link' | 'new') => ProjectTreeRef
        sidePanelContext: (featureFlag: FeatureFlagType) => SidePanelSceneContext | null
        recordingFilterForFlag: (featureFlag: FeatureFlagType) => Partial<RecordingUniversalFilters>
        currentKeyConflict: (
            keyConflict: FeatureFlagKeyConflict | null,
            featureFlag: FeatureFlagType
        ) => FeatureFlagKeyConflict | null
        hasEarlyAccessFeatures: (featureFlag: FeatureFlagType) => boolean
        tagsRequired: (currentTeam: TeamPublicType | TeamType | null) => boolean
        advancedPanelOpen: (
            advancedExpanded: boolean | null,
            expandAdvancedOnEdit: boolean,
            tagsRequired: boolean,
            featureFlag: FeatureFlagType
        ) => boolean
        earlyAccessFeaturesList: (featureFlag: FeatureFlagType) => MinimalEarlyAccessFeatureType[]
        featureFlagKey: (featureFlag: FeatureFlagType) => string
        canCreateEarlyAccessFeature: (featureFlag: FeatureFlagType, variants: MultivariateFlagVariant[]) => boolean
        hasSurveys: (featureFlag: FeatureFlagType) => boolean | null
        alsoCreateInProjectOptions: (
            currentOrganization: OrganizationType | null,
            currentProjectId: number | null
        ) => ProjectSelectOption[]
        hasEncryptedPayloadBeenSaved: (featureFlag: FeatureFlagType, props: any) => boolean | undefined
        hasExperiment: (featureFlag: FeatureFlagType) => boolean | null
        showStaleFlagBanner: (featureFlag: FeatureFlagType, flagStatus: FeatureFlagStatusResponseApi | null) => boolean
        deletedCohortFilters: (featureFlag: FeatureFlagType) => CohortPropertyFilter[]
        isDraftExperiment: (experiment: any) => boolean
        properties: (featureFlag: FeatureFlagType) => AnyPropertyFilter[]
        savedVariantKeys: (originalFeatureFlag: FeatureFlagType | null) => string[]
        variantErrors: (variants: MultivariateFlagVariant[], savedVariantKeys: string[]) => VariantError[]
        repeatsValue: (
            isRecurring: boolean,
            cronExpression: string | null,
            recurrenceInterval: RecurrenceInterval | null
        ) => RecurrenceInterval | 'cron' | 'none'
        cronPreview: (cronExpression: string | null) => string | null
        customPairEnableCronPreview: (customPairEnableCron: string) => string | null
        customPairDisableCronPreview: (customPairDisableCron: string) => string | null
        canCreatePairedSchedule: (
            schedulePreset: PairedPresetKey | null,
            customPairEnableCron: string,
            customPairDisableCron: string,
            customPairEnableCronPreview: string | null,
            customPairDisableCronPreview: string | null
        ) => boolean
        activeRecurringSchedules: (scheduledChanges: ScheduledChangeType[]) => ScheduledChangeType[]
        pausedRecurringSchedules: (scheduledChanges: ScheduledChangeType[]) => ScheduledChangeType[]
        upcomingOneTimeSchedules: (scheduledChanges: ScheduledChangeType[]) => ScheduledChangeType[]
        completedSchedules: (scheduledChanges: ScheduledChangeType[]) => ScheduledChangeType[]
        activeSchedules: (
            activeRecurringSchedules: ScheduledChangeType[],
            pausedRecurringSchedules: ScheduledChangeType[],
            upcomingOneTimeSchedules: ScheduledChangeType[]
        ) => ScheduledChangeType[]
        scheduleTimelineOccurrences: (
            scheduledChanges: ScheduledChangeType[],
            featureFlag: FeatureFlagType
        ) => ScheduleOccurrence[]
        scheduleFormCollapsible: (activeSchedules: ScheduledChangeType[]) => boolean
        scheduleFormState: (
            scheduleFormManuallyExpanded: boolean | null,
            scheduleFormCollapsible: boolean,
            scheduledChangesLoading: boolean,
            scheduledChangesLoaded: boolean
        ) => ScheduleFormState
        emailDomain: (user: UserType | null) => string
        templates: (emailDomain: string) => Array<{
            description: string
            getValues: (filters: FeatureFlagFilters) => Partial<FeatureFlagType>
            id: string
            name: string
        }>
    }
    __keaTypeGenInternalReducerActions: {
        'location changed (kea.router)': ({
            method,
            pathname,
            search,
            searchParams,
            hash,
            hashParams,
            initial,
            url,
            routerState,
        }: LocationChangedPayload) => {
            payload: {
                hash: string
                hashParams: Record<string, any>
                initial: boolean
                method: 'POP' | 'PUSH' | 'REPLACE'
                pathname: string
                routerState: Record<string, any>
                search: string
                searchParams: Record<string, any>
                url: string
            }
            type: 'location changed (kea.router)'
        }
    }
}

export type featureFlagLogicType = MakeLogicType<
    featureFlagLogicValues,
    featureFlagLogicActions,
    FeatureFlagLogicProps,
    featureFlagLogicMeta
>

export const featureFlagLogic = kea<featureFlagLogicType>([
    path(['scenes', 'feature-flags', 'featureFlagLogic']),
    props({} as FeatureFlagLogicProps),
    key(({ id }) => id ?? 'unknown'),
    connect(() => ({
        values: [
            teamLogic,
            ['currentTeam', 'currentTeamId'],
            projectLogic,
            ['currentProjectId'],
            groupsModel,
            ['aggregationLabel'],
            userLogic,
            ['hasAvailableFeature', 'user'],
            organizationLogic,
            ['currentOrganization', 'currentOrganizationId'],
            enabledFeaturesLogic,
            ['featureFlags as enabledFeatures'],
            defaultEvaluationContextsLogic,
            ['defaultEvaluationContexts'],
            defaultReleaseConditionsLogic,
            ['defaultReleaseConditions'],
        ],
        actions: [
            featureFlagsLogic,
            ['updateFlag', 'deleteFlag'],
            sidePanelStateLogic,
            ['closeSidePanel'],
            teamLogic,
            ['addProductIntent'],
            defaultEvaluationContextsLogic,
            ['loadDefaultEvaluationContexts'],
            defaultReleaseConditionsLogic,
            ['loadDefaultReleaseConditions'],
        ],
    })),
    actions({
        setFeatureFlag: (featureFlag: FeatureFlagType) => ({ featureFlag }),
        // Re-establishes the saved-state baseline the unsaved-changes guard diffs against.
        // Only dispatch with server-authoritative state, so in-progress edits stay dirty.
        setOriginalFeatureFlag: (featureFlag: FeatureFlagType | null) => ({ featureFlag }),
        // A new flag starts disabled while enabling needs approval. The baseline follows, so the
        // unsaved-changes guard does not count the forced value as an edit.
        startNewFlagDisabled: true,
        refreshFeatureFlagAfterAgentChange: true,
        setFeatureFlagFilters: (filters: FeatureFlagFilters, errors: any) => ({ filters, errors }),
        setSelectedTab: (tab: FeatureFlagsTab) => ({ tab }),
        setFeatureFlagMissing: true,
        setFeatureFlagLoadFailed: true,
        deleteFeatureFlag: (featureFlag: Partial<FeatureFlagType>) => ({ featureFlag }),
        setRemoteConfigEnabled: (enabled: boolean) => ({ enabled }),
        // The rules v2 editor keeps its draft in its own logic; this mirrors whether it has unsaved edits.
        setRulesV2DraftDirty: (dirty: boolean) => ({ dirty }),
        resetEncryptedPayload: () => ({}),
        setMultivariateEnabled: (enabled: boolean) => ({ enabled }),
        setMultivariateOptions: (multivariateOptions: MultivariateFlagOptions | null) => ({ multivariateOptions }),
        addVariant: true,
        duplicateVariant: (index: number) => ({ index }),
        removeVariant: (index: number) => ({ index }),
        moveVariantUp: (index: number) => ({ index }),
        moveVariantDown: (index: number) => ({ index }),
        reorderVariants: (fromIndex: number, toIndex: number) => ({ fromIndex, toIndex }),
        editFeatureFlag: (editing: boolean, options?: { expandAdvanced?: boolean }) => ({
            editing,
            expandAdvanced: options?.expandAdvanced ?? false,
        }),
        distributeVariantsEqually: true,
        setCopyDestinationProject: (id: number | null) => ({ id }),
        setAlsoCreateInProjects: (projectIds: number[]) => ({ projectIds }),
        setCopySchedule: (copySchedule: boolean) => ({ copySchedule }),
        setDisableCopiedFlag: (disableCopiedFlag: boolean) => ({ disableCopiedFlag }),
        setCopyDependencies: (copyDependencies: boolean) => ({ copyDependencies }),
        loadCopyDependencyRequirements: true,
        loadCopyDependencyRequirementsSuccess: (
            copyDependencyRequirements: CopyFlagsDependencyRequirementsResponseApi | null
        ) => ({ copyDependencyRequirements }),
        loadCopyDependencyRequirementsFailure: (error: string, errorObject?: unknown) => ({ error, errorObject }),
        setScheduleDateMarker: (dateMarker: any) => ({ dateMarker }),
        setSchedulePickedDay: (day: Dayjs | null) => ({ day }),
        setScheduleFormExpanded: (expanded: boolean) => ({ expanded }),
        resetScheduleFormExpanded: true,
        setSchedulePayload: (
            filters: FeatureFlagFilters | null,
            active: FeatureFlagType['active'] | null,
            errors?: any,
            variants?: MultivariateFlagVariant[] | null,
            payloads?: Record<string, any> | null
        ) => ({ filters, active, errors, variants, payloads }),
        setScheduledChangeOperation: (changeType: ScheduledChangeOperationType) => ({ changeType }),
        setIsRecurring: (isRecurring: boolean) => ({ isRecurring }),
        setRecurrenceInterval: (interval: RecurrenceInterval | null) => ({ interval }),
        setCronExpression: (cronExpression: string | null) => ({ cronExpression }),
        setRepeatsValue: (value: RecurrenceInterval | 'none' | 'cron') => ({ value }),
        setEndDate: (endDate: Dayjs | null) => ({ endDate }),
        stopRecurringScheduledChange: (scheduledChangeId: number) => ({ scheduledChangeId }),
        resumeRecurringScheduledChange: (scheduledChangeId: number) => ({ scheduledChangeId }),
        setSchedulePreset: (preset: PairedPresetKey | null) => ({ preset }),
        setCustomPairCron: (which: 'enable' | 'disable', expression: string) => ({ which, expression }),
        createPairedSchedule: true,
        setAccessDeniedToFeatureFlag: true,
        toggleFeatureFlagActive: (active: boolean) => ({ active }),
        askRollbackReason: (source: RollbackReasonSource) => ({ source }),
        toggleProjectFlagActive: (teamId: number, flagId: number, active: boolean) => ({ teamId, flagId, active }),
        projectFlagActiveUpdated: (teamId: number, flagId: number, active: boolean) => ({ teamId, flagId, active }),
        projectFlagActiveUpdateFailed: (teamId: number, flagId: number) => ({ teamId, flagId }),
        submitFeatureFlagWithValidation: (featureFlag: Partial<FeatureFlagType>) => ({ featureFlag }),
        setBucketingIdentifier: (bucketingIdentifier: FeatureFlagBucketingIdentifier | null) => ({
            bucketingIdentifier,
        }),
        showDependentFlagsConfirmation: (payload: {
            originalFlag: FeatureFlagType | null
            updatedFlag: Partial<FeatureFlagType>
            onConfirm: () => void
            dependentFlags: DependentFlag[]
            isBeingDisabled?: boolean
            requireStatusConfirmation?: boolean
            onDisableAndArchive?: () => void
        }) => payload,
        saveDescriptionInline: (name: string) => ({ name }),
        saveTagsInline: (tags: string[]) => ({ tags }),
        saveSidebarTags: (tags: string[], evaluationContexts?: string[]) => ({ tags, evaluationContexts }),
        // V2 form UI actions
        setShowImplementation: (show: boolean) => ({ show }),
        setOpenVariants: (openVariants: string[]) => ({ openVariants }),
        setAdvancedExpanded: (expanded: boolean) => ({ expanded }),
        setPayloadExpanded: (expanded: boolean) => ({ expanded }),
        setTemplateExpanded: (expanded: boolean) => ({ expanded }),
        applyUrlTemplate: (templateId: string) => ({ templateId }),
        applyTemplate: (templateId: string) => ({ templateId }),
        setFlagIntent: (intent: FlagIntent | null) => ({ intent }),
        applyUrlIntent: true,
        applyScheduleDefaultsFromFlag: true,
    }),
    forms(({ actions, values }) => ({
        featureFlag: {
            defaults: {
                ...NEW_FLAG,
                ensure_experience_continuity: values.currentTeam?.flags_persistence_default || false,
            },
            errors: ({ key, filters, is_remote_configuration, tags }) => {
                const rolloutSumError = validateVariantRolloutSum(filters?.multivariate?.variants)
                return {
                    key: validateFeatureFlagKey(key),
                    // Cast because kea-forms types a `string[]` field's error as `string[]`, while
                    // LemonField only renders a plain string.
                    tags: validateFeatureFlagTags(tags, {
                        required: values.tagsRequired,
                        isNewFlag: !values.featureFlag.id,
                        hadTags: !!values.originalFeatureFlag?.tags?.length,
                    }) as any,
                    filters: {
                        multivariate: {
                            variants: filters?.multivariate?.variants?.map(
                                ({ key: variantKey }: MultivariateFlagVariant) => ({
                                    key: validateFeatureFlagVariantKey(variantKey, values.savedVariantKeys),
                                    // One string on the array key (the usual form) can't say which
                                    // panels to expand, so the set-level error fans out per index.
                                    rollout_percentage: rolloutSumError,
                                })
                            ),
                        },
                        groups: values.propertySelectErrors as DeepPartialMap<
                            FeatureFlagGroupType,
                            ValidationErrorType
                        >[],
                        payloads: {
                            true: validatePayloadRequired(is_remote_configuration, filters?.payloads?.['true']),
                        } as any,
                        // Forced any cast necessary to prevent Kea's typechecking from raising "Type instantiation
                        // is excessively deep and possibly infinite" error
                    },
                }
            },
            submit: async () => {
                // Validation/save uses reducer state in submitFeatureFlagWithValidation; kea-forms can omit nested updates from setFeatureFlagFilters.
                await actions.submitFeatureFlagWithValidation({} as Partial<FeatureFlagType>)
            },
        },
    })),
    reducers({
        rulesV2DraftDirty: [false, { setRulesV2DraftDirty: (_, { dirty }) => dirty }],
        // Read by the refresh loader, which samples it around its request to tell whether newer
        // state landed while the request was open.
        flagMutationCount: [
            0,
            {
                // loadFeatureFlagSuccess re-baselines in the reducer below rather than dispatching
                // setOriginalFeatureFlag, so it has to be counted separately.
                loadFeatureFlagSuccess: (state) => state + 1,
                setOriginalFeatureFlag: (state) => state + 1,
            },
        ],
        flagReplacementCount: [
            0,
            {
                loadFeatureFlagSuccess: (state) => state + 1,
                saveFeatureFlagSuccess: (state) => state + 1,
            },
        ],
        originalFeatureFlag: [
            null as FeatureFlagType | null,
            {
                // Baseline the saved server state on load. NOT on every setFeatureFlag: a
                // mid-edit setFeatureFlag (tag save, active/archive sync, cache reconcile) would
                // otherwise re-baseline to the already-edited working copy, making the
                // unsaved-changes guard read clean and silently discard release-condition edits on
                // navigation. Server-authoritative re-baselines flow through setOriginalFeatureFlag.
                loadFeatureFlagSuccess: (_, { featureFlag }) => toFeatureFlagBaseline(featureFlag),
                setOriginalFeatureFlag: (_, { featureFlag }) => featureFlag,
                startNewFlagDisabled: (state) => (state ? { ...state, active: false } : state),
            },
        ],
        featureFlag: [
            { ...NEW_FLAG } as FeatureFlagType,
            {
                setFeatureFlag: (_, { featureFlag }) => {
                    return featureFlag
                },
                startNewFlagDisabled: (state) => ({ ...state, active: false }),
                setFeatureFlagFilters: (state, { filters }) => {
                    if (!state) {
                        return state
                    }
                    return {
                        ...state,
                        filters: {
                            ...filters,
                            // Preserve current payloads: this action only carries release-condition changes;
                            // the child component's payloads snapshot is always stale.
                            payloads: state.filters.payloads,
                        },
                    }
                },
                setMultivariateOptions: (state, { multivariateOptions }) => {
                    if (!state || !isV1FeatureFlagConfig(state.filters)) {
                        return state
                    }
                    const variantsSet = new Set(multivariateOptions?.variants.map((variant) => variant.key))
                    const groups = state.filters.groups.map((group) =>
                        !group.variant || variantsSet.has(group.variant) ? group : { ...group, variant: null }
                    )
                    const oldPayloads = state.filters.payloads ?? {}
                    const payloads: Record<string, JsonType> = {}
                    for (const variantKey of Object.keys(oldPayloads)) {
                        if (variantsSet.has(variantKey)) {
                            payloads[variantKey] = oldPayloads[variantKey]
                        }
                    }
                    return {
                        ...state,
                        filters: { ...state.filters, groups, payloads, multivariate: multivariateOptions },
                    }
                },
                setRemoteConfigEnabled: (state, { enabled }) => {
                    if (!state) {
                        return state
                    }

                    return {
                        ...state,
                        is_remote_configuration: enabled,
                    }
                },
                setBucketingIdentifier: (state, { bucketingIdentifier }) => {
                    if (!state) {
                        return state
                    }

                    return {
                        ...state,
                        bucketing_identifier: bucketingIdentifier,
                    }
                },
                resetEncryptedPayload: (state) => {
                    if (!state || !isV1FeatureFlagConfig(state.filters)) {
                        return state
                    }

                    return {
                        ...state,
                        filters: {
                            ...state.filters,
                            payloads: { true: '' },
                        },
                        has_encrypted_payloads: false,
                    }
                },
                addVariant: (state) => {
                    if (!state || !isV1FeatureFlagConfig(state.filters)) {
                        return state
                    }
                    const variants = [...(state.filters.multivariate?.variants || [])]
                    return {
                        ...state,
                        filters: {
                            ...state.filters,
                            multivariate: {
                                ...state.filters.multivariate,
                                variants: [...variants, NEW_VARIANT],
                            },
                        },
                    }
                },
                removeVariant: (state, { index }) => {
                    if (!state || !isV1FeatureFlagConfig(state.filters)) {
                        return state
                    }
                    const variants = [...(state.filters.multivariate?.variants || [])]
                    variants.splice(index, 1)

                    const currentPayloads = { ...state.filters.payloads }
                    const newPayloads: Record<number, any> = {}

                    // TRICKY: In addition to modifying the variant array, we also need to shift the payload indices
                    // because the variant array is being modified and we need to make sure that the payloads object
                    // stays in sync with the variant array.
                    Object.keys(currentPayloads).forEach((key) => {
                        const payloadIndex = parseInt(key)
                        if (payloadIndex > index) {
                            newPayloads[payloadIndex - 1] = currentPayloads[payloadIndex]
                        } else if (payloadIndex < index) {
                            newPayloads[payloadIndex] = currentPayloads[payloadIndex]
                        }
                    })

                    return {
                        ...state,
                        filters: {
                            ...state.filters,
                            multivariate: {
                                ...state.filters.multivariate,
                                variants,
                            },
                            payloads: newPayloads,
                        },
                    }
                },
                moveVariantUp: (state, { index }) => {
                    if (!state || index <= 0) {
                        return state
                    }
                    const variants = state.filters.multivariate?.variants || []
                    if (index >= variants.length) {
                        return state
                    }
                    return reorderVariantState(state, variants, index, index - 1)
                },
                moveVariantDown: (state, { index }) => {
                    if (!state) {
                        return state
                    }
                    const variants = state.filters.multivariate?.variants || []
                    if (index < 0 || index >= variants.length - 1) {
                        return state
                    }
                    return reorderVariantState(state, variants, index, index + 1)
                },
                reorderVariants: (state, { fromIndex, toIndex }) => {
                    if (!state) {
                        return state
                    }
                    const variants = state.filters.multivariate?.variants || []
                    if (
                        fromIndex < 0 ||
                        fromIndex >= variants.length ||
                        toIndex < 0 ||
                        toIndex >= variants.length ||
                        fromIndex === toIndex
                    ) {
                        return state
                    }
                    return reorderVariantState(state, variants, fromIndex, toIndex)
                },
                distributeVariantsEqually: (state) => {
                    // Adjust the variants to be as evenly distributed as possible,
                    // taking integer rounding into account
                    if (!state || !isV1FeatureFlagConfig(state.filters)) {
                        return state
                    }
                    const variants = [...(state.filters.multivariate?.variants || [])]
                    const numVariants = variants.length
                    if (numVariants > 0 && numVariants <= 100) {
                        const percentageRounded = Math.round(100 / numVariants)
                        const totalRounded = percentageRounded * numVariants
                        const delta = totalRounded - 100
                        variants.forEach((variant, index) => {
                            variants[index] = { ...variant, rollout_percentage: percentageRounded }
                        })
                        // Apply the rounding error to the last index
                        variants[numVariants - 1] = {
                            ...variants[numVariants - 1],
                            rollout_percentage: percentageRounded - delta,
                        }
                    }
                    return {
                        ...state,
                        filters: {
                            ...state.filters,
                            multivariate: {
                                ...state.filters.multivariate,
                                variants,
                            },
                        },
                    }
                },
                createEarlyAccessFeatureSuccess: (state, { newEarlyAccessFeature }) => {
                    if (!state) {
                        return state
                    }
                    return {
                        ...state,
                        features: [
                            ...(state.features || []),
                            {
                                id: newEarlyAccessFeature.id,
                                name: newEarlyAccessFeature.name,
                                description: newEarlyAccessFeature.description,
                                stage: newEarlyAccessFeature.stage,
                                documentationUrl: newEarlyAccessFeature.documentation_url,
                                flagKey: newEarlyAccessFeature.feature_flag?.key ?? null,
                                payload: newEarlyAccessFeature.payload,
                            },
                        ],
                    }
                },
                createSurveySuccess: (state, { newSurvey }) => {
                    if (!state) {
                        return state
                    }
                    return {
                        ...state,
                        surveys: [...(state.surveys || []), newSurvey],
                    }
                },
            },
        ],
        accessDeniedToFeatureFlag: [false, { setAccessDeniedToFeatureFlag: () => true }],
        propertySelectErrors: [
            null as any,
            {
                setFeatureFlagFilters: (_, { errors }) => {
                    return errors
                },
            },
        ],
        selectedTab: [
            FeatureFlagsTab.OVERVIEW as FeatureFlagsTab,
            {
                setSelectedTab: (_, { tab }) => tab,
            },
        ],
        featureFlagMissing: [false, { setFeatureFlagMissing: () => true, loadFeatureFlagSuccess: () => false }],
        // A retry does not clear this, so the retry banner stays mounted and shows its spinner.
        featureFlagLoadFailed: [
            false,
            {
                setFeatureFlagLoadFailed: () => true,
                setFeatureFlagMissing: () => false,
                setAccessDeniedToFeatureFlag: () => false,
                loadFeatureFlagSuccess: () => false,
            },
        ],
        isEditingFlag: [
            false,
            {
                editFeatureFlag: (_, { editing }) => editing,
            },
        ],
        expandAdvancedOnEdit: [
            false,
            {
                editFeatureFlag: (_, { expandAdvanced }) => expandAdvanced,
            },
        ],
        copyDestinationProject: [
            null as number | null,
            {
                setCopyDestinationProject: (_, { id }) => id,
            },
        ],
        alsoCreateInProjects: [
            [] as number[],
            {
                setAlsoCreateInProjects: (_, { projectIds }) => projectIds,
                saveFeatureFlagSuccess: () => [],
            },
        ],
        projectFlagsToggling: [
            {} as Record<string, boolean>,
            {
                toggleProjectFlagActive: (state, { teamId, flagId }) => ({
                    ...state,
                    [flagToggleKey(teamId, flagId)]: true,
                }),
                projectFlagActiveUpdated: (state, { teamId, flagId }) => {
                    const { [flagToggleKey(teamId, flagId)]: _, ...rest } = state
                    return rest
                },
                projectFlagActiveUpdateFailed: (state, { teamId, flagId }) => {
                    const { [flagToggleKey(teamId, flagId)]: _, ...rest } = state
                    return rest
                },
            },
        ],
        copySchedule: [
            false as boolean,
            {
                setCopySchedule: (_, { copySchedule }) => copySchedule,
            },
        ],
        disableCopiedFlag: [
            false as boolean,
            {
                setDisableCopiedFlag: (_, { disableCopiedFlag }) => disableCopiedFlag,
            },
        ],
        copyDependencies: [
            false as boolean,
            {
                setCopyDependencies: (_, { copyDependencies }) => copyDependencies,
                loadCopyDependencyRequirementsSuccess: (state, { copyDependencyRequirements }) =>
                    copyDependencyRequirements?.can_copy_dependencies ? state : false,
                loadCopyDependencyRequirementsFailure: () => false,
                setCopyDestinationProject: () => false,
                loadFeatureFlagSuccess: () => false,
                setFeatureFlag: () => false,
                copyFlagSuccess: () => false,
            },
        ],
        copyDependencyRequirements: [
            null as CopyFlagsDependencyRequirementsResponseApi | null,
            {
                loadCopyDependencyRequirements: () => null,
                loadCopyDependencyRequirementsSuccess: (_, { copyDependencyRequirements }) =>
                    copyDependencyRequirements,
                loadCopyDependencyRequirementsFailure: () => COPY_DEPENDENCY_REQUIREMENTS_UNAVAILABLE,
                setCopyDestinationProject: () => null,
                loadFeatureFlagSuccess: () => null,
                setFeatureFlag: () => null,
            },
        ],
        copyDependencyRequirementsLoading: [
            false,
            {
                loadCopyDependencyRequirements: () => true,
                loadCopyDependencyRequirementsSuccess: () => false,
                loadCopyDependencyRequirementsFailure: () => false,
            },
        ],
        scheduleDateMarker: [
            null as any,
            {
                setScheduleDateMarker: (_, { dateMarker }) => dateMarker,
            },
        ],
        // The day last picked in the date picker. Kept apart from scheduleDateMarker, which each
        // cron edit overwrites, so a cron typed after picking a day still searches from that day.
        schedulePickedDay: [
            null as Dayjs | null,
            {
                setSchedulePickedDay: (_, { day }) => day,
                // A null marker means the form was reset or the picker was cleared, so drop the picked day
                setScheduleDateMarker: (state, { dateMarker }) => (dateMarker ? state : null),
            },
        ],
        // Null until the user opens or closes the form; the default is derived from
        // whether the flag already has active schedules (see scheduleFormState).
        scheduleFormManuallyExpanded: [
            null as boolean | null,
            {
                setScheduleFormExpanded: (_, { expanded }) => expanded,
                // A create adds to the plan, so the form returns to the default that the plan
                // implies. Without this the form stays open for the rest of the mount, and the
                // "Schedule a change" button stays hidden behind it.
                createScheduledChangeSuccess: () => null,
                resetScheduleFormExpanded: () => null,
            },
        ],
        // Distinguishes the first load from refetches, so the schedule header only
        // shows a skeleton once per mount instead of on every reload after a mutation.
        scheduledChangesLoaded: [
            false,
            {
                loadScheduledChangesSuccess: () => true,
                loadScheduledChangesFailure: () => true,
            },
        ],
        schedulePayload: [
            {
                filters: { ...NEW_FLAG.filters },
                active: NEW_FLAG.active,
                variants: undefined,
                payloads: undefined,
            } as ScheduleFlagPayload,
            {
                setSchedulePayload: (state, { filters, active, variants, payloads }) => {
                    return {
                        filters: filters === null ? state.filters : filters,
                        active: active === null ? state.active : active,
                        variants: variants === null ? state.variants : variants,
                        payloads: payloads === null ? state.payloads : payloads,
                    }
                },
            },
        ],
        schedulePayloadErrors: [
            null as any,
            {
                setSchedulePayload: (state, { errors }) => {
                    return errors === null || errors === undefined ? state : errors
                },
            },
        ],
        scheduledChangeOperation: [
            ScheduledChangeOperationType.AddReleaseCondition as ScheduledChangeOperationType,
            {
                setScheduledChangeOperation: (_, { changeType }) => changeType,
            },
        ],
        isRecurring: [
            false,
            {
                setIsRecurring: (_, { isRecurring }) => isRecurring,
                // Reset when switching to AddReleaseCondition (recurring not supported for that operation)
                setScheduledChangeOperation: (state, { changeType }) =>
                    changeType === ScheduledChangeOperationType.AddReleaseCondition ? false : state,
            },
        ],
        recurrenceInterval: [
            null as RecurrenceInterval | null,
            {
                setRecurrenceInterval: (_, { interval }) => interval,
                // Reset when switching to AddReleaseCondition (recurring not supported for that operation)
                setScheduledChangeOperation: (state, { changeType }) =>
                    changeType === ScheduledChangeOperationType.AddReleaseCondition ? null : state,
            },
        ],
        cronExpression: [
            null as string | null,
            {
                setCronExpression: (_, { cronExpression }) => cronExpression,
                setScheduledChangeOperation: (state, { changeType }) =>
                    changeType === ScheduledChangeOperationType.AddReleaseCondition ? null : state,
            },
        ],
        endDate: [
            null as Dayjs | null,
            {
                setEndDate: (_, { endDate }) => endDate,
                // Reset when switching to AddReleaseCondition (recurring not supported for that operation)
                setScheduledChangeOperation: (state, { changeType }) =>
                    changeType === ScheduledChangeOperationType.AddReleaseCondition ? null : state,
            },
        ],
        // Paired schedule preset state
        schedulePreset: [
            null as PairedPresetKey | null,
            {
                setSchedulePreset: (_, { preset }) => preset,
                // Reset preset when switching operations or after successful creation
                setScheduledChangeOperation: () => null,
                createScheduledChangeSuccess: () => null,
            },
        ],
        customPairEnableCron: [
            '' as string,
            {
                setCustomPairCron: (state, { which, expression }) => (which === 'enable' ? expression : state),
                setSchedulePreset: () => '',
            },
        ],
        customPairDisableCron: [
            '' as string,
            {
                setCustomPairCron: (state, { which, expression }) => (which === 'disable' ? expression : state),
                setSchedulePreset: () => '',
            },
        ],
        // V2 form UI state
        showImplementation: [
            false,
            {
                setShowImplementation: (_, { show }) => show,
            },
        ],
        openVariants: [
            [] as string[],
            {
                setOpenVariants: (_, { openVariants }) => openVariants,
                moveVariantUp: (state, { index }) => {
                    // Remap openVariants when variants are reordered
                    return remapOpenVariantsAfterReorder(state, index, index - 1)
                },
                moveVariantDown: (state, { index }) => {
                    // Remap openVariants when variants are reordered
                    return remapOpenVariantsAfterReorder(state, index, index + 1)
                },
                reorderVariants: (state, { fromIndex, toIndex }) => {
                    // Remap openVariants when variants are reordered
                    return remapOpenVariantsAfterReorder(state, fromIndex, toIndex)
                },
            },
        ],
        advancedExpanded: [
            // `null` means the person has not touched the panel yet, so `advancedPanelOpen` still
            // decides for them. Re-entering edit mode returns to that, so the overview pencil can
            // reopen the panel after they collapsed it in an earlier edit.
            null as boolean | null,
            {
                setAdvancedExpanded: (_, { expanded }) => expanded,
                editFeatureFlag: () => null,
            },
        ],
        payloadExpanded: [
            false,
            {
                setPayloadExpanded: (_, { expanded }) => expanded,
                loadFeatureFlagSuccess: (_, { featureFlag }) => !!featureFlag?.filters?.payloads?.['true'],
            },
        ],
        templateExpanded: [
            true,
            {
                setTemplateExpanded: (_, { expanded }) => expanded,
                // Collapse when a template is applied from URL
                applyUrlTemplate: () => false,
                // Reset to open when loading a new flag
                loadFeatureFlag: () => true,
            },
        ],
        urlTemplateApplied: [
            false,
            {
                applyUrlTemplate: () => true,
                loadFeatureFlag: () => false,
            },
        ],
        urlIntentApplied: [
            false,
            {
                applyUrlIntent: () => true,
                loadFeatureFlag: () => false,
            },
        ],
        // Unlike urlTemplateApplied/urlIntentApplied, this does not reset on loadFeatureFlag:
        // it corrects the schedule form's default exactly once, the first time the real flag
        // loads. Resetting it on every load would let a later reload (e.g. clicking Edit)
        // reapply the default and wipe a scheduled change the user is still drafting.
        scheduleDefaultsAppliedFromFlag: [
            false,
            {
                applyScheduleDefaultsFromFlag: () => true,
            },
        ],
        flagIntent: [
            null as FlagIntent | null,
            {
                setFlagIntent: (_, { intent }) => intent,
                loadFeatureFlag: () => null,
            },
        ],
    }),
    sharedListeners(({ values, actions }) => ({
        checkDependentFlagsAndConfirm: async (payload: {
            originalFlag: FeatureFlagType | null
            updatedFlag: Partial<FeatureFlagType>
            onConfirm: () => void
            requireStatusConfirmation?: boolean
            onDisableAndArchive?: () => void
        }) => {
            const {
                originalFlag,
                updatedFlag,
                onConfirm,
                requireStatusConfirmation = false,
                onDisableAndArchive,
            } = payload
            const isBeingDisabled = !!updatedFlag.id && originalFlag?.active === true && updatedFlag.active === false

            let dependentFlagsForConfirmation: DependentFlag[] = []
            if (isBeingDisabled) {
                // check whether or not this flag is depended on by other flags
                // if it is, we're going to display a warning dialog
                if (values.dependentFlagsLoading) {
                    await Promise.race([
                        new Promise<void>((resolve) => {
                            const poll = (): unknown =>
                                values.dependentFlagsLoading ? setTimeout(poll, 50) : resolve()
                            poll()
                        }),
                        new Promise<void>((resolve) => setTimeout(resolve, FLAG_DEPENDENCY_TIMEOUT_MS)),
                    ])
                }
                dependentFlagsForConfirmation = values.dependentFlags
            }

            actions.showDependentFlagsConfirmation({
                originalFlag,
                updatedFlag,
                onConfirm,
                isBeingDisabled,
                dependentFlags: dependentFlagsForConfirmation,
                requireStatusConfirmation,
                onDisableAndArchive,
            })
        },
        showDependentFlagsConfirmation: (payload: {
            originalFlag: FeatureFlagType | null
            updatedFlag: Partial<FeatureFlagType>
            onConfirm: () => void
            dependentFlags: DependentFlag[]
            isBeingDisabled?: boolean
            requireStatusConfirmation?: boolean
            onDisableAndArchive?: () => void
        }) => {
            const {
                originalFlag,
                updatedFlag,
                onConfirm,
                dependentFlags,
                isBeingDisabled = false,
                requireStatusConfirmation = false,
                onDisableAndArchive,
            } = payload

            const featureFlagConfirmationEnabled = !!values.currentTeam?.feature_flag_confirmation_enabled
            let customConfirmationMessage: string | undefined
            if (featureFlagConfirmationEnabled) {
                customConfirmationMessage = values.currentTeam?.feature_flag_confirmation_message
            }

            const shouldDisplayConfirmation = featureFlagConfirmationEnabled || dependentFlags.length > 0
            // Releasing an existing flag to everyone is always confirmed, whatever the team setting says.
            const releasesToEveryone = flagWentLive(originalFlag, updatedFlag as FeatureFlagType)

            const confirmationShown = checkFeatureFlagConfirmation(
                originalFlag,
                updatedFlag as FeatureFlagType,
                shouldDisplayConfirmation,
                customConfirmationMessage,
                featureFlagConfirmationEnabled,
                onConfirm,
                dependentFlags,
                isBeingDisabled,
                requireStatusConfirmation,
                onDisableAndArchive,
                releasesToEveryone
            )

            // If no confirmation was shown, proceed immediately
            if (!confirmationShown) {
                onConfirm()
            }
        },
    })),
    loaders(({ values, props, actions, cache }) => ({
        featureFlag: {
            loadFeatureFlag: async () => {
                const sourceId = router.values.searchParams.sourceId

                // Only a 404 means the flag is gone. Any other failure says nothing about whether the
                // flag exists, so a page with no server state yet gets a retry banner instead.
                const getFlag = async (fetchFlag: () => Promise<FeatureFlagType>): Promise<FeatureFlagType> => {
                    try {
                        return await fetchFlag()
                    } catch (e: any) {
                        if (isAccessDeniedError(e)) {
                            actions.setAccessDeniedToFeatureFlag()
                        } else if (e?.status === 404) {
                            actions.setFeatureFlagMissing()
                        } else if (!values.originalFeatureFlag) {
                            actions.setFeatureFlagLoadFailed()
                        }
                        throw e
                    }
                }

                // Used when "duplicating a feature flag". This populates the form with the source flag's data.
                const sourceFlag =
                    props.id === 'new' && sourceId
                        ? await getFlag(
                              async () =>
                                  (await featureFlagsRetrieve(
                                      String(values.currentProjectId),
                                      Number(sourceId)
                                  )) as unknown as FeatureFlagType
                          )
                        : null
                if (sourceFlag && !isV1FeatureFlagConfig(sourceFlag.filters)) {
                    // The form edits only v1 documents, so a duplicate link to another version starts a blank flag.
                    lemonToast.error("This flag's configuration format can't be duplicated yet.")
                    router.actions.replace(router.values.location.pathname)
                } else if (sourceFlag) {
                    // But first, remove fields that we don't want to duplicate
                    const {
                        id,
                        created_at,
                        key,
                        deleted,
                        active,
                        created_by,
                        experiment_set,
                        features,
                        surveys,
                        can_edit,
                        user_access_level,
                        status,
                        last_modified_by,
                        ...flagToKeep
                    } = sourceFlag

                    // Remove sourceId from URL
                    router.actions.replace(router.values.location.pathname)

                    const duplicatedFlag = {
                        ...NEW_FLAG,
                        ...flagToKeep,
                        key: '',
                    } as FeatureFlagType

                    return variantKeyToIndexFeatureFlagPayloads(duplicatedFlag)
                }

                if (props.id && props.id !== 'new' && props.id !== 'link') {
                    // Get the flag first to check if it has an experiment
                    const flagId = props.id
                    const retrievedFlag = await getFlag(
                        async () =>
                            (await featureFlagsRetrieve(
                                String(values.currentProjectId),
                                flagId
                            )) as unknown as FeatureFlagType
                    )

                    // If there's an experiment, load it concurrently before returning to prevent UI flicker
                    if (retrievedFlag.experiment_set && retrievedFlag.experiment_set.length > 0) {
                        try {
                            const experiment = await api.experiments.get(retrievedFlag.experiment_set[0])
                            actions.loadExperimentSuccess(experiment)
                        } catch (error) {
                            // If experiment load fails, don't block the flag from loading
                            console.warn('Failed to load experiment:', error)
                        }
                    }

                    return variantKeyToIndexFeatureFlagPayloads(retrievedFlag)
                }
                // For new flags, load default evaluation contexts and set default tags
                if (props.id === 'new') {
                    const flagType = router.values.searchParams.type as FlagType | undefined

                    let baseFlagConfig: typeof NEW_FLAG = {
                        ...NEW_FLAG,
                        ensure_experience_continuity: values.currentTeam?.flags_persistence_default ?? false,
                    }

                    if (flagType !== 'remote_config') {
                        // Use cached value if already loaded; fetch directly if not yet available
                        // to avoid a race where defaultReleaseConditionsLogic's async load hasn't
                        // completed before loadFeatureFlag reads values.defaultReleaseConditions.
                        const conditionsConfig = await resolveDefaultReleaseConditions(
                            values.defaultReleaseConditions,
                            values.currentTeam?.id
                        )
                        if (conditionsConfig?.enabled && conditionsConfig.default_groups?.length > 0) {
                            baseFlagConfig = {
                                ...baseFlagConfig,
                                filters: {
                                    ...baseFlagConfig.filters,
                                    groups: conditionsConfig.default_groups,
                                    aggregation_group_type_index: uniformAggregationGroupTypeIndex(
                                        conditionsConfig.default_groups
                                    ),
                                },
                            }
                        }
                    }

                    const prefilledProperties = router.values.searchParams.properties
                    if (Array.isArray(prefilledProperties) && prefilledProperties.length > 0) {
                        baseFlagConfig = {
                            ...baseFlagConfig,
                            filters: {
                                ...baseFlagConfig.filters,
                                groups: [{ properties: prefilledProperties, rollout_percentage: 100, variant: null }],
                                aggregation_group_type_index: null,
                            },
                        }
                    }

                    const prefilledKey = prefilledFlagKey(router.values.searchParams.key)
                    if (prefilledKey) {
                        baseFlagConfig = { ...baseFlagConfig, key: prefilledKey }
                    }

                    // Apply type-specific configuration
                    if (flagType === 'multivariate') {
                        const prefilledVariants = variantsFromSearchParam(router.values.searchParams.variants)
                        baseFlagConfig = {
                            ...baseFlagConfig,
                            filters: {
                                ...baseFlagConfig.filters,
                                multivariate: {
                                    variants:
                                        prefilledVariants.length > 0
                                            ? prefilledVariants
                                            : EMPTY_MULTIVARIATE_OPTIONS.variants,
                                },
                            },
                        }
                    } else if (flagType === 'remote_config') {
                        baseFlagConfig = {
                            ...baseFlagConfig,
                            is_remote_configuration: true,
                            filters: {
                                ...baseFlagConfig.filters,
                                groups: [{ properties: [], rollout_percentage: 100, variant: null }],
                            },
                        }
                    }

                    if (values.currentTeam?.default_evaluation_contexts_enabled) {
                        try {
                            actions.loadDefaultEvaluationContexts()
                        } catch (error) {
                            // If loading default evaluation contexts fails, continue with empty tags
                            console.warn('Failed to load default evaluation contexts:', error)
                        }
                        const defaultEnvs = values.defaultEvaluationContexts
                        const defaultContexts = defaultEnvs?.default_evaluation_contexts || []

                        return {
                            ...baseFlagConfig,
                            evaluation_contexts: defaultContexts.map((ctx) => ctx.name),
                        }
                    }

                    return baseFlagConfig
                }

                return {
                    ...NEW_FLAG,
                    ensure_experience_continuity: values.currentTeam?.flags_persistence_default ?? false,
                }
            },
            saveFeatureFlag: async (updatedFlag: Partial<FeatureFlagType>) => {
                // Destructure all fields we want to exclude or handle specially
                const flag = cleanFlag(updatedFlag)
                const preparedFlag = indexToVariantKeyFeatureFlagPayloads(flag)

                try {
                    let savedFlag: FeatureFlagType
                    if (!updatedFlag.id) {
                        // Creating a new flag
                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsCreate() from 'products/feature_flags/frontend/generated/api' instead.
                        savedFlag = await api.create(
                            `api/projects/${values.currentProjectId}/feature_flags`,
                            preparedFlag
                        )
                        actions.addProductIntent({
                            product_type: ProductKey.FEATURE_FLAGS,
                            intent_context: ProductIntentContext.FEATURE_FLAG_CREATED,
                        })
                        // Copy into the extra projects inside this loader so featureFlagLoading
                        // stays true until the copies resolve. FeatureFlag.tsx swaps the form for
                        // a skeleton while that flag is set, which blocks a second submit through
                        // the copy phase.
                        await copyNewFlagToAdditionalProjects(
                            values.currentOrganizationId,
                            savedFlag.key,
                            values.currentProjectId,
                            values.alsoCreateInProjects,
                            values.currentOrganization?.teams
                        )
                    } else {
                        // Updating an existing flag - include version in preparedFlag
                        const cachedFlag = featureFlagsLogic
                            .findMounted()
                            ?.values.featureFlags.results.find((flag) => flag.id === props.id)

                        // If we've got a cached flag and the filters have changed, we've updated the release conditions
                        if (cachedFlag && !objectsEqual(cachedFlag?.filters, values.featureFlag.filters)) {
                            globalSetupLogic
                                .findMounted()
                                ?.actions.markTaskAsCompleted(SetupTaskId.UpdateFeatureFlagReleaseConditions)
                        }

                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                        savedFlag = await api.update(
                            `api/projects/${values.currentProjectId}/feature_flags/${updatedFlag.id}`,
                            {
                                ...preparedFlag,
                                original_flag: values.originalFeatureFlag,
                                ...rollbackReasonFields(cache, 'save', values.asksRollbackReason),
                            }
                        )
                    }
                    savedFlag.id && refreshTreeItem('feature_flag', String(savedFlag.id))
                    return variantKeyToIndexFeatureFlagPayloads(savedFlag)
                } catch (error: any) {
                    if (COHORT_REFUSAL_ERROR_CODES.has(error.code)) {
                        reportFailedToCreateFeatureFlagWithCohort(error.code, error.detail)
                    } else if (isAccessDeniedError(error)) {
                        // Mirror the load path's access-denied handling instead of the generic
                        // "Save feature flag failed: ..." toast. The global loaders handler
                        // suppresses its toast for permission_denied, so this is the only message.
                        lemonToast.error(
                            error.detail ||
                                "You don't have permission to edit this feature flag. Contact your administrator to request editing rights."
                        )
                    }
                    // Duplicate-key (`unique`/`key`) is toasted in the saveFeatureFlagFailure listener so
                    // the throw runs immediately and the form doesn't stay skeletoned during the lookup.
                    throw error
                }
            },
            saveSidebarExperimentFeatureFlag: async (updatedFlag: Partial<FeatureFlagType>) => {
                const flag = cleanFlag(updatedFlag)

                const preparedFlag = indexToVariantKeyFeatureFlagPayloads(flag)

                try {
                    let savedFlag: FeatureFlagType
                    if (!updatedFlag.id) {
                        // Creating a new flag
                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsCreate() from 'products/feature_flags/frontend/generated/api' instead.
                        savedFlag = await api.create(
                            `api/projects/${values.currentProjectId}/feature_flags`,
                            preparedFlag
                        )
                    } else {
                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                        savedFlag = await api.update(
                            `api/projects/${values.currentProjectId}/feature_flags/${updatedFlag.id}`,
                            {
                                ...preparedFlag,
                                original_flag: values.originalFeatureFlag,
                            }
                        )
                    }
                    savedFlag.id && refreshTreeItem('feature_flag', String(savedFlag.id))

                    return variantKeyToIndexFeatureFlagPayloads(savedFlag)
                } catch (error: any) {
                    if (COHORT_REFUSAL_ERROR_CODES.has(error.code)) {
                        reportFailedToCreateFeatureFlagWithCohort(error.code, error.detail)
                    }
                    throw error
                }
            },
        },
        // Separate loader for toggling active state - has its own loading state so it doesn't show skeleton
        featureFlagActiveUpdate: [
            null as FeatureFlagType | null,
            {
                updateFeatureFlagActive: async (active: boolean) => {
                    if (!values.featureFlag.id) {
                        throw new Error('Cannot toggle active state of unsaved flag')
                    }
                    // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                    const savedFlag = await api.update(
                        `api/projects/${values.currentProjectId}/feature_flags/${values.featureFlag.id}`,
                        {
                            active,
                            ...values.rowVersionToken,
                            // Turning a flag on never lowers its exposure, so only turning it off asks.
                            ...rollbackReasonFields(cache, 'toggle', values.asksRollbackReason && !active),
                        }
                    )
                    savedFlag.id && refreshTreeItem('feature_flag', String(savedFlag.id))
                    return variantKeyToIndexFeatureFlagPayloads(savedFlag)
                },
                // Shares the featureFlagActiveUpdate loader key (and its loading/success state)
                updateFeatureFlagArchived: async ({
                    archived,
                    via,
                }: {
                    archived: boolean
                    /** Telemetry source; only meaningful (and only captured) when archiving, not unarchiving. */
                    via?: FeatureFlagArchivedSource
                }) => {
                    if (!values.featureFlag.id) {
                        throw new Error('Cannot archive an unsaved flag')
                    }
                    // Archiving also disables the flag — the backend rejects archived+enabled flags
                    // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                    const savedFlag = await api.update(
                        `api/projects/${values.currentProjectId}/feature_flags/${values.featureFlag.id}`,
                        archived
                            ? { archived: true, active: false, ...values.rowVersionToken }
                            : { archived: false, ...values.rowVersionToken }
                    )
                    savedFlag.id && refreshTreeItem('feature_flag', String(savedFlag.id))
                    if (archived && via) {
                        reportFeatureFlagArchived(via)
                    }
                    return variantKeyToIndexFeatureFlagPayloads(savedFlag)
                },
            },
        ],
        featureFlagRestore: [
            null as FeatureFlagType | null,
            {
                restoreFeatureFlag: async (featureFlag: Partial<FeatureFlagType>) => {
                    try {
                        // nosemgrep: prefer-codegen-api -- The generated partial update request type has no `deleted` field.
                        const restoredFlag = await api.update(
                            `api/projects/${values.currentProjectId}/feature_flags/${featureFlag.id}`,
                            { deleted: false, ...rowVersionToken(featureFlag) }
                        )
                        // Restore gives the flag a new tree entry. A delete from another tab or the API leaves the old entry in this tab's tree.
                        deleteFromTree('feature_flag', String(featureFlag.id))
                        refreshTreeItem('feature_flag', String(featureFlag.id))
                        actions.loadFeatureFlag()
                        // The flag is no longer deleted, so its real verdict may differ from the retained
                        // DELETED one. Refetch it so the banner reflects the restored flag.
                        actions.loadFeatureFlagStatus()
                        // A deleted flag that an experiment uses has a tombstoned key. The response carries the restored key.
                        lemonToast.success(`${restoredFlag.key} has been restored`)
                        return restoredFlag
                    } catch (error: any) {
                        lemonToast.error(error?.detail || "Couldn't restore this feature flag. Try again.")
                        return null
                    }
                },
            },
        ],
        // Silent background refresh used when the overview paints instantly from the list
        // cache on mount. Has its own loading key so it never triggers the page skeleton,
        // while reconciling the flag (notably `active`) with the server — otherwise a stale
        // cached `active` can make the toggle and its confirmation dialog contradict the
        // flag's real state. `refreshFeatureFlagAfterAgentChange` also dispatches it.
        // That path is not silent: it replaces the whole flag when the form is clean, and shows a
        // notice when the form is dirty.
        featureFlagRefresh: [
            null as FeatureFlagType | null,
            {
                // `refreshFeatureFlagSuccess` also reads `afterAgentChange` and `afterConflict` off the payload,
                // and `afterConflict` also raises save-conflict notices. The
                // `= {}` default keeps the generated action's payload optional, so the mount-path
                // `refreshFeatureFlag()` call still typechecks once kea-typegen regenerates.
                refreshFeatureFlag: async (
                    payload: { afterAgentChange?: boolean; afterConflict?: boolean } = {},
                    breakpoint
                ) => {
                    if (!props.id || props.id === 'new' || props.id === 'link') {
                        return null
                    }
                    const mutationsBefore = values.flagMutationCount
                    const replacementsBefore = values.flagReplacementCount
                    let retrievedFlag: FeatureFlagType
                    try {
                        retrievedFlag = await api.featureFlags.get(props.id)
                    } catch (error) {
                        if (payload.afterConflict) {
                            breakpoint()
                            dismissSaveConflictNotice(cache)
                            lemonToast.error(
                                "We couldn't load the latest version of this flag. Your edits are still here.",
                                {
                                    autoClose: false,
                                    toastId: nextSaveConflictToastId(props.id, cache),
                                    button: {
                                        label: 'Try again',
                                        action: () => actions.refreshFeatureFlag({ afterConflict: true }),
                                        dataAttr: 'feature-flag-save-conflict-refresh-failed-reload',
                                    },
                                }
                            )
                            return null
                        }
                        // A mount-path failure stays silent, because that path is a background
                        // reconciliation. An agent-path failure cannot: PostHog AI has already told
                        // the reader the flag changed.
                        if (!payload.afterAgentChange) {
                            return null
                        }
                        // Breakpoint first, so a superseded refresh that fails late raises no notice
                        // about values the page already shows. kea-loaders swallows the breakpoint
                        // and dispatches no failure, as the status loader below does for its verdict.
                        breakpoint()
                        // A full load or save that landed while this request was open replaced every
                        // field, so the values the notice would call old are gone. A partial fold (a
                        // toggle, an inline description or tag save) must not count: it updates only
                        // its own fields and carries the fresh `version` into the form, so the page
                        // still lacks the agent's other changes while a later save passes the
                        // stale-write check and overwrites them. The notice is the only warning.
                        if (values.flagReplacementCount !== replacementsBefore) {
                            return null
                        }
                        throw error
                    }
                    // A second mutation can start a newer refresh while this one is open. Discard this
                    // response if so, or a slow earlier request would overwrite the newer flag, its
                    // baseline and its list entry, as the status loader below does for its verdict.
                    // The breakpoint sits after the catch, which would otherwise swallow it.
                    breakpoint()
                    // `breakpoint` only supersedes another refresh. A mutation that lands while this
                    // request is open leaves newer state that this response would roll back,
                    // `version` included, which makes the next save read as a stale write.
                    if (values.flagMutationCount !== mutationsBefore) {
                        return null
                    }
                    return variantKeyToIndexFeatureFlagPayloads(retrievedFlag)
                },
            },
        ],
        relatedInsights: [
            [] as InsightModel[],
            {
                loadRelatedInsights: async () => {
                    if (props.id && props.id !== 'new' && values.featureFlag.key) {
                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use insightsList() from 'products/product_analytics/frontend/generated/api' instead.
                        const response = await api.get<PaginatedResponse<InsightModel>>(
                            `api/projects/${values.currentProjectId}/insights/?feature_flag=${values.featureFlag.key}&order=-last_modified_at&limit=5`
                        )
                        return response.results
                    }
                    return []
                },
            },
        ],
        // used to generate a new early access feature
        // but all subsequent operations after generation should occur via the earlyAccessFeatureLogic
        newEarlyAccessFeature: [
            null as EarlyAccessFeatureType | null,
            {
                createEarlyAccessFeature: async () => {
                    const newEarlyAccessFeature = {
                        ...NEW_EARLY_ACCESS_FEATURE,
                        name: `Early access: ${values.featureFlag.key}`,
                        feature_flag_id: values.featureFlag.id,
                    }
                    return await api.earlyAccessFeatures.create(newEarlyAccessFeature as NewEarlyAccessFeatureType)
                },
            },
        ],
        // used to generate a new survey
        // but all subsequent operations after generation should occur via the surveyLogic
        newSurvey: [
            null as Survey | null,
            {
                createSurvey: async () => {
                    const newSurvey = {
                        ...NEW_SURVEY,
                        name: `Survey: ${values.featureFlag.key}`,
                        linked_flag_id: values.featureFlag.id,
                        questions: [
                            {
                                type: SurveyQuestionType.Open,
                                question: `What do you think of ${values.featureFlag.key}?`,
                            },
                        ],
                    }
                    const response = await api.surveys.create(newSurvey as NewSurvey)
                    actions.addProductIntent({
                        product_type: ProductKey.SURVEYS,
                        intent_context: ProductIntentContext.SURVEY_CREATED,
                        metadata: {
                            survey_id: response.id,
                            source: SURVEY_CREATED_SOURCE.FEATURE_FLAGS,
                        },
                    })
                    return response
                },
            },
        ],
        newCohort: [
            null as CohortType | null,
            {
                createStaticCohort: async () => {
                    if (props.id && props.id !== 'new' && props.id !== 'link') {
                        return (await api.featureFlags.createStaticCohort(props.id)).cohort
                    }
                    return null
                },
            },
        ],
        broadcastCohort: [
            null as CohortApi | null,
            {
                findOrCreateBroadcastCohort: async (source: string = FLAG_BROADCAST_SOURCE, breakpoint) => {
                    const attemptId = captureMessageAudienceClicked(source, 'broadcast')
                    if (!props.id || props.id === 'new' || props.id === 'link' || !values.currentProjectId) {
                        return null
                    }
                    const projectId = String(values.currentProjectId)
                    // The tab's copy of the flag can be older than a teammate's edit or a scheduled change.
                    const flag = (await featureFlagsRetrieve(projectId, props.id)) as unknown as FeatureFlagType
                    breakpoint()
                    const noOneReason = broadcastNoOneReason(flag)
                    if (noOneReason) {
                        lemonToast.error(noOneReason)
                        return null
                    }
                    const user = values.user
                    let cohortId: number | null = null
                    if (user) {
                        const now = Date.now()
                        // Newest first, so paging stops once a page reaches cohorts too old to reuse.
                        for (let offset = 0; cohortId === null; offset += BROADCAST_COHORT_PAGE_SIZE) {
                            const { results, next } = await cohortsList(projectId, {
                                type: 'static',
                                created_by_id: user.id,
                                limit: BROADCAST_COHORT_PAGE_SIZE,
                                offset,
                            })
                            breakpoint()
                            for (const candidate of reusableFlagCohorts(results, flag, user.uuid, now)) {
                                const edited = await flagCohortWasEdited(projectId, candidate.id)
                                breakpoint()
                                if (!edited) {
                                    cohortId = candidate.id
                                    break
                                }
                            }
                            const oldest = results[results.length - 1]?.created_at
                            if (!next || !oldest || now - new Date(oldest).getTime() >= FLAG_COHORT_MAX_FILL_MS) {
                                break
                            }
                        }
                    }
                    if (cohortId === null) {
                        const { cohort } = await featureFlagsCreateStaticCohortForFlagCreate(projectId, props.id)
                        breakpoint()
                        cohortId = cohort.id
                    }
                    // The cohort fills in the background. Opening the broadcast earlier would let it send to no one.
                    const status = await waitForFlagCohort(projectId, cohortId)
                    dismissBroadcastProgress(cache)
                    showFlagCohortOutcome(status, props.id, flag.key, source, attemptId)
                    return status
                },
            },
        ],
        projectsWithCurrentFlag: {
            __default: [] as OrganizationFeatureFlag[],
            loadProjectsWithCurrentFlag: async () => {
                const orgId = values.currentOrganizationId
                const flagKey = values.featureFlag.key

                const organizationFeatureFlags = await api.organizationFeatureFlags.get(orgId, flagKey)
                const teamIdsInCurrentProject =
                    values.currentOrganization?.teams
                        .filter((t) => t.project_id === values.currentProjectId)
                        .map((t) => t.id) || []

                // Put current project first. We need teamIdsInCurrentProject here, because as of Feb 2025,
                // FeatureFlag only has `team_id`, but not `project_id`
                return organizationFeatureFlags.sort((a, b) => {
                    if (a.team_id !== null && teamIdsInCurrentProject.includes(a.team_id)) {
                        return -1
                    }
                    if (b.team_id !== null && teamIdsInCurrentProject.includes(b.team_id)) {
                        return 1
                    }
                    return 0
                })
            },
        },
        featureFlagCopy: {
            copyFlag: async () => {
                const orgId = values.currentOrganizationId
                const featureFlagKey = values.featureFlag.key
                const { copyDependencies, copyDestinationProject, currentProjectId, copySchedule, disableCopiedFlag } =
                    values

                if (orgId && currentProjectId && copyDestinationProject) {
                    return await featureFlagsCopyFlagsCreate(String(orgId), {
                        feature_flag_key: featureFlagKey,
                        from_project: currentProjectId,
                        target_project_ids: [copyDestinationProject],
                        copy_schedule: copySchedule,
                        disable_copied_flag: disableCopiedFlag,
                        copy_dependencies: copyDependencies,
                    })
                }
            },
        },
        scheduledChanges: {
            __default: [] as ScheduledChangeType[],
            loadScheduledChanges: async () => {
                const { currentProjectId } = values
                if (currentProjectId) {
                    const response = await api.featureFlags.getScheduledChanges(currentProjectId, values.featureFlag.id)
                    return response.results || []
                }
            },
        },
        scheduledChange: {
            __default: {} as ScheduledChangeType,
            createScheduledChange: async () => {
                const { scheduledChangeOperation, scheduleDateMarker, currentProjectId, schedulePayload } = values

                const fields: Record<ScheduledChangeOperationType, keyof ScheduleFlagPayload | 'variants'> = {
                    [ScheduledChangeOperationType.UpdateStatus]: 'active',
                    [ScheduledChangeOperationType.AddReleaseCondition]: 'filters',
                    [ScheduledChangeOperationType.UpdateVariants]: 'variants',
                }

                if (currentProjectId && scheduledChangeOperation) {
                    let payloadValue: any
                    if (scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants) {
                        const preparedPayload = convertIndexBasedPayloadsToVariantKeys(
                            schedulePayload.variants,
                            schedulePayload.payloads
                        )
                        payloadValue = {
                            variants: schedulePayload.variants || [],
                            payloads: preparedPayload || {},
                        }
                    } else {
                        payloadValue = schedulePayload[fields[scheduledChangeOperation]]
                    }

                    const timezone = values.currentTeam?.timezone || 'UTC'
                    const data = {
                        record_id: values.featureFlag.id,
                        model_name: 'FeatureFlag',
                        payload: {
                            operation: scheduledChangeOperation,
                            value: payloadValue,
                        },
                        // The calendar emits a browser-local Dayjs; reinterpret the wall clock
                        // in the project's timezone so everyone sees the same scheduled moment.
                        scheduled_at: scheduleDateToProjectTzISO(scheduleDateMarker, timezone),
                        is_recurring: values.isRecurring,
                        recurrence_interval: values.recurrenceInterval,
                        cron_expression: values.cronExpression,
                        // Use end-of-day in project timezone to ensure consistent behavior
                        // across all users in the project
                        end_date: values.endDate ? values.endDate.tz(timezone, true).endOf('day').toISOString() : null,
                    }

                    return await api.featureFlags.createScheduledChange(currentProjectId, data)
                }
            },
            deleteScheduledChange: async (scheduledChangeId) => {
                const { currentProjectId } = values
                if (currentProjectId) {
                    return await api.featureFlags.deleteScheduledChange(currentProjectId, scheduledChangeId)
                }
            },
        },
        // A server verdict about the saved flag, so it does not follow the working copy. Every
        // mutation that can change staleness or rollout must dispatch this again, or the stale
        // banner outlives the change the reader just made.
        flagStatus: [
            null as FeatureFlagStatusResponseApi | null,
            {
                loadFeatureFlagStatus: async (_: void, breakpoint) => {
                    const { currentProjectId } = values
                    if (currentProjectId && props.id && props.id !== 'new' && props.id !== 'link') {
                        try {
                            const status = await featureFlagsStatusRetrieve(String(currentProjectId), props.id)
                            // A mutation can start a newer status request while this one is open. Discard
                            // this response if so, or a slow earlier request would overwrite the newer verdict.
                            breakpoint()
                            return status
                        } catch (error) {
                            // The failure reducer nulls the verdict, so a superseded request that fails
                            // late would erase the verdict a newer request already wrote. Breakpoint
                            // first: kea-loaders swallows that and dispatches no failure.
                            breakpoint()
                            throw error
                        }
                    }
                    return null
                },
            },
        ],
        experiment: {
            loadExperiment: async () => {
                if (values.featureFlag.experiment_set && values.featureFlag.experiment_set.length > 0) {
                    return await api.experiments.get(values.featureFlag.experiment_set[0])
                }
                return null
            },
        },
        keyConflict: [
            null as FeatureFlagKeyConflict | null,
            {
                checkKeyConflict: async (key: string, breakpoint) => {
                    await breakpoint(300)
                    const { currentProjectId, featureFlag, originalFeatureFlag } = values
                    if (
                        !currentProjectId ||
                        validateFeatureFlagKey(key) ||
                        (featureFlag.id && key === originalFeatureFlag?.key)
                    ) {
                        return null
                    }
                    // A failed lookup must not block the form. The save-time check stays as the fallback.
                    const response = await featureFlagsList(String(currentProjectId), { key }).catch(() => null)
                    breakpoint()
                    // The list filter is case-insensitive, so it also returns keys that differ only by case.
                    const others = (response?.results ?? []).filter((flag) => flag.id !== featureFlag.id)
                    const match =
                        others.find((flag) => flag.key === key) ??
                        others.find((flag) => flag.key.toLowerCase() === key.toLowerCase())
                    return match
                        ? { key, existingFlagId: match.id, existingFlagKey: match.key, exact: match.key === key }
                        : null
                },
            },
        ],
        dependentFlags: [
            [] as DependentFlag[],
            {
                loadDependentFlags: async () => {
                    const { currentProjectId } = values
                    if (currentProjectId && props.id && props.id !== 'new' && props.id !== 'link') {
                        // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsDependentFlagsList() from 'products/feature_flags/frontend/generated/api' instead.
                        return await api.get(
                            `api/projects/${currentProjectId}/feature_flags/${props.id}/dependent_flags/`
                        )
                    }
                    return []
                },
            },
        ],
    })),
    // Extends the projectsWithCurrentFlag loader's reducer. Must stay after loaders(); do NOT merge
    // into the reducers() block above — it runs before the loader defines projectsWithCurrentFlag,
    // so the extension would be silently dropped.
    reducers({
        projectsWithCurrentFlag: {
            projectFlagActiveUpdated: (state, { teamId, flagId, active }) =>
                state.map((p) => (p.team_id === teamId && p.flag_id === flagId ? { ...p, active } : p)),
        },
        // kea-loaders keeps the prior value when a refetch fails, so a failed status refresh after a
        // mutation would leave the banner rendering a verdict for a flag that no longer has it. Drop
        // the verdict when a refetch starts or fails; only a successful load may show the banner.
        flagStatus: {
            loadFeatureFlagStatus: () => null,
            loadFeatureFlagStatusFailure: () => null,
        },
    }),
    listeners(({ actions, values, props, sharedListeners, cache }) => ({
        setFeatureFlagValue: ({ name, value }) => {
            // The form `Field` dispatches the name as a path array (`['key']`), while direct calls pass a string.
            const field = Array.isArray(name) ? name.join('.') : name
            if (field === 'key') {
                actions.checkKeyConflict(value)
            }
        },
        loadCopyDependencyRequirements: async (_, breakpoint): Promise<void> => {
            const { copyDestinationProject, currentOrganizationId, currentProjectId, featureFlag } = values

            if (
                !currentOrganizationId ||
                !currentProjectId ||
                !copyDestinationProject ||
                !featureFlag.key ||
                !hasDirectFlagDependency(featureFlag)
            ) {
                actions.loadCopyDependencyRequirementsSuccess(null)
                return
            }

            const requestedFeatureFlagKey = featureFlag.key
            const hasRequestContextChanged = (): boolean =>
                values.currentOrganizationId !== currentOrganizationId ||
                values.currentProjectId !== currentProjectId ||
                values.copyDestinationProject !== copyDestinationProject ||
                values.featureFlag.key !== requestedFeatureFlagKey

            try {
                await breakpoint(300)
                if (hasRequestContextChanged()) {
                    actions.loadCopyDependencyRequirementsSuccess(values.copyDependencyRequirements)
                    return
                }

                const copyDependencyRequirements = await featureFlagsCopyFlagsDependencyRequirementsCreate(
                    String(currentOrganizationId),
                    {
                        feature_flag_key: requestedFeatureFlagKey,
                        from_project: currentProjectId,
                        target_project_ids: [copyDestinationProject],
                    }
                )
                await breakpoint()
                actions.loadCopyDependencyRequirementsSuccess(
                    hasRequestContextChanged() ? values.copyDependencyRequirements : copyDependencyRequirements
                )
            } catch (error) {
                await breakpoint()
                if (hasRequestContextChanged()) {
                    actions.loadCopyDependencyRequirementsSuccess(values.copyDependencyRequirements)
                    return
                }

                actions.loadCopyDependencyRequirementsFailure(
                    error instanceof Error ? error.message : String(error),
                    error
                )
            }
        },
        setCopyDestinationProject: () => {
            actions.loadCopyDependencyRequirements()
        },
        setFeatureFlag: () => {
            if (values.copyDestinationProject) {
                actions.loadCopyDependencyRequirements()
            }
        },
        setCronExpression: ({ cronExpression }) => {
            if (!cronExpression) {
                return
            }
            const timezone = values.currentTeam?.timezone || 'UTC'
            const nextRun = nextCronRunDate(cronExpression, timezone, values.schedulePickedDay)
            // Invalid expression: leave the date picker as it is
            if (nextRun) {
                actions.setScheduleDateMarker(nextRun)
            }
        },
        setRepeatsValue: ({ value }) => {
            if (value === 'none') {
                actions.setIsRecurring(false)
                actions.setRecurrenceInterval(null)
                actions.setCronExpression(null)
                actions.setEndDate(null)
            } else if (value === 'cron') {
                actions.setIsRecurring(true)
                actions.setRecurrenceInterval(null)
                actions.setCronExpression(values.cronExpression ?? '')
            } else {
                actions.setIsRecurring(true)
                actions.setRecurrenceInterval(value)
                actions.setCronExpression(null)
            }
        },
        setSchedulePreset: ({ preset: rawPreset }) => {
            const preset = rawPreset as PairedPresetKey | null
            if (!preset) {
                return
            }
            // Selecting any preset implies recurring cron mode
            actions.setIsRecurring(true)
            actions.setRecurrenceInterval(null)
            if (preset !== 'custom_pair') {
                const def = PAIRED_PRESETS[preset]
                // Snap the date picker to the next enable-cron occurrence
                actions.setCronExpression(def.enableCron)
            }
        },
        createPairedSchedule: async () => {
            const resetScheduleForm = (): void => {
                actions.resetScheduleFormExpanded()
                actions.setSchedulePreset(null)
                actions.setScheduleDateMarker(null)
                actions.setIsRecurring(false)
                actions.setRecurrenceInterval(null)
                actions.setCronExpression(null)
                actions.setEndDate(null)
                actions.loadScheduledChanges()
            }

            const { customPairEnableCron, customPairDisableCron, currentProjectId } = values
            const schedulePreset = values.schedulePreset as PairedPresetKey | null
            if (!currentProjectId || !schedulePreset) {
                return
            }

            let enableCron: string
            let disableCron: string

            if (schedulePreset === 'custom_pair') {
                enableCron = (customPairEnableCron as string).trim()
                disableCron = (customPairDisableCron as string).trim()
            } else {
                const def = PAIRED_PRESETS[schedulePreset]
                enableCron = def.enableCron
                disableCron = def.disableCron
            }

            const timezone = values.currentTeam?.timezone || 'UTC'
            const basePayload = {
                record_id: values.featureFlag.id,
                model_name: 'FeatureFlag',
                is_recurring: true,
                recurrence_interval: null,
                end_date: values.endDate ? values.endDate.tz(timezone, true).endOf('day').toISOString() : null,
            }

            // Compute scheduled_at from the enable cron's next run, evaluated in project timezone.
            let enableScheduledAt: string
            try {
                const interval = CronExpressionParser.parse(enableCron, { currentDate: new Date(), tz: timezone })
                enableScheduledAt = interval.next().toDate().toISOString()
            } catch {
                lemonToast.error('Invalid enable cron expression')
                return
            }

            let disableScheduledAt: string
            try {
                const interval = CronExpressionParser.parse(disableCron, { currentDate: new Date(), tz: timezone })
                disableScheduledAt = interval.next().toDate().toISOString()
            } catch {
                lemonToast.error('Invalid disable cron expression')
                return
            }

            // Create the enable schedule first
            let enableSchedule: ScheduledChangeType
            try {
                enableSchedule = await api.featureFlags.createScheduledChange(currentProjectId, {
                    ...basePayload,
                    payload: { operation: ScheduledChangeOperationType.UpdateStatus, value: true },
                    cron_expression: enableCron,
                    scheduled_at: enableScheduledAt,
                })
            } catch {
                lemonToast.error('Failed to create the enable schedule')
                return
            }

            // Create the disable schedule
            let disableSchedule: ScheduledChangeType
            try {
                disableSchedule = await api.featureFlags.createScheduledChange(currentProjectId, {
                    ...basePayload,
                    payload: { operation: ScheduledChangeOperationType.UpdateStatus, value: false },
                    cron_expression: disableCron,
                    scheduled_at: disableScheduledAt,
                })
            } catch {
                lemonToast.warning(
                    'The enable schedule was created, but the disable schedule failed. ' +
                        'You may want to create it manually or delete the enable schedule.'
                )
                resetScheduleForm()
                return
            }

            // Both succeeded
            const pairIsPendingApproval = [enableSchedule, disableSchedule].some(
                (schedule) => schedule?.change_request?.state === ScheduledChangeRequestState.Pending
            )
            if (pairIsPendingApproval) {
                lemonToast.success(
                    'Paired schedules created - pending approval. Schedules that are not approved before their scheduled time will be skipped.'
                )
            } else {
                lemonToast.success('Paired schedules created')
            }
            resetScheduleForm()
            reportFeatureFlagScheduleSuccess()
        },
        showDependentFlagsConfirmation: sharedListeners.showDependentFlagsConfirmation,
        submitFeatureFlagFailure: async () => {
            // Collapsed LemonCollapse panels don't render their children, so any inline error
            // and its `.Field--error` scroll target won't exist in the DOM until the panel is open.
            const formErrors = values.featureFlagErrors as DeepPartialMap<FeatureFlagType, ValidationErrorType>
            const filtersErrors = formErrors?.filters as any
            const variantErrorsList = filtersErrors?.multivariate?.variants as
                | Array<{ key?: string; rollout_percentage?: string } | undefined>
                | undefined
            const variantKeysWithErrors =
                variantErrorsList
                    ?.map((err, index) => (err?.key || err?.rollout_percentage ? `variant-${index}` : null))
                    .filter((key): key is string => key !== null) ?? []
            if (variantKeysWithErrors.length) {
                actions.setOpenVariants(Array.from(new Set([...values.openVariants, ...variantKeysWithErrors])))
            }
            if (filtersErrors?.payloads?.true && !values.payloadExpanded) {
                actions.setPayloadExpanded(true)
            }
            if (formErrors?.tags && !values.advancedPanelOpen) {
                actions.setAdvancedExpanded(true)
            }
            const conditionSetErrors = getConditionSetErrors(filtersErrors?.groups as PropertySelectError[] | undefined)
            openConditionSets(String(props.id), conditionSetErrors)
            // Yield so React flushes the expand-actions re-render before scrollToFormError schedules
            // its requestAnimationFrame callback — otherwise on browsers/scheduler combinations where
            // the render lands after RAF, `.Field--error` isn't in the DOM yet and the fallback toast
            // fires instead of scrolling to the error.
            await Promise.resolve()
            scrollToFormError({
                fallbackErrorMessage: conditionSetErrors.length
                    ? `Condition set ${conditionSetErrors[0].index + 1} needs a fix: ${conditionSetErrors[0].message}`
                    : 'This flag has validation errors. Please review the highlighted fields above.',
            })
        },
        updateFeatureFlagActiveFailure: ({ errorObject }) => {
            if (isRollbackReasonRequiredError(errorObject)) {
                actions.askRollbackReason('toggle')
                return
            }
            if (reloadIfStaleRowVersion(values.rowVersionToken, errorObject, actions.refreshFeatureFlag)) {
                return
            }
            if (values.featureFlag.id && handleApprovalRequired(errorObject, 'feature_flag', values.featureFlag.id)) {
                return
            }

            // For non-approval errors, let the global error handler show the toast to avoid duplicates
        },
        saveFeatureFlagSuccess: ({ featureFlag }) => {
            delete cache.rollbackReasonAnswer
            forgetFlagLookup(featureFlag.key)
            lemonToast.success(
                'Feature flag saved',
                liveFlagToastOptions(
                    values.originalFeatureFlag,
                    featureFlag,
                    !!values.enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_COHORT_CREATION]
                )
            )
            dismissAgentNotices(props.id, cache)
            dismissSaveConflictNotice(cache)
            actions.setFeatureFlag(featureFlag)
            // Whole flag just persisted — the baseline is now the saved state, so the form reads clean.
            actions.setOriginalFeatureFlag(toFeatureFlagBaseline(featureFlag))
            actions.updateFlag(featureFlag)
            actions.loadFeatureFlagStatus()
            if (featureFlag.id && isOnFeatureFlagPage(props.id)) {
                // Keep the list filter params from the flag URL through the post-save redirect,
                // so the breadcrumb still returns to the filtered list. Only `list_`-prefixed
                // params are carried, so a new flag's creation presets (`type`, `properties`)
                // fall away here on their own.
                const listParams = carriedListFilterParams(router.values.searchParams)
                router.actions.replace(combineUrl(urls.featureFlag(featureFlag.id), listParams).url)
            }
            actions.editFeatureFlag(false)

            const isCreate = props.id === 'new'
            const rolloutPercent = featureFlag.filters?.groups?.[0]?.rollout_percentage ?? null
            const flagKey = featureFlag.key || featureFlag.name || 'this-flag'
            const derivedPrompt = isCreate
                ? rolloutPercent != null
                    ? `Create a feature flag called ${flagKey} rolled out to ${rolloutPercent}% of users`
                    : `Create a feature flag called ${flagKey}`
                : rolloutPercent != null
                  ? `Bump rollout for ${flagKey} to ${rolloutPercent}%`
                  : `Update the ${flagKey} flag`
            tryShowMCPHint(isCreate ? 'feature_flags.create' : 'feature_flags.update', { derivedPrompt })

            // Collect all completed setup tasks
            const completedTasks: SetupTaskId[] = [SetupTaskId.CreateFeatureFlag]

            if (featureFlag.filters?.payloads && Object.keys(featureFlag.filters.payloads).length > 0) {
                completedTasks.push(SetupTaskId.SetUpFlagPayloads)
            }

            if (featureFlag.filters?.multivariate) {
                completedTasks.push(SetupTaskId.CreateMultivariateFlag)
            }

            if (featureFlag.evaluation_runtime && featureFlag.evaluation_runtime !== FeatureFlagEvaluationRuntime.ALL) {
                completedTasks.push(SetupTaskId.SetUpFlagEvaluationRuntimes)
            }

            // Set all completed tasks at once to avoid conflicts
            globalSetupLogic.findMounted()?.actions.markTaskAsCompleted(completedTasks)
        },
        saveFeatureFlagFailure: async ({ errorObject }, breakpoint) => {
            if (isRollbackReasonRequiredError(errorObject)) {
                actions.askRollbackReason('save')
                return
            }
            if (isApprovalRequiredError(errorObject)) {
                const changeRequestId: string = errorObject.data.change_request_id
                showApprovalRequiredToast(changeRequestId, undefined, errorObject.data.code)
                const flagId = values.featureFlag.id
                if (flagId) {
                    dispatchChangeRequestCreated({ resourceType: 'feature_flag', resourceId: flagId })
                }
                if (!isOnFeatureFlagPage(props.id)) {
                    return
                }
                if (flagId) {
                    // The unsaved-changes guard compares against the router's pathname, which carries the
                    // project prefix that urls.featureFlag() lacks. Reuse it so the guard sees the same page.
                    // Keep the carried list filter params, so the breadcrumb still returns to the filtered list.
                    router.actions.replace(
                        router.values.location.pathname,
                        carriedListFilterParams(router.values.searchParams)
                    )
                    actions.editFeatureFlag(false)
                    // The edit waits in the change request, so the page shows the stored flag again.
                    actions.loadFeatureFlag()
                } else {
                    // A gated create has no flag page yet, so open the change request instead. Reset the
                    // form to the flag this page loaded, because the submitted values now live in the change
                    // request. The hard-coded defaults would differ from a template's baseline and read as an edit.
                    const baseline = values.originalFeatureFlag
                    const loaded = baseline
                        ? (variantKeyToIndexFeatureFlagPayloads(baseline) as FeatureFlagWithV1Config)
                        : null
                    actions.resetFeatureFlag(
                        loaded
                            ? { ...loaded, ensure_experience_continuity: loaded.ensure_experience_continuity ?? false }
                            : undefined
                    )
                    router.actions.replace(urls.approval(changeRequestId))
                }
                return
            }

            if (errorObject?.status === 409) {
                // A version conflict. Keep the editor open, so the edit survives the reload below.
                const message =
                    errorObject.detail ||
                    'This flag changed since you started editing it. Load the latest version and save again.'
                if (!values.isEditingFlag) {
                    // A save from outside the editor holds no form edits, so the reload has nothing to keep.
                    lemonToast.error(message)
                    actions.refreshFeatureFlag()
                    return
                }
                dismissSaveConflictNotice(cache)
                lemonToast.error(message, {
                    // Every save fails until the page loads the newer version, so the way out has to stay.
                    autoClose: false,
                    toastId: nextSaveConflictToastId(props.id, cache),
                    button: {
                        label: 'Reload and keep my edits',
                        action: () => actions.refreshFeatureFlag({ afterConflict: true }),
                        dataAttr: 'feature-flag-save-conflict-reload',
                    },
                })
                return
            }

            if (errorObject?.code === 'policy_conflict') {
                lemonToast.error(
                    "Couldn't save the flag. These changes need approval under more than one policy, so save them one at a time."
                )
                return
            }

            // initKea only toasts errors that carry a status, so a request that never reached the
            // server needs its own toast.
            if (errorObject?.status === undefined) {
                const failedPayload: Partial<FeatureFlagType> = cache.lastSaveAttempt
                const formBeforeLookup = values.featureFlag
                // saveFeatureFlagSuccess clears the selected projects, so read them before it runs.
                const selectedProjectIds = values.alsoCreateInProjects
                const knownConflict = values.currentKeyConflict
                const lostSave = await findLostSave(
                    String(values.currentProjectId),
                    failedPayload,
                    values.originalFeatureFlag ?? (toFeatureFlagBaseline(NEW_FLAG) as FeatureFlagType),
                    values.user?.id,
                    knownConflict?.exact ? knownConflict.existingFlagId : null
                )
                // pinned: analytics event name.
                posthog.capture('feature flag save failed', {
                    reason: errorObject?.name ?? null,
                    outcome: lostSave.outcome,
                })
                breakpoint()
                // An edit made during the lookup is not in the stored flag. Adopting the stored flag would discard it.
                if (lostSave.flag && values.featureFlag === formBeforeLookup) {
                    actions.saveFeatureFlagSuccess(variantKeyToIndexFeatureFlagPayloads(lostSave.flag))
                    refreshTreeItem('feature_flag', String(lostSave.flag.id))
                    // The loader copies a new flag to other projects only after the create responds. The copy
                    // catches its own errors. So a create that lost its response made no copies.
                    if (!failedPayload.id) {
                        await copyNewFlagToAdditionalProjects(
                            values.currentOrganizationId,
                            lostSave.flag.key,
                            values.currentProjectId,
                            selectedProjectIds,
                            values.currentOrganization?.teams
                        )
                    }
                    return
                }
                // A form save retries through the form, so edits made after this failure are saved too.
                // Other saves (sidebar tags) are not in the working copy, so they resend their payload.
                const isFormSave = values.isEditingFlag || props.id === 'new'
                lemonToast.error("We couldn't save this feature flag. Your changes are still here.", {
                    button: {
                        label: 'Try again',
                        action: () =>
                            isFormSave ? actions.submitFeatureFlag() : actions.saveFeatureFlag(failedPayload),
                    },
                })
                return
            }

            if (errorObject?.code !== 'unique' || errorObject?.attr !== 'key') {
                return
            }
            const message = `Save feature flag failed: ${errorObject.detail}`
            const key = values.featureFlag.key
            if (!key) {
                lemonToast.error(message)
                return
            }
            // The backend rejects on an exact key match, so pick the exact match out of the
            // case-insensitive list rather than trusting its newest-first ordering.
            const existing = await featureFlagsList(String(values.currentProjectId), { key }).catch(() => null)
            const existingFlagId = existing?.results?.find((flag) => flag.key === key)?.id ?? null
            if (existingFlagId) {
                lemonToast.error(message, {
                    button: {
                        label: 'View existing flag',
                        action: () => {
                            window.open(urls.featureFlag(existingFlagId), '_blank')
                        },
                    },
                })
            } else {
                lemonToast.error(message)
            }
        },
        updateFeatureFlagActiveSuccess: ({ featureFlagActiveUpdate }) => {
            delete cache.rollbackReasonAnswer
            if (featureFlagActiveUpdate) {
                lemonToast.success(
                    `Feature flag ${featureFlagActiveUpdate.active ? 'enabled' : 'disabled'}`,
                    liveFlagToastOptions(
                        values.originalFeatureFlag,
                        featureFlagActiveUpdate,
                        !!values.enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_COHORT_CREATION]
                    )
                )
                // Only active/version were persisted, so fold just those onto the working copy and
                // the baseline. Taking the whole server flag would drop any in-progress edit and
                // re-baseline over it, leaving the guard clean.
                const persisted = { active: featureFlagActiveUpdate.active, version: featureFlagActiveUpdate.version }
                actions.setFeatureFlag({ ...values.featureFlag, ...persisted })
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, ...persisted })
                } else {
                    actions.setOriginalFeatureFlag(toFeatureFlagBaseline(featureFlagActiveUpdate))
                }
                actions.updateFlag(featureFlagActiveUpdate)
                actions.loadFeatureFlagStatus()
            }
        },
        toggleProjectFlagActive: async ({ teamId, flagId, active }) => {
            const row = values.projectsWithCurrentFlag.find((p) => p.team_id === teamId && p.flag_id === flagId)
            const updatedFlag = await updateFlagActiveInProject({
                teamId,
                flagId,
                active,
                filters: row?.filters,
            })
            if (!updatedFlag) {
                actions.projectFlagActiveUpdateFailed(teamId, flagId)
                return
            }
            const newActive = updatedFlag.active ?? active
            actions.projectFlagActiveUpdated(teamId, flagId, newActive)
            // Keep the flag page and the flags list in sync when the toggled row is this page's flag.
            // Flag ids are globally unique, so the id match alone identifies the page's flag even
            // when it lives in a sibling environment of the current project.
            if (flagId === values.featureFlag.id) {
                const syncedFlag = {
                    ...values.featureFlag,
                    active: newActive,
                    version: updatedFlag.version ?? values.featureFlag.version,
                }
                actions.setFeatureFlag(syncedFlag)
                // Only active/version were persisted — fold them onto the baseline rather than the
                // working copy, so any in-progress edits stay dirty instead of being swallowed.
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({
                        ...values.originalFeatureFlag,
                        active: newActive,
                        version: syncedFlag.version,
                    })
                }
                actions.updateFlag(syncedFlag)
                refreshTreeItem('feature_flag', String(flagId))
                // Disabling changes the staleness verdict, so refetch it as the other mutation
                // paths do, or the stale banner outlives the toggle made from the Projects tab.
                actions.loadFeatureFlagStatus()
            }
        },
        // The scene cache keeps this logic mounted after the reader leaves the flag, so `beforeUnmount` cannot close these notices.
        [router.actionTypes.locationChanged]: () => {
            if (!isOnFeatureFlagPage(props.id)) {
                dismissSaveConflictNotice(cache)
            }
        },
        refreshFeatureFlagAfterAgentChange: () => {
            actions.refreshFeatureFlag({ afterAgentChange: true })
            // The stale banner is a server verdict, so it outlives the change without this.
            actions.loadFeatureFlagStatus()
        },
        refreshFeatureFlagSuccess: ({ featureFlagRefresh, payload }) => {
            if (!featureFlagRefresh) {
                return
            }
            reportFlagWithDeletedCohortLoaded(featureFlagRefresh, cache)
            const afterAgentChange = !!payload?.afterAgentChange
            if (payload?.afterConflict) {
                // The conflict notice, or the failed-reload notice a retry answers, is stale once the reload lands.
                dismissSaveConflictNotice(cache)
            }
            if (afterAgentChange && cache.agentRefreshFailedToastId) {
                // This response carries what the failed one missed, so its notice is now wrong.
                lemonToast.dismiss(cache.agentRefreshFailedToastId)
            }
            const baseline = values.originalFeatureFlag
            let rebase: FlagEditsRebase | null = null
            const configChanged = !isV1FeatureFlagConfig(featureFlagRefresh.filters)
            // A clean form has no edits to keep, so it takes the whole refresh. Folding only some
            // fields would pair the current `version` with older values for the rest, which a later
            // full save sends back without tripping the server's stale-write check.
            // A row in another config version never has form edits to keep, so it always takes the whole refresh.
            if (!baseline || !isV1FeatureFlagConfig(values.featureFlag.filters) || !values.isFormDirty) {
                actions.setFeatureFlag(featureFlagRefresh)
                actions.setOriginalFeatureFlag(toFeatureFlagBaseline(featureFlagRefresh))
            } else if (afterAgentChange) {
                // Keep the loaded `version` after an agent change. The server runs its stale-write
                // check only when the submitted version is behind the stored row, and that check is
                // what stops these unsaved edits from overwriting the fields the agent rewrote.
                // `active` and `archived` are form fields, so fold one only where the reader has not
                // edited it. Folding over a local edit drops it, and when it is the only edit the
                // form goes clean again while the notice below says the edits were kept.
                const isEditedLocally = (field: 'active' | 'archived'): boolean =>
                    values.featureFlag[field] !== baseline[field]
                const persisted = {
                    ...(isEditedLocally('active') ? {} : { active: featureFlagRefresh.active }),
                    ...(isEditedLocally('archived') ? {} : { archived: featureFlagRefresh.archived }),
                }
                // A list-cached flag can carry cohort markers from before a cohort was deleted or restored.
                actions.setFeatureFlag(
                    withCohortAnnotationsFrom({ ...values.featureFlag, ...persisted }, featureFlagRefresh)
                )
                actions.setOriginalFeatureFlag(
                    withCohortAnnotationsFrom({ ...baseline, ...persisted }, featureFlagRefresh)
                )
                lemonToast.info(
                    'PostHog AI changed this flag. The page kept your unsaved edits, so it does not show the saved version.',
                    {
                        // This notice is the only signal that the page and the server disagree,
                        // so it waits to be acted on instead of closing on the container's timer.
                        autoClose: false,
                        toastId: agentChangeToastId(props.id),
                        button: {
                            label: 'Discard edits and reload',
                            action: () => actions.loadFeatureFlag(),
                            dataAttr: 'feature-flag-agent-change-reload',
                        },
                    }
                )
            } else if (configChanged) {
                // v1 edits cannot be put onto a flag in another config version. Leave the form and its
                // stale `version` alone, so the edits stay on screen and the leave guard still holds them.
                lemonToast.warning(
                    "This flag now uses a condition format this editor can't change, so your edits can't be saved. Copy anything you need, then reload the page.",
                    { autoClose: false }
                )
            } else {
                rebase = rebaseEditsOntoServerFlag(values.featureFlag, baseline, featureFlagRefresh)
                actions.setFeatureFlag(withCohortAnnotationsFrom(rebase.flag, featureFlagRefresh))
                actions.setOriginalFeatureFlag(toFeatureFlagBaseline(featureFlagRefresh))
            }
            if (payload?.afterConflict) {
                posthog.capture('feature flag save conflict reloaded', {
                    kept_parts: rebase?.keptParts ?? [],
                    replaced_parts: rebase?.replacedParts ?? [],
                    config_changed: configChanged,
                })
            }
            if (rebase?.replacedParts.length) {
                lemonToast.warning(
                    rebase.keptParts.length
                        ? 'Loaded the latest version and kept your other edits. Settings that also changed there now show the newer values, so make those edits again before you save.'
                        : 'Loaded the latest version. The settings you edited also changed there, so they now show the newer values. Make those edits again before you save.',
                    { autoClose: false, toastId: nextSaveConflictToastId(props.id, cache) }
                )
            } else if (rebase && payload?.afterConflict) {
                lemonToast.info(
                    'Loaded the latest version and kept your edits on top of it. Check the flag, then save again.'
                )
            }
            // Keep the list cache in sync with the server state either way, so the two views agree.
            actions.updateFlag(featureFlagRefresh)
        },
        // Only the agent path throws, so this needs no `afterAgentChange` check of its own, and
        // initKea's ERROR_FILTER_ALLOW_LIST keeps the generic loader toast off the same failure.
        refreshFeatureFlagFailure: () => {
            // This notice supersedes the one a successful refresh left open, and both reload the
            // same flag, so stacking them would offer the reader two buttons for one action.
            lemonToast.dismiss(agentChangeToastId(props.id))
            cache.agentRefreshFailedAttempt = (cache.agentRefreshFailedAttempt ?? 0) + 1
            cache.agentRefreshFailedToastId = agentRefreshFailedToastId(props.id, cache.agentRefreshFailedAttempt)
            // The button retries this refresh rather than running the full loader, because the full
            // loader replaces the working copy and discards any unsaved edits.
            lemonToast.error(
                'PostHog AI changed this flag, but the page could not load the new values. It still shows the old ones.',
                {
                    autoClose: false,
                    toastId: cache.agentRefreshFailedToastId,
                    button: {
                        label: 'Try again',
                        action: () => actions.refreshFeatureFlag({ afterAgentChange: true }),
                        dataAttr: 'feature-flag-agent-refresh-failed-reload',
                    },
                }
            )
        },
        updateFeatureFlagArchivedSuccess: ({ featureFlagActiveUpdate }) => {
            if (featureFlagActiveUpdate) {
                lemonToast.success(`Feature flag ${featureFlagActiveUpdate.archived ? 'archived' : 'unarchived'}`)
                // Archiving also disables the flag, so archived/active/version are the persisted
                // fields. Fold only those, for the same reason as the active toggle above.
                const persisted = {
                    archived: featureFlagActiveUpdate.archived,
                    active: featureFlagActiveUpdate.active,
                    version: featureFlagActiveUpdate.version,
                }
                actions.setFeatureFlag({ ...values.featureFlag, ...persisted })
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, ...persisted })
                } else {
                    actions.setOriginalFeatureFlag(toFeatureFlagBaseline(featureFlagActiveUpdate))
                }
                actions.updateFlag(featureFlagActiveUpdate)
                actions.loadFeatureFlagStatus()
            }
        },
        updateFeatureFlagArchivedFailure: ({ errorObject }) => {
            if (reloadIfStaleRowVersion(values.rowVersionToken, errorObject, actions.refreshFeatureFlag)) {
                return
            }
            // Archiving an enabled flag also disables it, which can trip the approval gate (409).
            // Surface the change-request flow instead of silently doing nothing.
            if (values.featureFlag.id && handleApprovalRequired(errorObject, 'feature_flag', values.featureFlag.id)) {
                return
            }
            // For non-approval errors, let the global error handler show the toast to avoid duplicates
        },
        saveSidebarExperimentFeatureFlagSuccess: ({ featureFlag }) => {
            lemonToast.success('Release conditions updated')
            actions.updateFlag(featureFlag)
            actions.editFeatureFlag(false)
            actions.closeSidePanel()

            const currentPath = router.values.currentLocation.pathname
            const experimentId = currentPath.split('/').pop()

            if (experimentId) {
                posthog.capture('experiment release conditions updated', {
                    experiment_id: parseInt(experimentId),
                })
                experimentLogic({ experimentId: parseInt(experimentId) }).actions.loadExperiment()
            }
        },
        deleteFeatureFlag: async ({ featureFlag }) => {
            await deleteWithUndo({
                endpoint: `projects/${values.currentProjectId}/feature_flags`,
                object: { id: featureFlag.id },
                label: featureFlag.key,
                // Read the row version now: an inline save may have moved it on since the dialog opened.
                ...featureFlagDeleteOptions(values.featureFlag, actions.refreshFeatureFlag),
                callback: (undo) => {
                    if (undo) {
                        refreshTreeItem('feature_flag', String(featureFlag.id))
                    } else {
                        featureFlag.id && actions.deleteFlag(featureFlag.id)
                        deleteFromTree('feature_flag', String(featureFlag.id))
                    }
                    // Load latest change so a backwards navigation shows the flag as deleted
                    actions.loadFeatureFlag()
                    router.actions.push(urls.featureFlags())
                },
            })
        },
        setMultivariateEnabled: async ({ enabled }) => {
            if (enabled) {
                actions.setMultivariateOptions(EMPTY_MULTIVARIATE_OPTIONS)
            } else {
                actions.setMultivariateOptions(null)
            }
        },
        loadFeatureFlagFailure: ({ errorObject }) => {
            // Count each dead end once per mount, because a retry that fails again is the same dead end.
            if (values.featureFlagMissing) {
                if (!cache.hasCapturedFlagMissing) {
                    cache.hasCapturedFlagMissing = true
                    posthog.capture('feature flag not found')
                }
                return
            }
            if (values.featureFlagLoadFailed) {
                if (!cache.hasCapturedFlagLoadFailure) {
                    cache.hasCapturedFlagLoadFailure = true
                    // `status` separates a transport failure (no status) from a server one.
                    posthog.capture('feature flag load failed', { status: errorObject?.status ?? null })
                }
                return
            }
            if (values.accessDeniedToFeatureFlag) {
                return
            }
            // A reload of a flag already on screen failed, and initKea does not toast this action.
            // kea-loaders keeps the previous working copy, so after Cancel it still shows the
            // discarded edits as if they were saved.
            lemonToast.error("We couldn't reload this feature flag. The page may not show its saved version.", {
                toastId: `feature-flag-reload-failed-${props.id}`,
                button: {
                    label: 'Try again',
                    action: () => actions.loadFeatureFlag(),
                },
            })
        },
        // The payload a non-form save retries with. Read in saveFeatureFlagFailure and askRollbackReason.
        saveFeatureFlag: (updatedFlag) => {
            cache.lastSaveAttempt = updatedFlag
        },
        loadFeatureFlagSuccess: async ({ featureFlag }) => {
            // The page now shows the stored flag, so a refused edit and its answer are gone.
            delete cache.rollbackReasonAnswer
            dismissAgentNotices(props.id, cache)
            // A ?tab=schedule deep link selects the tab before this load finishes, so the
            // schedule form's default was computed against the NEW_FLAG placeholder. Correct
            // it once against the loaded flag; only on the first load, so a later reload (e.g.
            // clicking Edit) does not overwrite a scheduled change the user is still drafting.
            if (
                featureFlag &&
                values.selectedTab === FeatureFlagsTab.SCHEDULE &&
                !values.scheduleDefaultsAppliedFromFlag
            ) {
                actions.setSchedulePayload(NEW_FLAG.filters, !featureFlag.active, {}, null, null)
                // An unsaved flag has no id to scope the request to, and the scheduled-changes
                // endpoint drops an empty record_id filter and returns every flag's scheduled
                // changes for the project instead of none
                if (featureFlag.id) {
                    actions.loadScheduledChanges()
                }
                actions.applyScheduleDefaultsFromFlag()
            }
            if (values.copyDestinationProject) {
                actions.loadCopyDependencyRequirements()
            }
            actions.loadRelatedInsights()
            actions.loadDependentFlags()
            // A key prefilled from the URL never goes through the key field, so check it once here.
            if (props.id === 'new' && featureFlag?.key) {
                actions.checkKeyConflict(featureFlag.key)
            }
            reportFlagWithDeletedCohortLoaded(featureFlag, cache)
            // Experiment is now loaded inline during loadFeatureFlag, not here

            // Auto-apply template from URL param on first load
            const templateId = router.values.searchParams.template as string | undefined
            if (templateId && featureFlag && !values.urlTemplateApplied) {
                actions.applyTemplate(templateId)
            }

            // Apply intent from URL param (when no template — with template, intent is applied after)
            if (!templateId && featureFlag) {
                maybeApplyUrlIntent(values, actions)
            }
        },
        applyTemplate: async ({ templateId }, breakpoint) => {
            const template = values.templates.find((t) => t.id === templateId)
            if (!template || !values.featureFlag || !isV1FeatureFlagConfig(values.featureFlag.filters)) {
                return
            }
            const templateValues = template.getValues(values.featureFlag.filters)

            const defaultConfig = await resolveDefaultReleaseConditions(
                values.defaultReleaseConditions,
                values.currentTeam?.id
            )
            // Bail if the logic unmounted or applyTemplate was re-invoked while release conditions
            // were loading — otherwise the reads below hit a store path that no longer exists and kea throws.
            breakpoint()
            const defaultGroups =
                defaultConfig?.enabled && defaultConfig.default_groups?.length > 0 ? defaultConfig.default_groups : []
            const templateGroups = templateValues.filters?.groups ?? []
            const mergedGroups = defaultGroups.length > 0 ? [...defaultGroups, ...templateGroups] : templateGroups

            const leavingRemoteConfigEncrypted =
                values.featureFlag.is_remote_configuration === true &&
                templateValues.is_remote_configuration === false &&
                values.featureFlag.has_encrypted_payloads === true

            actions.setFeatureFlag({
                ...values.featureFlag,
                ...templateValues,
                filters: {
                    ...values.featureFlag.filters,
                    ...templateValues.filters,
                    groups: mergedGroups,
                },
            } as FeatureFlagType)

            if (leavingRemoteConfigEncrypted) {
                // Leaving remote config: the backend invariant requires
                // has_encrypted_payloads=true only on remote config flags,
                // and the prior ciphertext is no longer valid.
                actions.resetEncryptedPayload()
            }

            actions.setTemplateExpanded(false)
            actions.applyUrlTemplate(templateId)

            // Apply intent after template so intent presets are not overwritten
            maybeApplyUrlIntent(values, actions)
        },
        copyFlagSuccess: ({ featureFlagCopy }) => {
            if (featureFlagCopy?.success.length) {
                const operation = values.projectsWithCurrentFlag.find(
                    (p) => Number(p.team_id) === values.copyDestinationProject
                )
                    ? 'updated'
                    : 'copied'
                const copiedDependencyCount = featureFlagCopy.success.reduce(
                    (count, flag) => count + (flag.copied_dependency_keys?.length ?? 0),
                    0
                )
                lemonToast.success(
                    copiedDependencyCount
                        ? `Feature flag ${operation} successfully with ${copiedDependencyCount} dependenc${copiedDependencyCount === 1 ? 'y' : 'ies'}!`
                        : `Feature flag ${operation} successfully!`
                )
                posthog.capture('feature flag copied')

                // Surface any warnings the copy returned (e.g. a flag dependency dropped because it
                // doesn't exist in the target, or scheduled changes that failed to copy).
                const warnings = featureFlagCopy.success.flatMap((flag) => [
                    ...(flag.flag_dependency_warnings ?? []),
                    ...(flag.schedule_copy_warning ? [flag.schedule_copy_warning] : []),
                    ...(flag.dependency_copy_warnings ?? []),
                ])
                warnings.forEach((warning) => lemonToast.warning(warning))
            } else {
                // This flow copies to a single target project, so at most one failure entry comes back.
                const failure = featureFlagCopy?.failed[0]
                if (failure?.approval_pending) {
                    const projectName = values.currentOrganization?.teams.find(
                        (team) => team.id === (failure.project_id ?? values.copyDestinationProject)
                    )?.name
                    lemonToast.warning(
                        `A change request was created for ${
                            projectName ?? 'the destination project'
                        }; the copy will apply once approved.`
                    )
                    reportFeatureFlagCopyFailure(failure.error_message ?? 'Approval pending')
                } else {
                    const errorMessage =
                        failure?.error_message ?? stringifyWithBigInts(featureFlagCopy?.failed ?? featureFlagCopy)
                    lemonToast.error(`Error while copying feature flag: ${errorMessage}`)
                    reportFeatureFlagCopyFailure(errorMessage)
                }
            }

            actions.loadProjectsWithCurrentFlag()
            actions.setCopyDestinationProject(null)
            actions.setCopySchedule(false)
            actions.setDisableCopiedFlag(false)
            actions.setCopyDependencies(false)
        },
        copyFlagFailure: () => {
            if (values.copyDependencies && values.copyDestinationProject) {
                actions.loadCopyDependencyRequirements()
            }
        },
        findOrCreateBroadcastCohort: () => {
            dismissBroadcastProgress(cache)
            cache.broadcastToastId = lemonToast.loading(FINDING_FLAG_PEOPLE_MESSAGE, {
                // A fresh id per click: a dismissed id stays cancelled, which would hide the next click's toast.
                toastId: `flag-broadcast-${props.id}-${Date.now()}`,
                autoClose: false,
            })
        },
        findOrCreateBroadcastCohortFailure: ({ errorObject }) => {
            dismissBroadcastProgress(cache)
            // The shared loader error toast needs an HTTP status, which a dropped connection never has.
            if (errorObject?.status === undefined) {
                lemonToast.error("Couldn't reach PostHog to find the people who have this flag. Try again.")
            }
        },
        createStaticCohortSuccess: ({ newCohort }) => {
            if (newCohort) {
                lemonToast.success('Static cohort created successfully', {
                    button: {
                        label: 'View cohort',
                        action: () => router.actions.push(urls.cohort(newCohort.id)),
                    },
                })
            }
        },
        createSurveySuccess: ({ newSurvey }) => {
            if (newSurvey) {
                lemonToast.success('Survey created successfully', {
                    button: {
                        label: 'View survey',
                        action: () => router.actions.push(urls.survey(newSurvey.id)),
                    },
                })
            }
        },
        createScheduledChangeSuccess: ({ scheduledChange }) => {
            if (scheduledChange) {
                if (scheduledChange.change_request?.state === ScheduledChangeRequestState.Pending) {
                    lemonToast.success(
                        'Change scheduled - pending approval. It will be skipped if not approved before the scheduled time.'
                    )
                } else {
                    lemonToast.success('Change scheduled successfully')
                }
                actions.setScheduleDateMarker(null)
                actions.setSchedulePayload(NEW_FLAG.filters, NEW_FLAG.active, {}, null, null)
                actions.setIsRecurring(false)
                actions.setRecurrenceInterval(null)
                actions.setCronExpression(null)
                actions.setEndDate(null)
                actions.loadScheduledChanges()
                reportFeatureFlagScheduleSuccess()
            }
        },
        setScheduledChangeOperation: ({ changeType }) => {
            // Reset payload when operation changes, defaulting to sensible values per operation type
            if (changeType === ScheduledChangeOperationType.UpdateVariants && values.featureFlag?.id) {
                const flagWithKeyBasedPayloads = indexToVariantKeyFeatureFlagPayloads(values.featureFlag)
                const flagWithIndexBasedPayloads = variantKeyToIndexFeatureFlagPayloads(
                    flagWithKeyBasedPayloads as FeatureFlagType
                )
                const currentVariants = values.featureFlag.filters.multivariate?.variants || []
                const indexBasedPayloads = flagWithIndexBasedPayloads.filters.payloads || {}

                const filtersWithPayloads = {
                    ...NEW_FLAG.filters,
                    payloads: indexBasedPayloads,
                }
                actions.setSchedulePayload(
                    filtersWithPayloads,
                    NEW_FLAG.active,
                    {},
                    currentVariants,
                    indexBasedPayloads
                )
            } else if (changeType === ScheduledChangeOperationType.UpdateStatus) {
                // Default to the opposite of the current flag state since the user
                // most likely wants to toggle it
                const oppositeActive = !values.featureFlag.active
                actions.setSchedulePayload(NEW_FLAG.filters, oppositeActive, {}, null, null)
            } else {
                actions.setSchedulePayload(NEW_FLAG.filters, NEW_FLAG.active, {}, null, null)
            }
        },
        setSelectedTab: ({ tab }) => {
            // Reset payload when opening schedule tab. The default operation is UpdateStatus,
            // so default active to the opposite of the current flag state.
            if (tab === FeatureFlagsTab.SCHEDULE) {
                const oppositeActive = !values.featureFlag.active
                actions.setSchedulePayload(NEW_FLAG.filters, oppositeActive, {}, null, null)
                // An unsaved flag has no id to scope the request to, and the scheduled-changes
                // endpoint drops an empty record_id filter and returns every flag's scheduled
                // changes for the project instead of none
                if (values.featureFlag.id) {
                    actions.loadScheduledChanges()
                }
            }
        },
        createScheduledChangeFailure: ({ error }) => {
            posthog.capture('feature flag schedule failure', { error: { error } })
        },
        deleteScheduledChangeSuccess: ({ scheduledChange }) => {
            if (scheduledChange) {
                lemonToast.success('Change has been deleted')
                actions.loadScheduledChanges()
            }
        },
        stopRecurringScheduledChange: async ({ scheduledChangeId }) => {
            const { currentProjectId } = values
            if (currentProjectId) {
                try {
                    await api.featureFlags.updateScheduledChange(currentProjectId, scheduledChangeId, {
                        is_recurring: false,
                    })
                    lemonToast.success('Recurring schedule has been paused')
                    actions.loadScheduledChanges()
                } catch {
                    lemonToast.error('Failed to pause recurring schedule')
                }
            }
        },
        resumeRecurringScheduledChange: async ({ scheduledChangeId }) => {
            const { currentProjectId } = values
            if (currentProjectId) {
                try {
                    await api.featureFlags.updateScheduledChange(currentProjectId, scheduledChangeId, {
                        is_recurring: true,
                    })
                    lemonToast.success('Recurring schedule has been resumed')
                    actions.loadScheduledChanges()
                } catch {
                    lemonToast.error('Failed to resume recurring schedule')
                }
            }
        },
        setRemoteConfigEnabled: ({ enabled }) => {
            if (enabled && isV1FeatureFlagConfig(values.featureFlag.filters)) {
                actions.setFeatureFlagFilters(
                    {
                        ...values.featureFlag.filters,
                        groups: [
                            {
                                variant: null,
                                properties: [],
                                rollout_percentage: 100,
                            },
                        ],
                    },
                    {}
                )
            } else if (values.featureFlag.has_encrypted_payloads) {
                // Leaving remote config: the backend invariant requires
                // has_encrypted_payloads=true only on remote config flags,
                // and the prior ciphertext is no longer valid.
                actions.resetEncryptedPayload()
            }
        },
        saveDescriptionInline: async ({ name }) => {
            const flagId = values.featureFlag.id
            if (!flagId || name === values.featureFlag.name) {
                return
            }
            try {
                const savedFlag = await queueInlineSave(cache, () =>
                    // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                    api.update(`api/projects/${values.currentProjectId}/feature_flags/${flagId}`, {
                        name,
                        ...values.rowVersionToken,
                    })
                )
                // A v1 page keeps the version it loaded. A later full save then sends a version behind the
                // stored row, so the server's stale-write check drops the fields this page did not change.
                const persisted = { name: savedFlag.name, ...rowVersionToken(savedFlag) }
                actions.setFeatureFlag({ ...values.featureFlag, ...persisted })
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, ...persisted })
                }
                actions.updateFlag({ ...values.featureFlag, ...persisted })
                lemonToast.success('Description saved')
            } catch (error: any) {
                if (!reloadIfStaleRowVersion(values.rowVersionToken, error, actions.refreshFeatureFlag)) {
                    lemonToast.error(error?.detail || 'Failed to save description')
                }
            }
        },
        saveTagsInline: async ({ tags }, breakpoint) => {
            const flag = values.featureFlag
            if (!flag.id) {
                return
            }
            // Optimistic update applies immediately on every call so the chips reflect the
            // user's intent without waiting for the API.
            const previousTags = flag.tags
            actions.setFeatureFlag({ ...flag, tags })
            // Tags are the only field being saved here — track them on the baseline directly so a
            // concurrent release-condition edit isn't folded into it and silently marked as saved.
            const baselineForTags = values.originalFeatureFlag
            if (baselineForTags) {
                actions.setOriginalFeatureFlag({ ...baselineForTags, tags })
            }
            actions.updateFlag({ ...flag, tags })

            // Debounce — rapid changes (e.g. quickly removing several chips) collapse into a
            // single API call with the final tag set. Without this, overlapping requests
            // can land out-of-order and stomp the latest local state when their responses
            // resolve.
            await breakpoint(250)

            try {
                const savedFlag = await queueInlineSave(cache, () => {
                    breakpoint()
                    // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. Use featureFlagsPartialUpdate() from 'products/feature_flags/frontend/generated/api' instead.
                    return api.update(`api/projects/${values.currentProjectId}/feature_flags/${flag.id}`, {
                        tags,
                        ...values.rowVersionToken,
                    })
                })
                // Store the bumped row version before the breakpoint, because a newer call's write needs it.
                const savedVersion = rowVersionToken(savedFlag)
                if (savedVersion.version !== undefined) {
                    actions.setFeatureFlag({ ...values.featureFlag, ...savedVersion })
                    if (values.originalFeatureFlag) {
                        actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, ...savedVersion })
                    }
                }
                // If the listener has been invoked again since this await started, bail out
                // — the newer call owns reconciliation.
                breakpoint()

                // Keep the local tags when the server returns the same set, because the server may reorder them
                // and that would reshuffle the chips. Take the server's tags when the set differs, e.g. after
                // server-side normalization.
                const localSet = new Set(tags)
                const serverTags = savedFlag.tags ?? []
                const serverSet = new Set(serverTags)
                const setsEqual = localSet.size === serverSet.size && tags.every((t) => serverSet.has(t))
                const persisted = { tags: setsEqual ? tags : serverTags }
                actions.setFeatureFlag({ ...values.featureFlag, ...persisted })
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, ...persisted })
                }
                actions.updateFlag({ ...values.featureFlag, ...persisted })
            } catch (error: any) {
                // Re-throw breakpoint cancellation so kea swallows it silently.
                if (isBreakpoint(error)) {
                    throw error
                }
                // Roll back the tags only: the page may hold a newer row version than when this call started.
                actions.setFeatureFlag({ ...values.featureFlag, tags: previousTags })
                if (values.originalFeatureFlag) {
                    actions.setOriginalFeatureFlag({ ...values.originalFeatureFlag, tags: previousTags })
                }
                actions.updateFlag({ ...values.featureFlag, tags: previousTags })
                // The server explains rule failures such as a project that requires tags, so show
                // its message rather than a generic one the user cannot act on.
                if (!reloadIfStaleRowVersion(values.rowVersionToken, error, actions.refreshFeatureFlag)) {
                    lemonToast.error(error?.detail || 'Failed to save tags')
                }
            }
        },
        saveSidebarTags: ({ tags, evaluationContexts }) => {
            // The full save sends every loaded field, and a row in another config version refuses most of them.
            if (values.configFormat !== 'v1') {
                actions.saveTagsInline(tags)
                return
            }
            const updatedFlag = {
                ...values.featureFlag,
                tags,
                ...(evaluationContexts ? { evaluation_contexts: evaluationContexts } : {}),
            }
            actions.updateFlag(updatedFlag)
            actions.saveFeatureFlag(updatedFlag)
        },
        editFeatureFlag: async ({ editing }) => {
            if (editing) {
                actions.loadFeatureFlag()
            } else {
                // Leaving the editor discards a refused save, and its answer with it.
                delete cache.rollbackReasonAnswer
            }
        },
        submitFeatureFlagWithValidation: async (_payload, breakpoint, action, previousState) => {
            const featureFlag = values.featureFlag
            const originalFlag = values.originalFeatureFlag
            const keyChanged = originalFlag && featureFlag.id && originalFlag.key !== featureFlag.key

            if (keyChanged) {
                const confirmed = await confirmFeatureFlagKeyChange(originalFlag.key)
                if (!confirmed) {
                    return
                }
            }

            await sharedListeners.checkDependentFlagsAndConfirm(
                {
                    originalFlag,
                    updatedFlag: featureFlag,
                    onConfirm: () => {
                        if (featureFlag.id) {
                            actions.saveFeatureFlag(featureFlag)
                        } else {
                            actions.saveFeatureFlag({ ...featureFlag, _create_in_folder: 'Unfiled/Feature Flags' })
                        }
                    },
                },
                breakpoint,
                action as any,
                previousState
            )
        },
        askRollbackReason: ({ source }) => {
            // pinned: analytics event names. The server captures `feature flag rollback reason given`.
            posthog.capture('feature flag rollback reason asked', { source })
            // Read now: a save dispatched while the question is open overwrites lastSaveAttempt.
            const refusedSave = cache.lastSaveAttempt
            openRollbackReasonDialog({
                onAnswer: (answer) => {
                    if (answer === 'skipped') {
                        posthog.capture('feature flag rollback reason skipped', { source })
                    }
                    cache.rollbackReasonAnswer = { source, answer }
                    if (source === 'toggle') {
                        actions.updateFeatureFlagActive(false)
                    } else {
                        actions.saveFeatureFlag(refusedSave)
                    }
                },
                onCancel: () => posthog.capture('feature flag rollback reason canceled', { source }),
            })
        },
        toggleFeatureFlagActive: async ({ active }, breakpoint, action, previousState) => {
            const updatedFlag = { ...values.featureFlag, active }
            await sharedListeners.checkDependentFlagsAndConfirm(
                {
                    originalFlag: values.originalFeatureFlag,
                    updatedFlag,
                    onConfirm: () => {
                        actions.updateFeatureFlagActive(active)
                    },
                    requireStatusConfirmation: true,
                    onDisableAndArchive: () => {
                        actions.updateFeatureFlagArchived({ archived: true, via: 'disable-confirmation' })
                    },
                },
                breakpoint,
                action as any,
                previousState
            )
        },
    })),
    selectors({
        props: [() => [(_, props) => props], (props) => props],
        // Which tabs the flag offers; FeatureFlag.tsx renders exactly this set
        availableTabs: [
            (s) => [s.featureFlag, s.props, s.enabledFeatures],
            (
                featureFlag: FeatureFlagType,
                props: FeatureFlagLogicProps,
                enabledFeatures: FeatureFlagsSet
            ): FeatureFlagsTab[] => {
                const tabs = [FeatureFlagsTab.OVERVIEW]
                // Projects (copy), Schedule and Testing read or rewrite the v1 document.
                const v1 = isV1FeatureFlagConfig(featureFlag.filters)
                if (props.id) {
                    tabs.push(FeatureFlagsTab.USAGE)
                    if (v1) {
                        tabs.push(FeatureFlagsTab.PROJECTS, FeatureFlagsTab.SCHEDULE)
                    }
                }
                if (featureFlag.id) {
                    tabs.push(FeatureFlagsTab.HISTORY)
                }
                if (featureFlag.can_edit) {
                    tabs.push(FeatureFlagsTab.PERMISSIONS)
                }
                tabs.push(FeatureFlagsTab.FEEDBACK, FeatureFlagsTab.EXPERIMENTS)
                if (props.id && v1) {
                    tabs.push(FeatureFlagsTab.TESTING)
                }
                if (featureFlag.id && enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_CODE_ANALYSIS]) {
                    tabs.push(FeatureFlagsTab.CODE)
                }
                return tabs
            },
        ],
        configFormat: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType): FeatureFlagConfigFormat => featureFlagConfigFormat(featureFlag.filters),
        ],
        // The server ignores the question for a flag in another config version.
        asksRollbackReason: [
            (s) => [s.enabledFeatures, s.configFormat],
            (enabledFeatures: FeatureFlagsSet, configFormat: FeatureFlagConfigFormat): boolean =>
                !!enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_ROLLBACK_REASON] && configFormat === 'v1',
        ],
        editorKind: [
            (s) => [s.props, s.isEditingFlag, s.featureFlag, s.enabledFeatures, router.selectors.searchParams],
            (
                props: FeatureFlagLogicProps,
                isEditingFlag: boolean,
                featureFlag: FeatureFlagType,
                enabledFeatures: FeatureFlagsSet,
                searchParams: Record<string, any>
            ): FeatureFlagEditorKind => {
                const rulesV2 = !!enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_RULES_V2_EDITOR]
                if (props.id === 'new') {
                    return rulesV2 && searchParams.format === 'rules_v2' ? 'rules_v2' : 'v1'
                }
                if (!isEditingFlag) {
                    return null
                }
                if (isV1FeatureFlagConfig(featureFlag.filters)) {
                    return 'v1'
                }
                return isRulesV2EditableConfig(featureFlag.filters, enabledFeatures) ? 'rules_v2' : null
            },
        ],
        rowVersionToken: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType): { version?: number } => rowVersionToken(featureFlag),
        ],
        // Clamped in a selector rather than in urlToAction so it re-derives when the flag
        // loads (a deep-linked tab can arrive before `can_edit` is known)
        activeTab: [
            (s) => [s.selectedTab, s.availableTabs],
            (selectedTab: FeatureFlagsTab, availableTabs: FeatureFlagsTab[]): FeatureFlagsTab =>
                availableTabs.includes(selectedTab) ? selectedTab : FeatureFlagsTab.OVERVIEW,
        ],
        hasUnsavedChanges: [
            (s) => [s.featureFlag, s.originalFeatureFlag],
            (featureFlag: FeatureFlagType, originalFeatureFlag: FeatureFlagType | null): boolean => {
                if (!originalFeatureFlag) {
                    // New flag — compare against form defaults via featureFlagChanged instead
                    return false
                }
                // Same transform as the baseline, so both sides of the diff stay in step by
                // construction rather than by keeping two copies of it in sync.
                return !objectsEqual(toFeatureFlagBaseline(featureFlag), originalFeatureFlag)
            },
        ],
        isFormDirty: [
            (s) => [s.originalFeatureFlag, s.hasUnsavedChanges, s.featureFlagChanged],
            (
                originalFeatureFlag: FeatureFlagType | null,
                hasUnsavedChanges: boolean,
                featureFlagChanged: boolean
            ): boolean =>
                // Existing flags compare against server state; new flags fall back to the
                // form-defaults check from kea-forms (NEW_FLAG would otherwise always read dirty).
                originalFeatureFlag ? hasUnsavedChanges : featureFlagChanged,
        ],
        multivariateEnabled: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => !!featureFlag?.filters.multivariate,
        ],
        flagType: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) =>
                featureFlag?.is_remote_configuration
                    ? 'remote_config'
                    : featureFlag?.filters.multivariate
                      ? 'multivariate'
                      : 'boolean',
        ],
        flagTypeString: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) =>
                featureFlag?.is_remote_configuration
                    ? 'Remote configuration (single payload)'
                    : featureFlag?.filters.multivariate
                      ? 'Multiple variants with rollout percentages (A/B/n test)'
                      : 'Release toggle (boolean)',
        ],
        roleBasedAccessEnabled: [
            (s) => [s.hasAvailableFeature],
            (hasAvailableFeature: (feature: AvailableFeature, currentUsage?: number | undefined) => boolean) =>
                hasAvailableFeature(AvailableFeature.ROLE_BASED_ACCESS),
        ],
        variants: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => featureFlag?.filters.multivariate?.variants || [],
        ],
        nonEmptyVariants: [
            (s) => [s.variants],
            (variants: MultivariateFlagVariant[]) => variants.filter(({ key }) => !!key),
        ],
        aggregationTargetName: [
            (s) => [s.featureFlag, s.aggregationLabel],
            (
                featureFlag: FeatureFlagType,
                aggregationLabel: (
                    groupTypeIndex: number | null | undefined,
                    deferToUserWording?: boolean
                ) => import('~/models/groupsModel').Noun
            ): string => {
                if (featureFlag && featureFlag.filters.aggregation_group_type_index != null) {
                    return aggregationLabel(featureFlag.filters.aggregation_group_type_index).plural
                }
                return 'users'
            },
        ],
        breadcrumbs: [
            (s) => [s.featureFlag, router.selectors.searchParams],
            (featureFlag: FeatureFlagType, searchParams: Record<string, any>): Breadcrumb[] => [
                {
                    key: Scene.FeatureFlags,
                    name: 'Feature Flags',
                    // A flag's URL carries the list's filter params (`list_`-prefixed) when opened
                    // from the list. Hand them back, so this crumb (and the scene back arrow, which
                    // follows the same path) returns to the view the user left. A new flag's URL
                    // params are unprefixed creation presets (`type`, `properties`), so they stay
                    // out of the crumb on their own.
                    path: combineUrl(urls.featureFlags(), listFilterParamsFromCarried(searchParams)).url,
                    iconType: 'feature_flag',
                },
                {
                    key: [Scene.FeatureFlag, featureFlag.id || 'unknown'],
                    name: featureFlag.key || (!featureFlag.id ? 'New feature flag' : 'Unnamed'),
                    iconType: featureFlag.active ? 'feature_flag' : 'feature_flag_off',
                },
            ],
        ],
        projectTreeRef: [
            () => [(_, props: FeatureFlagLogicProps) => props.id],
            (id: number | 'link' | 'new'): ProjectTreeRef => ({
                type: 'feature_flag',
                ref: id === 'link' || id === 'new' ? null : String(id),
            }),
        ],

        [SIDE_PANEL_CONTEXT_KEY]: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType): SidePanelSceneContext | null => {
                return featureFlag?.id
                    ? {
                          activity_scope: ActivityScope.FEATURE_FLAG,
                          activity_item_id: `${featureFlag.id}`,
                          access_control_resource: 'feature_flag',
                          access_control_resource_id: `${featureFlag.id}`,
                      }
                    : null
            },
        ],
        recordingFilterForFlag: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType): Partial<RecordingUniversalFilters> => {
                const flagKey = featureFlag?.key
                if (!flagKey) {
                    return {}
                }

                return getRecordingFilterForFlagVariant(flagKey, null, featureFlag.has_enriched_analytics)
            },
        ],
        currentKeyConflict: [
            (s) => [s.keyConflict, s.featureFlag],
            (keyConflict: FeatureFlagKeyConflict | null, featureFlag: FeatureFlagType): FeatureFlagKeyConflict | null =>
                keyConflict && keyConflict.key === featureFlag.key ? keyConflict : null,
        ],
        hasEarlyAccessFeatures: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return (featureFlag?.features?.length || 0) > 0
            },
        ],
        tagsRequired: [
            (s) => [s.currentTeam],
            (currentTeam: TeamPublicType | TeamType | null): boolean =>
                !!currentTeam?.feature_flag_policy_config?.require_tags,
        ],
        advancedPanelOpen: [
            (s) => [s.advancedExpanded, s.expandAdvancedOnEdit, s.tagsRequired, s.featureFlag],
            (
                advancedExpanded: boolean | null,
                expandAdvancedOnEdit: boolean,
                tagsRequired: boolean,
                featureFlag: FeatureFlagType
            ): boolean =>
                // A new flag that needs a tag opens the panel up front, so the person sees the tag
                // input before they submit rather than after a rejected save.
                advancedExpanded ?? (expandAdvancedOnEdit || (!featureFlag.id && tagsRequired)),
        ],
        earlyAccessFeaturesList: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return featureFlag?.features || []
            },
        ],
        featureFlagKey: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return featureFlag.key
            },
        ],
        canCreateEarlyAccessFeature: [
            (s) => [s.featureFlag, s.variants],
            (featureFlag: FeatureFlagType, variants: MultivariateFlagVariant[]) => {
                return (
                    featureFlag &&
                    isV1FeatureFlagConfig(featureFlag.filters) &&
                    featureFlag.filters.aggregation_group_type_index == null &&
                    variants.length === 0
                )
            },
        ],
        hasSurveys: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return featureFlag?.surveys && featureFlag.surveys.length > 0
            },
        ],
        // Projects the creation form can also create the flag in. Empty when the user
        // only has access to one project, which hides the picker.
        alsoCreateInProjectOptions: [
            (s) => [s.currentOrganization, s.currentProjectId],
            (currentOrganization: OrganizationType | null, currentProjectId: number | null): ProjectSelectOption[] =>
                projectSelectOptions(currentOrganization?.teams, currentProjectId),
        ],
        hasEncryptedPayloadBeenSaved: [
            (s) => [s.featureFlag, s.props],
            (featureFlag: FeatureFlagType, props) => {
                if (!featureFlag.has_encrypted_payloads) {
                    return false
                }
                const savedFlag = featureFlagsLogic
                    .findMounted()
                    ?.values.featureFlags.results.find((flag) => flag.id === props.id)
                return savedFlag?.has_encrypted_payloads
            },
        ],
        hasExperiment: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return featureFlag?.experiment_set && featureFlag.experiment_set.length > 0
            },
        ],
        // The status endpoint serializes a StrEnum through a CharField, so it answers with the
        // lowercase value 'stale'. The flag list serializer returns the enum member name 'STALE'
        // instead. Both are typed as plain strings, so a wrong comparison here fails silently.
        showStaleFlagBanner: [
            (s) => [s.featureFlag, s.flagStatus],
            (featureFlag: FeatureFlagType, flagStatus: FeatureFlagStatusResponseApi | null): boolean => {
                // The reducer nulls `flagStatus` when a load starts or fails, so only a settled,
                // successful verdict reaches this comparison.
                if (flagStatus?.status !== FeatureFlagStatus.STALE) {
                    return false
                }
                return Boolean(
                    featureFlag.id &&
                    !featureFlag.deleted &&
                    !featureFlag.archived &&
                    !featureFlag.is_remote_configuration
                )
            },
        ],
        deletedCohortFilters: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType): CohortPropertyFilter[] => deletedCohortFilters(featureFlag.filters),
        ],
        isDraftExperiment: [
            (s) => [s.experiment],
            (experiment) => {
                // Treat as launched experiment if not yet loaded.
                if (!experiment) {
                    return false
                }
                return !experiment?.start_date
            },
        ],
        properties: [
            (s) => [s.featureFlag],
            (featureFlag: FeatureFlagType) => {
                return featureFlag?.filters?.groups?.flatMap((g) => g.properties ?? []) ?? []
            },
        ],
        savedVariantKeys: [
            (s) => [s.originalFeatureFlag],
            (originalFeatureFlag: FeatureFlagType | null): string[] =>
                originalFeatureFlag?.id
                    ? (originalFeatureFlag.filters.multivariate?.variants ?? []).map(({ key }) => key)
                    : [],
        ],
        variantErrors: [
            (s) => [s.variants, s.savedVariantKeys],
            (variants: MultivariateFlagVariant[], savedVariantKeys: string[]) => {
                const errors: VariantError[] = variants.map(({ key: variantKey }: MultivariateFlagVariant) => ({
                    key: validateFeatureFlagVariantKey(variantKey, savedVariantKeys),
                }))
                return errors
            },
        ],
        repeatsValue: [
            (s) => [s.isRecurring, s.cronExpression, s.recurrenceInterval],
            (
                isRecurring: boolean,
                cronExpression: string | null,
                recurrenceInterval: RecurrenceInterval | null
            ): RecurrenceInterval | 'none' | 'cron' =>
                isRecurring ? (cronExpression !== null ? 'cron' : (recurrenceInterval ?? 'none')) : 'none',
        ],
        cronPreview: [
            (s) => [s.cronExpression],
            (cronExpression: string | null): string | null => describeCron(cronExpression),
        ],
        customPairEnableCronPreview: [
            (s) => [s.customPairEnableCron],
            (cron: string): string | null => describeCron(cron),
        ],
        customPairDisableCronPreview: [
            (s) => [s.customPairDisableCron],
            (cron: string): string | null => describeCron(cron),
        ],
        canCreatePairedSchedule: [
            (s) => [
                s.schedulePreset,
                s.customPairEnableCron,
                s.customPairDisableCron,
                s.customPairEnableCronPreview,
                s.customPairDisableCronPreview,
            ],
            (
                preset: PairedPresetKey | null,
                enableCron: string,
                disableCron: string,
                enablePreview: string | null,
                disablePreview: string | null
            ): boolean => {
                if (!preset) {
                    return false
                }
                if (preset === 'custom_pair') {
                    return (
                        !!enableCron &&
                        !!disableCron &&
                        enablePreview !== 'Invalid cron expression' &&
                        disablePreview !== 'Invalid cron expression'
                    )
                }
                return true
            },
        ],
        activeRecurringSchedules: [
            (s) => [s.scheduledChanges],
            (scheduledChanges: ScheduledChangeType[]) =>
                scheduledChanges.filter((sc) => sc.is_recurring && !sc.executed_at),
        ],
        pausedRecurringSchedules: [
            (s) => [s.scheduledChanges],
            (scheduledChanges: ScheduledChangeType[]) =>
                scheduledChanges.filter((sc) => isSchedulePaused(sc) && !sc.executed_at),
        ],
        upcomingOneTimeSchedules: [
            (s) => [s.scheduledChanges],
            (scheduledChanges: ScheduledChangeType[]) =>
                scheduledChanges.filter(
                    (sc) =>
                        !sc.is_recurring &&
                        !sc.recurrence_interval &&
                        !sc.cron_expression &&
                        !sc.executed_at &&
                        !isScheduleDeniedApproval(sc)
                ),
        ],
        completedSchedules: [
            (s) => [s.scheduledChanges],
            (scheduledChanges: ScheduledChangeType[]) =>
                scheduledChanges.filter((sc) => !!sc.executed_at || isScheduleDeniedApproval(sc)).sort(byExecutedAt),
        ],
        activeSchedules: [
            (s) => [s.activeRecurringSchedules, s.pausedRecurringSchedules, s.upcomingOneTimeSchedules],
            // Interleave all schedule types so the upcoming list reads soonest first.
            (
                activeRecurring: ScheduledChangeType[],
                pausedRecurring: ScheduledChangeType[],
                upcomingOneTime: ScheduledChangeType[]
            ) => [...activeRecurring, ...pausedRecurring, ...upcomingOneTime].sort(byScheduledAt),
        ],
        scheduleTimelineOccurrences: [
            // Raw scheduled changes, not activeSchedules: the expansion owns occurrence
            // eligibility (executed, paused, denied) so its filters stay live and tested.
            (s) => [s.scheduledChanges, s.featureFlag],
            (scheduledChanges: ScheduledChangeType[], featureFlag: FeatureFlagType): ScheduleOccurrence[] =>
                expandScheduleOccurrences(scheduledChanges, featureFlag, dayjs()),
        ],
        // The form can collapse only when there is a plan to read; the close button uses this too.
        scheduleFormCollapsible: [
            (s) => [s.activeSchedules],
            (activeSchedules: ScheduledChangeType[]): boolean => activeSchedules.length > 0,
        ],
        scheduleFormState: [
            (s) => [
                s.scheduleFormManuallyExpanded,
                s.scheduleFormCollapsible,
                s.scheduledChangesLoading,
                s.scheduledChangesLoaded,
            ],
            (
                scheduleFormManuallyExpanded: boolean | null,
                scheduleFormCollapsible: boolean,
                scheduledChangesLoading: boolean,
                scheduledChangesLoaded: boolean
            ): ScheduleFormState => {
                if (scheduleFormManuallyExpanded !== null) {
                    // A manual collapse holds only while a plan remains to read. When the last
                    // schedule goes, the form must open again, because the empty state tells the
                    // user to use the form above it.
                    return scheduleFormManuallyExpanded || !scheduleFormCollapsible ? 'expanded' : 'collapsed'
                }
                if (scheduledChangesLoading && !scheduledChangesLoaded) {
                    return 'loading'
                }
                return scheduleFormCollapsible ? 'collapsed' : 'expanded'
            },
        ],
        emailDomain: [
            (s) => [s.user],
            (user: null | import('~/types').UserType) => user?.email?.split('@')[1] || 'example.com',
        ],
        templates: [
            (s) => [s.emailDomain],
            (
                emailDomain: string
            ): Array<{
                id: string
                name: string
                description: string
                getValues: (filters: FeatureFlagFilters) => Partial<FeatureFlagType>
            }> => [
                {
                    id: 'simple',
                    name: TEMPLATE_NAMES.simple,
                    description: 'On/off for all users',
                    getValues: (filters) => ({
                        key: 'my-feature',
                        is_remote_configuration: false,
                        filters: {
                            ...filters,
                            multivariate: null,
                            groups: [{ properties: [], rollout_percentage: 0, variant: null }],
                        },
                    }),
                },
                {
                    id: 'targeted',
                    name: TEMPLATE_NAMES.targeted,
                    description: 'Release to specific users',
                    getValues: (filters) => ({
                        key: 'targeted-release',
                        is_remote_configuration: false,
                        filters: {
                            ...filters,
                            multivariate: null,
                            groups: [
                                {
                                    properties: [
                                        {
                                            key: 'email',
                                            type: PropertyFilterType.Person,
                                            value: `@${emailDomain}`,
                                            operator: PropertyOperator.IContains,
                                        },
                                    ],
                                    rollout_percentage: 0,
                                    variant: null,
                                },
                            ],
                        },
                    }),
                },
                {
                    id: 'multivariate',
                    name: TEMPLATE_NAMES.multivariate,
                    description: 'Multiple variants',
                    getValues: (filters) => ({
                        key: 'multivariate-flag',
                        is_remote_configuration: false,
                        filters: {
                            ...filters,
                            multivariate: {
                                variants: [
                                    { key: 'control', rollout_percentage: 50 },
                                    { key: 'test', rollout_percentage: 50 },
                                ],
                            },
                            groups: [{ properties: [], rollout_percentage: 0, variant: null }],
                        },
                    }),
                },
                {
                    id: 'targeted-multivariate',
                    name: TEMPLATE_NAMES['targeted-multivariate'],
                    description: 'Variants for specific users',
                    getValues: (filters) => ({
                        key: 'targeted-multivariate',
                        is_remote_configuration: false,
                        filters: {
                            ...filters,
                            multivariate: {
                                variants: [
                                    { key: 'control', rollout_percentage: 50 },
                                    { key: 'test', rollout_percentage: 50 },
                                ],
                            },
                            groups: [
                                {
                                    properties: [
                                        {
                                            key: 'email',
                                            type: PropertyFilterType.Person,
                                            value: `@${emailDomain}`,
                                            operator: PropertyOperator.IContains,
                                        },
                                    ],
                                    rollout_percentage: 0,
                                    variant: null,
                                },
                            ],
                        },
                    }),
                },
            ],
        ],
    }),
    trackedActionToUrl(({ props, values }) => ({
        setSelectedTab: () => {
            // The logic outlives the scene in places (e.g. the flag is embedded elsewhere),
            // so only rewrite the URL while we're actually on this flag's page
            if (!isOnFeatureFlagPage(props.id)) {
                return
            }

            // The URL carries selectedTab (the requested tab), not the clamped activeTab, so the
            // write round-trips with what urlToAction reads and never depends on availableTabs,
            // which is provisional until the flag loads. A deep link to a tab the user cannot see
            // yet (e.g. permissions before `can_edit` is known) stays in the URL this way.
            const searchParams = { ...router.values.searchParams }
            if (values.selectedTab === FeatureFlagsTab.OVERVIEW) {
                delete searchParams[TAB_SEARCH_PARAM]
            } else {
                searchParams[TAB_SEARCH_PARAM] = values.selectedTab
            }
            // `activity` deep-links to one activity item, which only exists on the history tab
            if (values.selectedTab !== FeatureFlagsTab.HISTORY) {
                delete searchParams[ACTIVITY_SEARCH_PARAM]
            }

            return [router.values.location.pathname, searchParams, router.values.hashParams, { replace: true }]
        },
    })),
    urlToAction(({ actions, props, values }) => ({
        [urls.featureFlag(props.id ?? 'new')]: (_, searchParams, ___, { method, initial }) => {
            // Don't disturb in-progress edits when a same-pathname PUSH slips through
            // (e.g. the beforeUnload prompt was shown and cancelled, but the route still
            // reaches this handler). This must run before `editFeatureFlag` is dispatched,
            // because its listener calls `loadFeatureFlag()` whenever `editing === true` —
            // which would wipe the form on any re-push carrying `?edit=true`.
            // The `initial` mount must still run so first-load setup happens.
            if (method === 'PUSH' && (values.isFormDirty || values.rulesV2DraftDirty)) {
                return
            }

            // Set editing state on initial mount or PUSH navigation
            if (method === 'PUSH' || initial) {
                actions.editFeatureFlag(searchParams.edit === true || searchParams.edit === 'true')
            }
            // If the URL was pushed (user clicked on a link), reset the scene's data.
            // This avoids resetting form fields if you click back/forward.

            // The URL is the source of truth for the selected tab, so `?tab=usage` deep-links
            // and survives a reload. `?activity=` still implies the history tab.
            const tabFromUrl = searchParams[TAB_SEARCH_PARAM]
            const targetTab = isFeatureFlagsTab(tabFromUrl)
                ? tabFromUrl
                : searchParams[ACTIVITY_SEARCH_PARAM] != null
                  ? FeatureFlagsTab.HISTORY
                  : FeatureFlagsTab.OVERVIEW
            if (targetTab !== values.selectedTab) {
                actions.setSelectedTab(targetTab)
            }

            if (method === 'PUSH') {
                if (props.id) {
                    // When there is sourceId, we load the feature flag (for duplicating)
                    if (props.id === 'new' && searchParams.sourceId != null) {
                        actions.loadFeatureFlag()
                        return
                    }
                    // When there is type, we load the feature flag (for pre-selecting flag type)
                    if (props.id === 'new' && searchParams.type != null) {
                        actions.loadFeatureFlag()
                        return
                    }
                    // When there is template, we load the feature flag (for applying template)
                    if (props.id === 'new' && searchParams.template != null) {
                        actions.loadFeatureFlag()
                        return
                    }
                    // When there is intent, we load the feature flag (for applying intent presets)
                    if (props.id === 'new' && searchParams.intent != null) {
                        actions.loadFeatureFlag()
                        return
                    }
                    // When there are properties, we load the feature flag (for prefilling a release condition)
                    if (props.id === 'new' && searchParams.properties != null) {
                        actions.loadFeatureFlag()
                        return
                    }
                    // When pushing to `/new` and the feature flag already has default tags loaded, do not load the flag again
                    if (props.id === 'new' && values.featureFlag.id == null && values.featureFlag.tags?.length > 0) {
                        return
                    }
                    actions.loadFeatureFlag()
                } else {
                    actions.resetFeatureFlag()
                }
            }
        },
    })),

    beforeUnload((logic) => ({
        enabled: (newLocation?: CombinedLocation) => {
            if (!logic.values.isFormDirty) {
                return false
            }

            // Ignore in-page URL updates such as opening the side panel
            if (newLocation && newLocation.pathname === router.values.location.pathname) {
                return false
            }

            return true
        },
        message: 'Leave feature flag?\nChanges you made will be discarded.',
        onConfirm: () => {
            logic.actions.resetFeatureFlag((logic.values.originalFeatureFlag as any) ?? undefined)
        },
    })),

    afterMount(({ props, actions }) => {
        if (
            props.id === 'new' &&
            (router.values.searchParams.sourceId ||
                router.values.searchParams.type ||
                router.values.searchParams.template ||
                router.values.searchParams.intent ||
                router.values.searchParams.properties)
        ) {
            actions.loadFeatureFlag()
            return
        }

        const foundFlag = featureFlagsLogic
            .findMounted()
            ?.values.featureFlags.results.find((flag) => flag.id === props.id)
        if (foundFlag) {
            const formatPayloadsWithFlag = variantKeyToIndexFeatureFlagPayloads(foundFlag)
            actions.setFeatureFlag(formatPayloadsWithFlag)
            // The cache paint is the initial load for a list-navigated flag, so seed the baseline.
            actions.setOriginalFeatureFlag(toFeatureFlagBaseline(formatPayloadsWithFlag))
            actions.loadRelatedInsights()
            actions.loadFeatureFlagStatus()
            actions.loadDependentFlags()
            // Paint instantly from the list cache above, then silently reconcile with the
            // server: the cached `active` can be stale (toggled elsewhere since the list
            // loaded), which otherwise leaves the overview toggle and its confirmation
            // dialog reflecting the wrong state.
            actions.refreshFeatureFlag()
        } else if (props.id !== 'new') {
            actions.loadFeatureFlag()
            actions.loadFeatureFlagStatus()
        } else if (props.id === 'new') {
            // Load default evaluation contexts for new flags
            actions.loadFeatureFlag()
        }
    }),

    beforeUnmount(({ props, cache }) => {
        // A notice that survives navigation has a button that reloads an unmounted logic.
        dismissAgentNotices(props.id, cache)
        dismissSaveConflictNotice(cache)
        dismissBroadcastProgress(cache)
    }),
])
