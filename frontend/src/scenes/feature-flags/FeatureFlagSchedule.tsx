import { useActions, useValues } from 'kea'

import {
    IconCalendar,
    IconInfo,
    IconList,
    IconPause,
    IconPencil,
    IconPlay,
    IconPlus,
    IconToggle,
    IconTrash,
    IconX,
} from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonCalendarSelectInput,
    LemonCollapse,
    LemonInput,
    LemonModal,
    LemonSelect,
    LemonSkeleton,
    LemonSwitch,
    LemonTag,
    LemonTagType,
    Link,
} from '@posthog/lemon-ui'

import { ProjectTimezoneHint } from 'lib/components/ScheduledRunStatus'
import { TZLabel } from 'lib/components/TZLabel'
import { describeCron } from 'lib/cron'
import { dayjs } from 'lib/dayjs'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { hasFormErrors } from 'lib/utils/objects'
import { shortTimeZone } from 'lib/utils/timezones'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { groupsModel, Noun } from '~/models/groupsModel'
import {
    FeatureFlagWithV1Config,
    MultivariateFlagVariant,
    RecurrenceInterval,
    ScheduledChangeOperationType,
    ScheduledChangeRequestState,
    ScheduledChangeType,
} from '~/types'

import {
    featureFlagLogic,
    hasZeroRollout,
    isScheduleDeniedApproval,
    PAIRED_PRESETS,
    scheduleDateFromStoredISO,
    validateFeatureFlagVariantKey,
    validateVariantRolloutSum,
    variantKeyToIndexFeatureFlagPayloads,
} from './featureFlagLogic'
import { FeatureFlagReleaseConditionsCollapsible } from './FeatureFlagReleaseConditionsCollapsible'
import { groupFilters } from './FeatureFlags'
import { featureFlagScheduleEditLogic } from './featureFlagScheduleEditLogic'
import { FeatureFlagVariantsForm } from './FeatureFlagVariantsForm'
import {
    isSchedulePaused,
    maxRolloutPercentage,
    maxUntargetedRolloutPercentage,
    projectedRolloutPercentage,
    sharedAggregationTarget,
} from './scheduleOccurrences'
import { ScheduleTimeline } from './ScheduleTimeline'

export const DAYJS_FORMAT = 'MMMM DD, YYYY h:mm A'

type AggregationLabel = (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun

function getScheduledVariantsPayloads(
    featureFlag: FeatureFlagWithV1Config,
    schedulePayload: { variants?: MultivariateFlagVariant[]; payloads?: Record<string, any>; filters?: any }
): { variants: MultivariateFlagVariant[]; payloads: Record<string, any> } {
    const currentVariants = featureFlag.filters.multivariate?.variants || []
    const currentPayloads = featureFlag.filters.payloads || {}

    if (schedulePayload.variants && schedulePayload.variants.length > 0) {
        return {
            variants: schedulePayload.variants,
            payloads: schedulePayload.payloads || {},
        }
    }

    if (schedulePayload.payloads && Object.keys(schedulePayload.payloads).length > 0) {
        return {
            variants: currentVariants,
            payloads: schedulePayload.payloads,
        }
    }

    const transformedFlag = variantKeyToIndexFeatureFlagPayloads({
        ...featureFlag,
        filters: {
            ...featureFlag.filters,
            payloads: currentPayloads,
        },
    })

    return {
        variants: currentVariants,
        payloads: transformedFlag.filters.payloads || {},
    }
}

// --- Change type card definitions ---

interface ChangeTypeOption {
    value: ScheduledChangeOperationType
    label: string
    description: string
    icon: JSX.Element
}

const CHANGE_TYPE_OPTIONS: ChangeTypeOption[] = [
    {
        value: ScheduledChangeOperationType.UpdateStatus,
        label: 'Change status',
        description: 'Enable or disable the flag',
        icon: <IconToggle className="text-lg" />,
    },
    {
        value: ScheduledChangeOperationType.AddReleaseCondition,
        label: 'Add a condition',
        description: 'Append a new release condition',
        icon: <IconCalendar className="text-lg" />,
    },
    {
        value: ScheduledChangeOperationType.UpdateVariants,
        label: 'Update variants',
        description: 'Replace variant configuration',
        icon: <IconList className="text-lg" />,
    },
]

// Operations that support recurring schedules
const RECURRING_SUPPORTED_OPERATIONS = new Set([
    ScheduledChangeOperationType.UpdateStatus,
    ScheduledChangeOperationType.UpdateVariants,
])

// --- Schedule card for the list view ---

function ScheduleStatusTag({ scheduledChange }: { scheduledChange: ScheduledChangeType }): JSX.Element {
    const { executed_at, failure_reason, is_recurring, change_request } = scheduledChange
    const { currentTeam } = useValues(teamLogic)
    const tz = currentTeam?.timezone || 'UTC'

    function getStatus(): { type: LemonTagType; text: string; tooltip?: string } {
        const rejected = change_request?.state === ScheduledChangeRequestState.Rejected
        const denied = rejected || change_request?.state === ScheduledChangeRequestState.Expired
        const deniedText = rejected ? 'Rejected' : 'Approval expired'
        const deniedCause = rejected ? 'The approval request was rejected' : 'The approval request expired'

        if (failure_reason) {
            return { type: 'danger', text: 'Error' }
        } else if (isScheduleDeniedApproval(scheduledChange)) {
            return {
                type: 'danger',
                text: deniedText,
                tooltip: `${deniedCause}, so this change will not be applied.`,
            }
        } else if (executed_at) {
            const executedAt = dayjs(executed_at)
            const tzShort = shortTimeZone(tz, executedAt.toDate()) ?? tz
            return {
                type: 'completion',
                text: 'Complete',
                tooltip: `Completed: ${scheduleDateFromStoredISO(executed_at, tz).format('MMMM D, YYYY h:mm A')} (${tzShort})`,
            }
        } else if (isSchedulePaused(scheduledChange)) {
            return {
                type: 'warning',
                text: 'Paused',
                tooltip: 'Recurring schedule is paused. It will not execute until resumed.',
            }
        } else if (change_request?.state === ScheduledChangeRequestState.Pending) {
            return {
                type: 'warning',
                text: 'Needs approval',
                tooltip: 'This change will be skipped if it is not approved before the scheduled time.',
            }
        } else if (denied && is_recurring) {
            // A denied request on a recurring schedule is not terminal: the sweep skips the next
            // occurrence and requests a fresh approval for the one after, so the row stays active
            // but the tag must not read as a plain "Recurring" that will run.
            return {
                type: 'danger',
                text: deniedText,
                tooltip: `${deniedCause}, so the next occurrence will be skipped. A new approval request will be created for the following occurrence.`,
            }
        } else if (is_recurring) {
            return { type: 'highlight', text: 'Recurring' }
        }
        return { type: 'default', text: 'Scheduled' }
    }

    const { type, text, tooltip } = getStatus()
    return (
        <Tooltip title={tooltip}>
            <LemonTag type={type}>
                <b className="uppercase">{text}</b>
            </LemonTag>
        </Tooltip>
    )
}

function ChangeDescription({
    scheduledChange,
    aggregationLabel,
}: {
    scheduledChange: ScheduledChangeType
    aggregationLabel: AggregationLabel
}): JSX.Element {
    const { payload } = scheduledChange

    if (payload.operation === ScheduledChangeOperationType.UpdateStatus) {
        const isEnabled = payload.value
        return (
            <div className="flex items-center gap-2">
                <IconToggle className="text-muted" />
                <LemonTag type={isEnabled ? 'success' : 'default'} className="uppercase">
                    {isEnabled ? 'Enable' : 'Disable'}
                </LemonTag>
            </div>
        )
    }

    if (payload.operation === ScheduledChangeOperationType.AddReleaseCondition) {
        const releaseText = groupFilters(payload.value, undefined, aggregationLabel)
        return (
            <div className="flex items-center gap-2">
                <IconCalendar className="text-muted" />
                <span className="font-medium">Add condition:</span>
                {typeof releaseText === 'string' && releaseText.startsWith('100% of') ? (
                    <LemonTag type="highlight">{releaseText}</LemonTag>
                ) : (
                    releaseText
                )}
            </div>
        )
    }

    if (payload.operation === ScheduledChangeOperationType.UpdateVariants) {
        const variantCount = payload.value?.variants?.length || 0
        return (
            <div className="flex items-center gap-2">
                <IconList className="text-muted" />
                <span className="font-medium">Update variants:</span>
                <LemonTag type="highlight">
                    {variantCount} variant{variantCount !== 1 ? 's' : ''}
                </LemonTag>
            </div>
        )
    }

    return <span className="text-muted">{JSON.stringify(payload)}</span>
}

function ScheduleTiming({ scheduledChange }: { scheduledChange: ScheduledChangeType }): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const tz = currentTeam?.timezone || 'UTC'
    const scheduledAt = scheduleDateFromStoredISO(scheduledChange.scheduled_at, tz)
    const tzShort = shortTimeZone(tz, dayjs(scheduledChange.scheduled_at).toDate()) ?? tz
    const formattedDate = `${scheduledAt.format(DAYJS_FORMAT)} (${tzShort})`
    const timeStr = scheduledAt.format('h:mm A')

    // Determine the recurring description from either a cron expression or a fixed interval
    let recurringDescription: string | null = null

    if (scheduledChange.cron_expression) {
        recurringDescription = describeCron(scheduledChange.cron_expression)
    } else if (scheduledChange.recurrence_interval) {
        switch (scheduledChange.recurrence_interval) {
            case RecurrenceInterval.Daily:
                recurringDescription = `Every day at ${timeStr}`
                break
            case RecurrenceInterval.Weekly:
                recurringDescription = `Every ${scheduledAt.format('dddd')} at ${timeStr}`
                break
            case RecurrenceInterval.Monthly: {
                const dayOfMonth = scheduledAt.date()
                const dayText = dayOfMonth >= 29 ? 'last day' : scheduledAt.format('Do')
                recurringDescription = `Monthly on the ${dayText} at ${timeStr}`
                break
            }
            case RecurrenceInterval.Yearly:
                recurringDescription = `Yearly on ${scheduledAt.format('MMMM Do')} at ${timeStr}`
                break
            default:
                recurringDescription = `Every ${scheduledChange.recurrence_interval}`
        }
    }

    if (recurringDescription) {
        if (isSchedulePaused(scheduledChange)) {
            return (
                <Tooltip title={`Was: ${recurringDescription}. Resume to continue.`}>
                    <span className="text-muted line-through">{recurringDescription}</span>
                </Tooltip>
            )
        }

        const endDateStr = scheduledChange.end_date
            ? ` · Ends ${scheduleDateFromStoredISO(scheduledChange.end_date, tz).format('MMM D, YYYY')}`
            : ''
        return (
            <Tooltip title={`Next: ${formattedDate}${endDateStr}`}>
                <span>{recurringDescription}</span>
            </Tooltip>
        )
    }

    return <span>{formattedDate}</span>
}

function ScheduleCard({
    scheduledChange,
    aggregationLabel,
    canEdit,
    onDelete,
    onPause,
    onResume,
    onEdit,
}: {
    scheduledChange: ScheduledChangeType
    aggregationLabel: AggregationLabel
    canEdit: boolean
    onDelete: (id: number) => void
    onPause: (id: number) => void
    onResume: (id: number) => void
    onEdit: (schedule: ScheduledChangeType) => void
}): JSX.Element {
    const paused = isSchedulePaused(scheduledChange)
    const isCompleted = !!scheduledChange.executed_at

    return (
        <div
            className={`rounded border p-3 bg-bg-light flex items-center justify-between gap-4 ${isCompleted ? 'opacity-60' : ''}`}
        >
            <div className="flex flex-col gap-1 min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                    <ChangeDescription scheduledChange={scheduledChange} aggregationLabel={aggregationLabel} />
                    <ScheduleStatusTag scheduledChange={scheduledChange} />
                </div>
                <div className="text-xs text-muted">
                    <ScheduleTiming scheduledChange={scheduledChange} />
                </div>
                {scheduledChange.failure_reason && (
                    <div className="text-xs text-danger">{scheduledChange.failure_reason}</div>
                )}
                {scheduledChange.change_request && (
                    <div className="text-xs">
                        <Link
                            to={urls.approval(scheduledChange.change_request.id)}
                            data-attr="scheduled-change-view-approval-request"
                        >
                            View approval request
                        </Link>
                    </div>
                )}
                <div className="flex items-center gap-1.5 text-xs text-muted">
                    {scheduledChange.created_by && (
                        <>
                            <ProfilePicture user={scheduledChange.created_by} size="xs" />
                            <span>{scheduledChange.created_by.first_name || scheduledChange.created_by.email}</span>
                        </>
                    )}
                    {scheduledChange.created_at && (
                        <>
                            <span>·</span>
                            <TZLabel time={scheduledChange.created_at} />
                        </>
                    )}
                </div>
            </div>
            {!isCompleted && canEdit && (
                <div className="flex items-center gap-1 shrink-0">
                    <LemonButton
                        size="small"
                        icon={<IconPencil />}
                        tooltip="Edit"
                        onClick={() => onEdit(scheduledChange)}
                    />
                    {scheduledChange.is_recurring && (
                        <LemonButton
                            size="small"
                            icon={<IconPause />}
                            tooltip="Pause recurring"
                            onClick={() => onPause(scheduledChange.id)}
                        />
                    )}
                    {paused && (
                        <LemonButton
                            size="small"
                            icon={<IconPlay />}
                            tooltip="Resume recurring"
                            onClick={() => onResume(scheduledChange.id)}
                        />
                    )}
                    <LemonButton
                        size="small"
                        status="danger"
                        icon={<IconTrash />}
                        tooltip="Delete"
                        onClick={() => onDelete(scheduledChange.id)}
                    />
                </div>
            )}
        </div>
    )
}

export default function FeatureFlagSchedule(): JSX.Element {
    const {
        featureFlag: loadedFeatureFlag,
        scheduledChangesLoading,
        scheduledChangeOperation,
        scheduleDateMarker,
        schedulePayload,
        schedulePayloadErrors,
        isRecurring,
        cronExpression,
        endDate,
        repeatsValue,
        cronPreview,
        activeSchedules,
        completedSchedules,
        schedulePreset,
        customPairEnableCron,
        customPairDisableCron,
        customPairEnableCronPreview,
        customPairDisableCronPreview,
        canCreatePairedSchedule,
        hasEarlyAccessFeatures,
        scheduleTimelineOccurrences,
        scheduleFormState,
        scheduleFormCollapsible,
        savedVariantKeys,
    } = useValues(featureFlagLogic)
    // The Schedule tab is not offered for another config version (availableTabs), so the document is v1.
    const featureFlag = loadedFeatureFlag as FeatureFlagWithV1Config
    const {
        deleteScheduledChange,
        setScheduleDateMarker,
        setSchedulePickedDay,
        setSchedulePayload,
        setScheduledChangeOperation,
        createScheduledChange,
        setCronExpression,
        setRepeatsValue,
        setEndDate,
        stopRecurringScheduledChange,
        resumeRecurringScheduledChange,
        setSchedulePreset,
        setCustomPairCron,
        createPairedSchedule,
        setScheduleFormExpanded,
    } = useActions(featureFlagLogic)
    const {
        isEditOpen,
        editingSchedule,
        editScheduledAt,
        editCronExpression,
        editEndDate,
        editIsRecurring,
        editPayloadValue,
        editRepeatsValue,
        editCronPreview,
        editOperationType,
        hasEditChanges,
        editValidationErrors,
        editSaving,
    } = useValues(featureFlagScheduleEditLogic({ id: featureFlag.id ?? 'new' }))
    const {
        openEdit,
        closeEdit,
        setEditScheduledAt,
        setEditPickedDay,
        setEditCronExpression,
        setEditEndDate,
        setEditPayloadValue,
        setEditRepeatsValue,
        saveEdit,
    } = useActions(featureFlagScheduleEditLogic({ id: featureFlag.id ?? 'new' }))
    const { aggregationLabel } = useValues(groupsModel)
    const { currentTeam } = useValues(teamLogic)
    const scheduleTimezone = currentTeam?.timezone || 'UTC'

    const aggregationGroupTypeIndex = featureFlag.filters.aggregation_group_type_index
    const scheduleFilters = { ...schedulePayload.filters, aggregation_group_type_index: aggregationGroupTypeIndex }

    // Release condition sets are OR'd. The sets that bucket on one identifier share a hash. A condition
    // at or below a rollout the flag already serves to everyone therefore reaches nobody new.
    const scheduledAggregationTarget = sharedAggregationTarget(
        schedulePayload.filters?.groups,
        aggregationGroupTypeIndex
    )
    const servedOnSharedTarget = maxUntargetedRolloutPercentage(
        featureFlag.filters.groups,
        aggregationGroupTypeIndex,
        scheduledAggregationTarget
    )
    const scheduledConditionRollout = maxRolloutPercentage(schedulePayload.filters?.groups)
    const conditionReachesNobodyNew =
        scheduledChangeOperation === ScheduledChangeOperationType.AddReleaseCondition &&
        servedOnSharedTarget !== null &&
        scheduledConditionRollout !== null &&
        // An untouched form starts at 0%, where nobody has said what they want yet.
        scheduledConditionRollout > 0 &&
        scheduledConditionRollout <= servedOnSharedTarget
    // The banner splits these across elements to survive a page translator, so it cannot also be the
    // announced string. Both read these three parts, so the wording cannot drift between them.
    const coveredLead = featureFlag.active
        ? 'This flag already serves'
        : 'This flag is disabled, but it is already set to serve'
    const coveredTarget = aggregationLabel(scheduledAggregationTarget, true).plural
    const coveredTail =
        'will not change who sees the flag. To stage a rollout, lower the existing condition first, then schedule the increases.'

    const { variants: displayVariants, payloads: displayPayloads } = getScheduledVariantsPayloads(
        featureFlag,
        schedulePayload
    )

    const variantErrors = displayVariants.map(({ key: variantKey }) => ({
        key: validateFeatureFlagVariantKey(variantKey, savedVariantKeys),
    }))

    // A bad sum is rejected when the change fires. Other operations leave variants untouched.
    const variantRolloutSumError =
        scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants
            ? validateVariantRolloutSum(displayVariants)
            : undefined

    function getScheduleDisabledReason(): string | undefined {
        if (!scheduleDateMarker) {
            return 'Select the scheduled date and time'
        }
        if (isRecurring && repeatsValue === 'none') {
            return 'Select a repeat interval'
        }
        if (isRecurring && cronExpression !== null && cronExpression.trim() === '') {
            return 'Enter a cron expression'
        }
        if (repeatsValue === 'cron' && cronPreview === 'Invalid cron expression') {
            return 'Enter a valid cron expression'
        }
        if (hasFormErrors(schedulePayloadErrors)) {
            return 'Fix release condition errors'
        }
        if (
            scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants &&
            variantErrors.some((error) => error.key != null)
        ) {
            return 'Fix schedule variant changes errors'
        }
        return variantRolloutSumError
    }

    const supportsRecurring = RECURRING_SUPPORTED_OPERATIONS.has(scheduledChangeOperation)

    // UpdateVariants is only available for multivariate flags
    const availableOptions = CHANGE_TYPE_OPTIONS.filter(
        (opt) => opt.value !== ScheduledChangeOperationType.UpdateVariants || featureFlag.filters.multivariate
    )

    const showCollapsedFormButton = featureFlag.can_edit && scheduleFormState === 'collapsed'

    return (
        <div className="flex flex-col gap-4">
            {/* Plan header: what-happens-next timeline, plus the schedule action while the form is collapsed */}
            {scheduleFormState === 'loading' ? (
                <LemonSkeleton className="h-10" />
            ) : (
                (scheduleTimelineOccurrences.length > 0 || showCollapsedFormButton) && (
                    <div className="flex flex-col gap-1">
                        <div className="flex items-center gap-4 min-h-8">
                            {scheduleTimelineOccurrences.length > 0 && (
                                <h3 className="font-semibold text-base m-0">What happens next</h3>
                            )}
                            {showCollapsedFormButton && (
                                <LemonButton
                                    className="ml-auto"
                                    type="primary"
                                    icon={<IconPlus />}
                                    onClick={() => setScheduleFormExpanded(true)}
                                    data-attr="feature-flag-open-schedule-form"
                                >
                                    Schedule a change
                                </LemonButton>
                            )}
                        </div>
                        <ScheduleTimeline
                            occurrences={scheduleTimelineOccurrences}
                            currentRolloutPercentage={projectedRolloutPercentage(featureFlag.filters)}
                            timezone={scheduleTimezone}
                        />
                    </div>
                )
            )}

            {!featureFlag.can_edit && (
                <LemonBanner type="info">
                    You don't have the necessary permissions to schedule changes to this flag. Contact your
                    administrator to request editing rights.
                </LemonBanner>
            )}

            {/* Creation form */}
            {featureFlag.can_edit && scheduleFormState === 'expanded' && (
                <div className="rounded border p-4 bg-bg-light flex flex-col gap-4">
                    <div className="flex items-start justify-between gap-2">
                        <div>
                            <h3 className="font-semibold text-base mb-1">Schedule a change</h3>
                            <span className="text-sm text-muted">
                                Automatically change flag properties at a future point in time.
                            </span>
                        </div>
                        {scheduleFormCollapsible && (
                            <LemonButton
                                size="small"
                                icon={<IconX />}
                                tooltip="Close"
                                onClick={() => setScheduleFormExpanded(false)}
                                data-attr="feature-flag-close-schedule-form"
                            />
                        )}
                    </div>

                    {/* Row 1: Change type + Date/Repeat controls */}
                    <div className="flex flex-wrap gap-3 items-start">
                        <div className="flex flex-col gap-1">
                            <label className="text-xs font-medium text-muted">Change type</label>
                            <LemonSelect<ScheduledChangeOperationType>
                                className="min-w-44"
                                value={scheduledChangeOperation}
                                onChange={(value) => value && setScheduledChangeOperation(value)}
                                options={availableOptions.map((opt) => ({
                                    value: opt.value,
                                    label: opt.label,
                                    icon: opt.icon,
                                }))}
                            />
                        </div>
                        {!schedulePreset && (
                            <div className="flex flex-col gap-1">
                                <label className="text-xs font-medium text-muted">
                                    {repeatsValue === 'cron' ? (
                                        <Tooltip title="Time is computed from the cron expression">
                                            <span>Next run</span>
                                        </Tooltip>
                                    ) : (
                                        <>
                                            Date and time <ProjectTimezoneHint />
                                        </>
                                    )}
                                </label>
                                <LemonCalendarSelectInput
                                    value={scheduleDateMarker}
                                    onChange={(value) => {
                                        setScheduleDateMarker(value)
                                        setSchedulePickedDay(value)
                                        if (repeatsValue === 'cron' && cronExpression && value) {
                                            // Re-snap to the next cron match from the newly picked date
                                            setCronExpression(cronExpression)
                                        }
                                    }}
                                    placeholder="Select date"
                                    selectionPeriod="upcoming"
                                    selectionPeriodTimezone={scheduleTimezone}
                                    granularity={repeatsValue === 'cron' ? 'day' : 'minute'}
                                    format={repeatsValue === 'cron' ? 'MMMM D, YYYY' : undefined}
                                    clearable
                                />
                            </div>
                        )}
                        {supportsRecurring && (
                            <>
                                <div className="flex flex-col gap-1">
                                    <label className="text-xs font-medium text-muted">Repeats</label>
                                    <LemonSelect
                                        className="min-w-36"
                                        value={schedulePreset ?? repeatsValue}
                                        onChange={(value) => {
                                            if (
                                                value === 'business_hours' ||
                                                value === 'weekdays_only' ||
                                                value === 'custom_pair'
                                            ) {
                                                setSchedulePreset(value)
                                            } else {
                                                setSchedulePreset(null)
                                                setRepeatsValue(value)
                                            }
                                        }}
                                        options={
                                            scheduledChangeOperation === ScheduledChangeOperationType.UpdateStatus
                                                ? [
                                                      {
                                                          title: 'Single schedule',
                                                          options: [
                                                              {
                                                                  value: 'none' as const,
                                                                  label: 'Does not repeat',
                                                              },
                                                              {
                                                                  value: RecurrenceInterval.Daily,
                                                                  label: 'Daily',
                                                              },
                                                              {
                                                                  value: RecurrenceInterval.Weekly,
                                                                  label: 'Weekly',
                                                              },
                                                              {
                                                                  value: RecurrenceInterval.Monthly,
                                                                  label: 'Monthly',
                                                              },
                                                              {
                                                                  value: RecurrenceInterval.Yearly,
                                                                  label: 'Yearly',
                                                              },
                                                              {
                                                                  value: 'cron' as const,
                                                                  label: 'Custom (cron)',
                                                              },
                                                          ],
                                                      },
                                                      {
                                                          title: 'Paired schedules',
                                                          options: [
                                                              {
                                                                  value: 'business_hours' as const,
                                                                  label: 'Business hours',
                                                              },
                                                              {
                                                                  value: 'weekdays_only' as const,
                                                                  label: 'Weekdays only',
                                                              },
                                                              {
                                                                  value: 'custom_pair' as const,
                                                                  label: 'Custom pair',
                                                              },
                                                          ],
                                                      },
                                                  ]
                                                : [
                                                      {
                                                          value: 'none' as const,
                                                          label: 'Does not repeat',
                                                      },
                                                      {
                                                          value: RecurrenceInterval.Daily,
                                                          label: 'Daily',
                                                      },
                                                      {
                                                          value: RecurrenceInterval.Weekly,
                                                          label: 'Weekly',
                                                      },
                                                      {
                                                          value: RecurrenceInterval.Monthly,
                                                          label: 'Monthly',
                                                      },
                                                      {
                                                          value: RecurrenceInterval.Yearly,
                                                          label: 'Yearly',
                                                      },
                                                      {
                                                          value: 'cron' as const,
                                                          label: 'Custom (cron)',
                                                      },
                                                  ]
                                        }
                                    />
                                </div>
                                {!schedulePreset && repeatsValue === 'cron' && (
                                    <div className="flex flex-col gap-1 min-w-48">
                                        <label className="text-xs font-medium text-muted">Cron expression</label>
                                        <LemonInput
                                            className="font-mono"
                                            value={cronExpression ?? ''}
                                            onChange={(value) => setCronExpression(value)}
                                            placeholder="0 9 * * 1-5"
                                        />
                                        {cronPreview && <span className="text-xs text-muted">{cronPreview}</span>}
                                    </div>
                                )}
                                {(isRecurring || !!schedulePreset) && (
                                    <div className="flex flex-col gap-1">
                                        <label className="text-xs font-medium text-muted flex items-center gap-1">
                                            Ends
                                            <Tooltip
                                                interactive
                                                title={
                                                    <>
                                                        Schedule will run through end of this day in the{' '}
                                                        <Link
                                                            to={urls.settings(
                                                                'environment-customization',
                                                                'date-and-time'
                                                            )}
                                                            target="_blank"
                                                        >
                                                            project's timezone
                                                        </Link>
                                                    </>
                                                }
                                            >
                                                <IconInfo className="text-muted text-base" />
                                            </Tooltip>
                                        </label>
                                        <LemonCalendarSelectInput
                                            value={endDate}
                                            onChange={(value) => setEndDate(value)}
                                            placeholder="Never"
                                            selectionPeriod="upcoming"
                                            selectionPeriodTimezone={scheduleTimezone}
                                            granularity="day"
                                            clearable
                                        />
                                    </div>
                                )}
                            </>
                        )}
                    </div>

                    {/* Paired preset summary */}
                    {schedulePreset && schedulePreset !== 'custom_pair' && (
                        <div className="rounded border p-4 flex flex-col gap-2">
                            <p className="text-sm font-medium m-0">
                                {PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only'].label}
                            </p>
                            <p className="text-muted text-sm m-0">
                                {PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only'].description}
                            </p>
                            <div className="flex gap-4">
                                <div className="flex flex-col gap-0.5">
                                    <span className="text-xs font-medium text-success">Enable</span>
                                    <span className="text-xs text-muted font-mono">
                                        {
                                            PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only']
                                                .enableCron
                                        }
                                    </span>
                                    <span className="text-xs text-muted">
                                        {describeCron(
                                            PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only']
                                                .enableCron
                                        )}
                                    </span>
                                </div>
                                <div className="flex flex-col gap-0.5">
                                    <span className="text-xs font-medium text-danger">Disable</span>
                                    <span className="text-xs text-muted font-mono">
                                        {
                                            PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only']
                                                .disableCron
                                        }
                                    </span>
                                    <span className="text-xs text-muted">
                                        {describeCron(
                                            PAIRED_PRESETS[schedulePreset as 'business_hours' | 'weekdays_only']
                                                .disableCron
                                        )}
                                    </span>
                                </div>
                            </div>
                        </div>
                    )}

                    {/* Custom pair cron inputs */}
                    {schedulePreset === 'custom_pair' && (
                        <div className="rounded border p-4 flex flex-col gap-3">
                            <p className="text-sm font-medium m-0">Custom paired schedule</p>
                            <p className="text-muted text-sm m-0">
                                Enter two cron expressions: one to enable the flag and one to disable it.
                            </p>
                            <div className="flex gap-4">
                                <div className="flex flex-col gap-1 flex-1">
                                    <label className="text-xs font-medium text-success">Enable cron</label>
                                    <LemonInput
                                        className="font-mono"
                                        value={customPairEnableCron}
                                        onChange={(value) => setCustomPairCron('enable', value)}
                                        placeholder="0 9 * * 1-5"
                                    />
                                    {customPairEnableCronPreview && (
                                        <span className="text-xs text-muted">{customPairEnableCronPreview}</span>
                                    )}
                                </div>
                                <div className="flex flex-col gap-1 flex-1">
                                    <label className="text-xs font-medium text-danger">Disable cron</label>
                                    <LemonInput
                                        className="font-mono"
                                        value={customPairDisableCron}
                                        onChange={(value) => setCustomPairCron('disable', value)}
                                        placeholder="0 17 * * 1-5"
                                    />
                                    {customPairDisableCronPreview && (
                                        <span className="text-xs text-muted">{customPairDisableCronPreview}</span>
                                    )}
                                </div>
                            </div>
                        </div>
                    )}

                    {/* Row 2: Configuration panel */}
                    {!schedulePreset && scheduledChangeOperation === ScheduledChangeOperationType.UpdateStatus && (
                        <div className="rounded border p-4 flex flex-col gap-2">
                            <p className="text-muted text-sm m-0">
                                The flag will be <strong>{schedulePayload.active ? 'enabled' : 'disabled'}</strong>
                                {scheduleDateMarker ? (
                                    <>
                                        {` on ${scheduleDateMarker.format(DAYJS_FORMAT)} `}
                                        <ProjectTimezoneHint />
                                    </>
                                ) : (
                                    ' on the scheduled date'
                                )}
                                .
                            </p>
                            <LemonSwitch
                                checked={!!schedulePayload.active}
                                onChange={(checked) => setSchedulePayload(null, checked)}
                                label={schedulePayload.active ? 'Flag will be enabled' : 'Flag will be disabled'}
                                bordered
                            />
                        </div>
                    )}
                    {scheduledChangeOperation === ScheduledChangeOperationType.AddReleaseCondition && (
                        <div className="flex flex-col gap-3">
                            <p className="text-muted text-sm m-0">
                                This condition will be appended to the flag's existing release conditions; it will not
                                replace them.
                            </p>
                            <div className="rounded border p-3">
                                <FeatureFlagReleaseConditionsCollapsible
                                    id={`schedule-release-conditions-${featureFlag.id}`}
                                    filters={scheduleFilters}
                                    onChange={(value, errors) => setSchedulePayload(value, null, errors, null, null)}
                                    hideMatchOptions
                                    hasEarlyAccessFeatures={hasEarlyAccessFeatures}
                                />
                            </div>
                        </div>
                    )}
                    {scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants &&
                        !!featureFlag.filters.multivariate && (
                            <div className="rounded border p-3">
                                <FeatureFlagVariantsForm
                                    variants={displayVariants}
                                    payloads={displayPayloads}
                                    onAddVariant={() => {
                                        const newVariants = [
                                            ...displayVariants,
                                            { key: '', name: '', rollout_percentage: 0 },
                                        ]
                                        setSchedulePayload(null, null, null, newVariants, displayPayloads)
                                    }}
                                    onRemoveVariant={(index) => {
                                        const newVariants = displayVariants.filter((_, i) => i !== index)
                                        const newPayloads = { ...displayPayloads }
                                        delete newPayloads[index]
                                        setSchedulePayload(null, null, null, newVariants, newPayloads)
                                    }}
                                    onDistributeEqually={() => {
                                        if (displayVariants.length === 0) {
                                            return
                                        }
                                        const equalPercentage = Math.floor(100 / displayVariants.length)
                                        const remainder = 100 - equalPercentage * displayVariants.length
                                        const distributedVariants = displayVariants.map((variant, index) => ({
                                            ...variant,
                                            rollout_percentage: equalPercentage + (index === 0 ? remainder : 0),
                                        }))
                                        setSchedulePayload(null, null, null, distributedVariants, displayPayloads)
                                    }}
                                    onVariantChange={(index, field, value) => {
                                        const newVariants = [...displayVariants]
                                        newVariants[index] = { ...newVariants[index], [field]: value }
                                        setSchedulePayload(null, null, null, newVariants, displayPayloads)
                                    }}
                                    onPayloadChange={(index, value) => {
                                        const newPayloads = { ...displayPayloads }
                                        if (value === undefined) {
                                            delete newPayloads[index]
                                        } else {
                                            newPayloads[index] = value
                                        }
                                        setSchedulePayload(null, null, null, displayVariants, newPayloads)
                                    }}
                                    variantErrors={variantErrors}
                                />
                            </div>
                        )}

                    {/* The banner mounts and unmounts as the rollout field changes, and a live region that
                        appears already populated is not announced. This one stays mounted and only its text
                        changes, so each change is a mutation a screen reader reads out. sr-only takes it out
                        of flow, so the empty case adds no gap to the column. */}
                    <span aria-live="polite" aria-atomic="true" className="sr-only">
                        {conditionReachesNobodyNew
                            ? `${coveredLead} ${servedOnSharedTarget}% of all ${coveredTarget}, and release conditions are combined with OR. A condition at ${scheduledConditionRollout}% ${coveredTail}`
                            : ''}
                    </span>
                    {conditionReachesNobodyNew && (
                        <LemonBanner type="warning">
                            {/* These values move while the banner stays up. Each one is therefore its own element
                                rather than a bare text node among siblings. A page-translation extension swaps such a
                                node for a <font>. React then writes the new value to the detached node. */}
                            <span>{coveredLead}</span> <span translate="no">{`${servedOnSharedTarget}%`}</span> of all{' '}
                            <span>{coveredTarget}</span>, and release conditions are combined with OR. A condition at{' '}
                            <span translate="no">{`${scheduledConditionRollout}%`}</span> {coveredTail}
                        </LemonBanner>
                    )}

                    {/* Warning when updating variants won't actually change what anyone sees */}
                    {scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants &&
                        !!featureFlag.filters.multivariate &&
                        (!featureFlag.active || hasZeroRollout(featureFlag.filters)) && (
                            <LemonBanner type="warning">
                                This flag is currently{' '}
                                {!featureFlag.active ? 'disabled' : 'set to 0% rollout on all release conditions'}, so
                                nobody will see any variant when this change runs. Updating variants alone won't make
                                the rollout go live. Also schedule a status change or update the release conditions.
                            </LemonBanner>
                        )}

                    {/* Warning for recurring variant updates */}
                    {isRecurring &&
                        scheduledChangeOperation === ScheduledChangeOperationType.UpdateVariants &&
                        !!featureFlag.filters.multivariate && (
                            <LemonBanner type="warning">
                                This will reset variants to the configuration above on each recurrence. Any manual
                                changes made between runs will be overwritten.
                            </LemonBanner>
                        )}

                    {/* Hint when creating a single recurring schedule with no other active schedules */}
                    {isRecurring && !schedulePreset && activeSchedules.length === 0 && (
                        <LemonBanner type="info">
                            Recurring schedules work best when paired with a complementary schedule. For example, enable
                            the flag on weekday mornings and disable it on Friday evenings. Try the "Paired schedules"
                            presets in the Repeats dropdown above.
                        </LemonBanner>
                    )}

                    <div className="flex items-center justify-end">
                        {schedulePreset ? (
                            <LemonButton
                                type="primary"
                                onClick={createPairedSchedule}
                                disabledReason={
                                    !canCreatePairedSchedule
                                        ? schedulePreset === 'custom_pair'
                                            ? 'Enter valid enable and disable cron expressions'
                                            : undefined
                                        : undefined
                                }
                            >
                                Schedule pair
                            </LemonButton>
                        ) : (
                            <LemonButton
                                type="primary"
                                onClick={createScheduledChange}
                                disabledReason={getScheduleDisabledReason()}
                            >
                                Schedule
                            </LemonButton>
                        )}
                    </div>
                </div>
            )}

            {/* Schedule list */}
            {activeSchedules.length > 0 && (
                <div className="flex flex-col gap-2">
                    <h3 className="font-semibold text-base">
                        Active & upcoming
                        <span className="text-muted font-normal ml-1">({activeSchedules.length})</span>
                    </h3>
                    <div className="flex flex-col gap-2">
                        {activeSchedules.map((sc: ScheduledChangeType) => (
                            <ScheduleCard
                                key={sc.id}
                                scheduledChange={sc}
                                aggregationLabel={aggregationLabel}
                                canEdit={featureFlag.can_edit}
                                onDelete={deleteScheduledChange}
                                onPause={stopRecurringScheduledChange}
                                onResume={resumeRecurringScheduledChange}
                                onEdit={openEdit}
                            />
                        ))}
                    </div>
                </div>
            )}

            {completedSchedules.length > 0 && (
                <LemonCollapse
                    className="bg-bg-light"
                    panels={[
                        {
                            key: 'history',
                            header: `History (${completedSchedules.length})`,
                            content: (
                                <div className="flex flex-col gap-2">
                                    {completedSchedules.map((sc: ScheduledChangeType) => (
                                        <ScheduleCard
                                            key={sc.id}
                                            scheduledChange={sc}
                                            aggregationLabel={aggregationLabel}
                                            canEdit={false}
                                            onDelete={deleteScheduledChange}
                                            onPause={stopRecurringScheduledChange}
                                            onResume={resumeRecurringScheduledChange}
                                            onEdit={openEdit}
                                        />
                                    ))}
                                </div>
                            ),
                        },
                    ]}
                />
            )}

            {!scheduledChangesLoading && activeSchedules.length === 0 && completedSchedules.length === 0 && (
                <div className="rounded border border-dashed p-6 flex flex-col items-center gap-2 text-center">
                    <span className="text-muted text-sm">No scheduled changes yet</span>
                    {featureFlag.can_edit && (
                        <span className="text-muted text-xs">
                            Use the form above to schedule flag changes for a future date.
                        </span>
                    )}
                </div>
            )}

            {/* Edit modal */}
            <LemonModal
                isOpen={isEditOpen}
                onClose={closeEdit}
                title="Edit scheduled change"
                footer={
                    <>
                        <LemonButton onClick={closeEdit}>Cancel</LemonButton>
                        <LemonButton
                            type="primary"
                            onClick={saveEdit}
                            loading={editSaving}
                            disabledReason={
                                !hasEditChanges
                                    ? 'No changes to save'
                                    : Object.keys(editValidationErrors).length > 0
                                      ? String(Object.values(editValidationErrors)[0])
                                      : undefined
                            }
                        >
                            Save changes
                        </LemonButton>
                    </>
                }
            >
                <div className="flex flex-col gap-4">
                    {editOperationType === ScheduledChangeOperationType.UpdateStatus && (
                        <div className="flex flex-col gap-1">
                            <label className="text-xs font-medium text-muted">Status</label>
                            <LemonSwitch
                                checked={editPayloadValue}
                                onChange={(checked) => setEditPayloadValue(checked)}
                                label={editPayloadValue ? 'Flag will be enabled' : 'Flag will be disabled'}
                                bordered
                            />
                        </div>
                    )}

                    <div className="flex flex-col gap-1">
                        <label className="text-xs font-medium text-muted">
                            {editRepeatsValue === 'cron' ? (
                                'Next run'
                            ) : (
                                <>
                                    Date and time <ProjectTimezoneHint />
                                </>
                            )}
                        </label>
                        <LemonCalendarSelectInput
                            value={editScheduledAt}
                            onChange={(value) => {
                                setEditScheduledAt(value)
                                setEditPickedDay(value)
                                if (editRepeatsValue === 'cron' && editCronExpression && value) {
                                    // Re-snap to the next cron match from the newly picked date
                                    setEditCronExpression(editCronExpression)
                                }
                            }}
                            placeholder="Select date"
                            selectionPeriod="upcoming"
                            selectionPeriodTimezone={scheduleTimezone}
                            granularity={editRepeatsValue === 'cron' ? 'day' : 'minute'}
                            format={editRepeatsValue === 'cron' ? 'MMMM D, YYYY' : undefined}
                            clearable
                        />
                        {editValidationErrors.scheduledAt && (
                            <span className="text-xs text-danger">{editValidationErrors.scheduledAt}</span>
                        )}
                    </div>

                    <div className="flex flex-col gap-1">
                        <label className="text-xs font-medium text-muted">Repeats</label>
                        <LemonSelect
                            className="min-w-36"
                            value={editRepeatsValue}
                            onChange={setEditRepeatsValue}
                            options={[
                                { value: 'none' as const, label: 'Does not repeat' },
                                { value: RecurrenceInterval.Daily, label: 'Daily' },
                                { value: RecurrenceInterval.Weekly, label: 'Weekly' },
                                { value: RecurrenceInterval.Monthly, label: 'Monthly' },
                                { value: RecurrenceInterval.Yearly, label: 'Yearly' },
                                { value: 'cron' as const, label: 'Custom (cron)' },
                            ]}
                        />
                    </div>

                    {editRepeatsValue === 'cron' && (
                        <div className="flex flex-col gap-1">
                            <label className="text-xs font-medium text-muted">Cron expression</label>
                            <LemonInput
                                className="font-mono"
                                value={editCronExpression ?? ''}
                                onChange={(value) => setEditCronExpression(value)}
                                placeholder="0 9 * * 1-5"
                            />
                            {editValidationErrors.cronExpression ? (
                                <span className="text-xs text-danger">{editValidationErrors.cronExpression}</span>
                            ) : (
                                editCronPreview && <span className="text-xs text-muted">{editCronPreview}</span>
                            )}
                        </div>
                    )}

                    {editIsRecurring && (
                        <div className="flex flex-col gap-1">
                            <label className="text-xs font-medium text-muted">Ends</label>
                            <LemonCalendarSelectInput
                                value={editEndDate}
                                onChange={(value) => setEditEndDate(value)}
                                placeholder="Never"
                                selectionPeriod="upcoming"
                                selectionPeriodTimezone={scheduleTimezone}
                                granularity="day"
                                clearable
                            />
                            {editValidationErrors.endDate && (
                                <span className="text-xs text-danger">{editValidationErrors.endDate}</span>
                            )}
                        </div>
                    )}

                    {editingSchedule?.payload.operation === ScheduledChangeOperationType.AddReleaseCondition && (
                        <div className="flex flex-col gap-1">
                            <label className="text-xs font-medium text-muted">Release condition</label>
                            <div className="rounded border p-2 bg-bg-light text-sm">
                                {groupFilters(editingSchedule.payload.value, undefined, aggregationLabel)}
                            </div>
                            <span className="text-xs text-muted">
                                To change the release condition, delete this schedule and create a new one.
                            </span>
                        </div>
                    )}
                </div>
            </LemonModal>
        </div>
    )
}
