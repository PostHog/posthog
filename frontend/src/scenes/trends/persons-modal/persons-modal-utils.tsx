import { PropertyKeyInfo } from 'lib/components/PropertyKeyInfo'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { isGroupType, isSessionType } from 'lib/utils/guards'
import { objectsEqual } from 'lib/utils/objects'
import { capitalizeFirstLetter, pluralize } from 'lib/utils/strings'
import { BREAKDOWN_BASELINE_STRING_LABEL, isOtherBreakdown } from 'scenes/insights/utils'
import type { SessionPlayerModalRecordingList } from 'scenes/session-recordings/player/modal/sessionPlayerModalLogic'

import { Noun } from '~/models/groupsModel'
import { isTrendsQuery } from '~/queries/schema/node-guards'
import {
    ActorsQuery,
    BreakdownItem,
    FunnelsActorsQuery,
    InsightActorsQuery,
    InsightActorsQueryOptionsResponse,
    insightActorsQueryOptionsResponseKeys,
    NodeKind,
} from '~/queries/schema/schema-general'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'
import {
    AccessControlLevel,
    AccessControlResourceType,
    ActorType,
    ExportContext,
    MatchedRecording,
    StepOrderValue,
} from '~/types'

import { groupDisplayId } from 'products/persons/frontend/components/GroupActorDisplay'
import { asDisplay, pickBestPersonDistinctId } from 'products/persons/frontend/person-utils'

import type { PersonsModalPlayerRecordingList } from './personsModalLogic'

export const funnelTitle = (props: {
    converted: boolean
    step: number
    breakdown_value?: string
    label?: string
    seriesId?: number
    order_type?: StepOrderValue
}): JSX.Element => {
    return (
        <>
            {props.order_type === StepOrderValue.UNORDERED ? (
                <>
                    {props.converted ? (
                        <>Completed {pluralize(props.step, 'step', 'steps')}</>
                    ) : (
                        <>
                            Completed {pluralize(props.step - 1, 'step', 'steps')}, did not complete{' '}
                            {pluralize(props.step, 'step', 'steps')}
                        </>
                    )}
                </>
            ) : (
                <>
                    {props.converted ? 'Completed' : 'Dropped off at'} step {props.step} •{' '}
                    <PropertyKeyInfo value={props.label || ''} disablePopover type={TaxonomicFilterGroupType.Events} />
                </>
            )}{' '}
            {props?.breakdown_value ? `• ${props.breakdown_value}` : ''}
        </>
    )
}

type pathModes = 'completion' | 'dropOff' | 'continue'
export const pathsTitle = (props: { mode: pathModes; label: string }): React.ReactNode => {
    const modeMap: Record<pathModes, string> = {
        completion: 'Completed',
        dropOff: 'Dropped off after',
        continue: 'Continued after',
    }
    return (
        <>
            {modeMap[props.mode]} step{' '}
            <PropertyKeyInfo value={props.label.replace(/(^[0-9]+_)/, '') || ''} disablePopover />
        </>
    )
}

// `InsightActorsQueryOptionsResponse` also carries non-option fields (e.g. `warnings` inherited
// from analytics-response semantics) that must not be rendered as UI option lists. Exclude them
// from the option-key union, and iterate the explicit allowlist at runtime rather than Object.keys.
type InsightActorsQueryOptionKey = Exclude<keyof InsightActorsQueryOptionsResponse, 'warnings'>
type InsightActorsQueryOptionTuple = {
    [K in InsightActorsQueryOptionKey]: [K, NonNullable<InsightActorsQueryOptionsResponse[K]>]
}[InsightActorsQueryOptionKey]

/** Backend option values are `string | number`, so array breakdown values arrive JSON-encoded. */
const parseFunnelBreakdownOptionValue = (value: string | number): string | number | (string | number)[] => {
    if (typeof value === 'string' && value.startsWith('[')) {
        try {
            const parsed = JSON.parse(value)
            if (Array.isArray(parsed)) {
                return parsed
            }
        } catch {
            // a literal breakdown value that merely looks like JSON
        }
    }
    return value
}

/** Map a breakdown dropdown selection back onto `funnelStepBreakdown` (Baseline = no filter). */
export const funnelStepBreakdownFromSelectValue = (
    value: string | number | null
): FunnelsActorsQuery['funnelStepBreakdown'] => {
    if (value === null || value === BREAKDOWN_BASELINE_STRING_LABEL) {
        return null
    }
    return parseFunnelBreakdownOptionValue(value)
}

/**
 * Find the dropdown option matching the query's current `funnelStepBreakdown`. Matches by parsed
 * deep-compare rather than re-serializing in JS, so nothing depends on byte-identical JSON between
 * Python and JS. Returns null (no selection) when the current value isn't among the options.
 */
export const funnelBreakdownSelectValue = (
    funnelStepBreakdown: FunnelsActorsQuery['funnelStepBreakdown'],
    options: BreakdownItem[]
): string | number | null => {
    if (funnelStepBreakdown === null || funnelStepBreakdown === undefined) {
        return BREAKDOWN_BASELINE_STRING_LABEL
    }
    const current =
        Array.isArray(funnelStepBreakdown) && funnelStepBreakdown.length === 1
            ? funnelStepBreakdown[0]
            : funnelStepBreakdown
    const match = options.find((option) => {
        const optionValue = parseFunnelBreakdownOptionValue(option.value)
        if (objectsEqual(optionValue, current)) {
            return true
        }
        // Tolerate numeric/string drift between result values and option values.
        return !Array.isArray(current) && !Array.isArray(optionValue) && String(optionValue) === String(current)
    })
    return match ? match.value : null
}

export const cleanedInsightActorsQueryOptions = (
    insightActorsQueryOptions: InsightActorsQueryOptionsResponse | null,
    query: InsightActorsQuery | FunnelsActorsQuery
): InsightActorsQueryOptionTuple[] => {
    const cleanedOptions: InsightActorsQueryOptionTuple[] = []
    for (const key of insightActorsQueryOptionsResponseKeys as InsightActorsQueryOptionKey[]) {
        const value = insightActorsQueryOptions?.[key]
        if (Array.isArray(value) && value.length > 0) {
            cleanedOptions.push([key, value] as InsightActorsQueryOptionTuple)
        }
    }

    const source = query?.source
    const seriesNames = isTrendsQuery(source) ? source.series.map((s: any) => s.custom_name) : []

    const transformed: InsightActorsQueryOptionTuple[] = []
    for (const option of cleanedOptions) {
        const [key, value] = option
        if (key === 'series') {
            transformed.push([
                'series',
                value.map((v, index) => ({
                    ...v,
                    label:
                        seriesNames[index] ??
                        getCoreFilterDefinition(v.label, TaxonomicFilterGroupType.Events)?.label ??
                        v.label,
                })),
            ])
            continue
        }
        transformed.push(option)
    }

    return transformed
}

export const personsModalTitle = (
    title: React.ReactNode | ((actorLabel: string) => React.ReactNode),
    actorLabel: Noun
): React.ReactNode => {
    if (typeof title === 'function') {
        return title(capitalizeFirstLetter(actorLabel.plural))
    }
    if (isOtherBreakdown(title)) {
        return 'Other'
    }
    return title
}

export const actorsSearchPlaceholder = (hasGroups: boolean, hasSessions: boolean): string =>
    hasGroups
        ? 'Search for groups by name or ID'
        : hasSessions
          ? 'Search for sessions by person email or name'
          : 'Search for persons by email, name, or ID'

export interface ActorsSummary {
    totalActorsCount: number
    hasGroups: boolean
    hasSessions: boolean
    /** Only a list of persons can become a static cohort. */
    canSaveAsCohort: boolean
}

export const actorsSummary = (actors: ActorType[], missingActorsCount: number): ActorsSummary => {
    const hasGroups = actors.some((actor) => isGroupType(actor))
    const hasSessions = actors.some((actor) => isSessionType(actor))
    return {
        totalActorsCount: missingActorsCount + actors.length,
        hasGroups,
        hasSessions,
        canSaveAsCohort: actors.length > 0 && !isGroupType(actors[0]) && !hasSessions,
    }
}

/** Creating an export requires editor access to the export resource. */
export const actorsExportDisabledReason = (): string | undefined =>
    getAccessControlDisabledReason(AccessControlResourceType.Export, AccessControlLevel.Editor) ?? undefined

export const actorIdentity = (actor: ActorType): { name: string; bestDistinctId?: string } => {
    if (isGroupType(actor)) {
        return { name: groupDisplayId(actor.group_key, actor.properties) }
    }
    if (isSessionType(actor)) {
        return { name: actor.person ? asDisplay(actor.person) : asDisplay(actor) }
    }
    return { name: asDisplay(actor), bestDistinctId: pickBestPersonDistinctId(actor.distinct_ids) }
}

export const actorRecordingList = (
    actor: ActorType,
    playerRecordingList: PersonsModalPlayerRecordingList,
    hasMoreToLoad: boolean
): SessionPlayerModalRecordingList | undefined => {
    const position = playerRecordingList.firstPositionByActorId[String(actor.id)]
    return position === undefined ? undefined : { entries: playerRecordingList.entries, position, hasMoreToLoad }
}

export const recordingListAt = (
    recordingList: SessionPlayerModalRecordingList | undefined,
    matchedRecordings: MatchedRecording[],
    index: number
): SessionPlayerModalRecordingList | undefined =>
    recordingList && {
        ...recordingList,
        position: recordingList.position + matchedRecordings.slice(0, index).filter((r) => r.session_id).length,
    }

/**
 * The properties timeline query for a person row. created_at is null for actors without a PostgreSQL Person record
 * (personless mode, merged, or deleted persons), where the timeline would 404, so those rows show static properties.
 */
export const actorPropertiesTimelineQuery = (
    actor: ActorType,
    propertiesTimelineQuery: InsightActorsQuery | null,
    personOnEventsQueryingEnabled: boolean | undefined
): InsightActorsQuery | undefined =>
    actor.type == 'person' && actor.created_at && personOnEventsQueryingEnabled
        ? (propertiesTimelineQuery ?? undefined)
        : undefined

export const actorsExportContext = (
    query: InsightActorsQuery | FunnelsActorsQuery | null,
    actorsQuery: ActorsQuery | null,
    originalUrl: string
): ExportContext =>
    query && actorsQuery
        ? {
              source: {
                  ...actorsQuery,
                  select: actorsQuery.select?.filter((c) => c !== 'matched_recordings'),
                  source: { ...actorsQuery.source, includeRecordings: false },
              },
          }
        : { path: originalUrl }

export type ActorsQuerySelectValue = string | number

export interface ActorsQuerySelect {
    key: string
    value: ActorsQuerySelectValue | null
    options: { label: string | JSX.Element; value: ActorsQuerySelectValue }[]
    onChange: (value: ActorsQuerySelectValue | null) => void
}

const asSelectValue = (value: unknown): ActorsQuerySelectValue | null =>
    typeof value === 'string' || typeof value === 'number' ? value : null

export const actorsQuerySelects = (
    insightActorsQueryOptions: InsightActorsQueryOptionsResponse | null,
    query: InsightActorsQuery | FunnelsActorsQuery,
    updateActorsQuery: (query: Partial<InsightActorsQuery> | Partial<FunnelsActorsQuery>) => void
): ActorsQuerySelect[] =>
    cleanedInsightActorsQueryOptions(insightActorsQueryOptions, query).flatMap(
        ([key, options]): ActorsQuerySelect[] => {
            if (query.kind === NodeKind.FunnelsActorsQuery) {
                // Funnel actor queries use their own field names (funnelStepBreakdown),
                // and Baseline maps to "no breakdown filter".
                if (key === 'breakdown' && options.length > 1) {
                    return [
                        {
                            key,
                            value: funnelBreakdownSelectValue(query.funnelStepBreakdown, options),
                            options,
                            onChange: (v) =>
                                updateActorsQuery({ funnelStepBreakdown: funnelStepBreakdownFromSelectValue(v) }),
                        },
                    ]
                }
                if (key === 'compare' && options.length > 1) {
                    return [
                        {
                            key,
                            value: query.compare ?? 'current',
                            options,
                            onChange: (v) => v && updateActorsQuery({ compare: v as FunnelsActorsQuery['compare'] }),
                        },
                    ]
                }
                // The step (and converted/dropped status) is fixed at click time.
                return []
            }
            if (key === 'breakdowns') {
                return options.map(({ values }, index) => ({
                    key: `${key}_${index}`,
                    value: Array.isArray(query.breakdown) ? (query.breakdown[index] ?? null) : null,
                    options: values,
                    onChange: (v) => {
                        if (!v) {
                            return
                        }
                        const breakdown = Array.isArray(query.breakdown) ? [...query.breakdown] : []
                        breakdown[index] = v.toString()
                        updateActorsQuery({ breakdown })
                    },
                }))
            }
            if (options.length <= 1) {
                return []
            }
            return [
                {
                    key,
                    value: asSelectValue(query[key as keyof InsightActorsQuery]),
                    options,
                    onChange: (v) => updateActorsQuery({ [key]: v }),
                },
            ]
        }
    )
