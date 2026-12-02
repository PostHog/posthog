import { MakeLogicType, connect, kea, path, selectors } from 'kea'

import { groupsAccessLogic } from 'lib/introductions/groupsAccessLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { MathSettingsValues, isCustomPercentileMath, isTrimmedMeanMath } from 'lib/utils/mathSettings'

import { groupsModel } from '~/models/groupsModel'
import type { Noun } from '~/models/groupsModel'
import { MathType } from '~/queries/schema/schema-general'
import {
    BaseMathType,
    CalendarHeatmapMathType,
    CountPerActorMathType,
    FunnelMathType,
    GroupMathType,
    HogQLMathType,
    PropertyMathType,
} from '~/types'
import type { GroupType, GroupTypeIndex } from '~/types'

export enum MathCategory {
    EventCount,
    SessionCount,
    ActorCount,
    EventCountPerActor,
    PropertyValue,
    HogQLExpression,
}

export interface MathDefinition {
    name: string
    /** Lowercase name variant for definitions where the full names is too verbose (e.g. insight summaries). */
    shortName: string
    description: string | JSX.Element
    category: MathCategory
}

export const FUNNEL_MATH_DEFINITIONS: Record<FunnelMathType, MathDefinition> = {
    [FunnelMathType.AnyMatch]: {
        name: 'Any events match',
        shortName: 'any event',
        description: <>Any event of this type that matches the filter will count towards the funnel</>,
        category: MathCategory.EventCount,
    },
    [FunnelMathType.FirstTimeForUser]: {
        // renamed on 2025-07-24, used to 'First time for user'
        name: 'First-ever occurrence',
        shortName: 'first event',
        description: (
            <>
                Finds the user's very first occurrence of this event type, then checks if it matches your filters. If
                the first-ever event doesn't match your filters, the user is excluded from the funnel.
                <br />
                <br />
                <i>
                    Example: If you're filtering for pageview events to posthog.com/about, but the user's first pageview
                    was to posthog.com, it will not match (even if they went to posthog.com/about later).
                </i>
            </>
        ),
        category: MathCategory.EventCount,
    },
    [FunnelMathType.FirstTimeForUserWithFilters]: {
        // renamed on 2025-07-24, used to 'First matching event for user'
        name: 'First occurrence matching filters',
        shortName: 'first matching event',
        description: (
            <>
                Finds the first time the user performed this event type that also matches your filters. Previous events
                that don't match are ignored.
                <br />
                <br />
                <i>
                    Example: If you're filtering for pageview events to posthog.com/about, and the user first viewed
                    posthog.com then later posthog.com/about, it will match the posthog.com/about pageview.
                </i>
            </>
        ),
        category: MathCategory.EventCount,
    },
}

export const CALENDAR_HEATMAP_MATH_DEFINITIONS: Record<CalendarHeatmapMathType, MathDefinition> = {
    [CalendarHeatmapMathType.TotalCount]: {
        name: 'Total count',
        shortName: 'count',
        description: (
            <>
                Total event count. Total number of times the event was performed by any user.
                <br />
                <br />
                <i>Example: If a user performs an event 3 times in the given period, it counts as 3.</i>
            </>
        ),
        category: MathCategory.EventCount,
    },
    [CalendarHeatmapMathType.UniqueUsers]: {
        name: 'Unique users',
        shortName: 'unique users',
        description: (
            <>
                Number of unique users who performed the event in the specified period.
                <br />
                <br />
                <i>
                    Example: If a single user performs an event 3 times in a given day/week/month, it counts only as 1.
                </i>
            </>
        ),
        category: MathCategory.ActorCount,
    },
}

export const BASE_MATH_DEFINITIONS: Record<BaseMathType, MathDefinition> = {
    [BaseMathType.TotalCount]: {
        name: 'Total count',
        shortName: 'count',
        description: (
            <>
                Total event count. Total number of times the event was performed by any user.
                <br />
                <br />
                <i>Example: If a user performs an event 3 times in the given period, it counts as 3.</i>
            </>
        ),
        category: MathCategory.EventCount,
    },
    [BaseMathType.UniqueUsers]: {
        name: 'Unique users',
        shortName: 'unique users',
        description: (
            <>
                Number of unique users who performed the event in the specified period.
                <br />
                <br />
                <i>
                    Example: If a single user performs an event 3 times in a given day/week/month, it counts only as 1.
                </i>
            </>
        ),
        category: MathCategory.ActorCount,
    },
    [BaseMathType.WeeklyActiveUsers]: {
        name: 'Weekly active users',
        shortName: 'WAUs',
        description: (
            <>
                <b>Users active in the past week (7 days).</b>
                <br />
                <br />
                This is a trailing count that aggregates distinct users in the past 7 days for each day in the time
                series.
                <br />
                <br />
                If the group by interval is a week or longer, this is the same as "Unique User" math.
            </>
        ),
        category: MathCategory.ActorCount,
    },
    [BaseMathType.MonthlyActiveUsers]: {
        name: 'Monthly active users',
        shortName: 'MAUs',
        description: (
            <>
                <b>Users active in the past month (30 days).</b>
                <br />
                <br />
                This is a trailing count that aggregates distinct users in the past 30 days for each day in the time
                series
                <br />
                <br />
                If the group by interval is a month or longer, this is the same as "Unique User" math.
            </>
        ),
        category: MathCategory.ActorCount,
    },
    [BaseMathType.UniqueSessions]: {
        name: 'Unique sessions',
        shortName: 'unique sessions',
        description: (
            <>
                Number of unique sessions where the event was performed in the specified period.
                <br />
                <br />
                <i>
                    Example: If a single user performs an event 3 times in two separate sessions, it counts as two
                    sessions.
                </i>
            </>
        ),
        category: MathCategory.SessionCount,
    },
    [BaseMathType.FirstTimeForUser]: {
        // renamed on 2025-07-24, used to 'First time for user'
        name: 'First-ever occurrence',
        shortName: 'first time',
        description: (
            <>
                Finds the user's very first occurrence of this event type, then checks if it matches your filters. If
                the first-ever event doesn't match your filters, the user is excluded.
                <br />
                <br />
                <i>
                    Example: If you're filtering for pageview events to posthog.com/about, but the user's first pageview
                    was to posthog.com, it will not match (even if they went to posthog.com/about later).
                </i>
            </>
        ),
        category: MathCategory.EventCount,
    },
    [BaseMathType.FirstMatchingEventForUser]: {
        // renamed on 2025-07-24, used to 'First matching event for user'
        name: 'First occurrence matching filters',
        shortName: 'first matching event',
        description: (
            <>
                Finds the first time the user performed this event type that also matches your filters. Previous events
                that don't match are ignored.
                <br />
                <br />
                <i>
                    Example: If you're filtering for pageview events to posthog.com/about, and the user first viewed
                    posthog.com then later posthog.com/about, it will match the posthog.com/about pageview.
                </i>
            </>
        ),
        category: MathCategory.EventCount,
    },
}

export const PROPERTY_MATH_DEFINITIONS: Record<PropertyMathType, MathDefinition> = {
    [PropertyMathType.Average]: {
        name: 'Average',
        shortName: 'average',
        description: (
            <>
                Average of a property value within an event or action.
                <br />
                <br />
                For example 3 events captured with property <code>amount</code> equal to 10, 12 and 20, result in 14.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.Sum]: {
        name: 'Sum',
        shortName: 'sum',
        description: (
            <>
                Sum of property values within an event or action.
                <br />
                <br />
                For example 3 events captured with property <code>amount</code> equal to 10, 12 and 20, result in 42.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.Minimum]: {
        name: 'Minimum',
        shortName: 'minimum',
        description: (
            <>
                Event property minimum.
                <br />
                <br />
                For example 3 events captured with property <code>amount</code> equal to 10, 12 and 20, result in 10.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.Maximum]: {
        name: 'Maximum',
        shortName: 'maximum',
        description: (
            <>
                Event property maximum.
                <br />
                <br />
                For example 3 events captured with property <code>amount</code> equal to 10, 12 and 20, result in 20.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.Median]: {
        name: 'Median',
        shortName: 'median',
        description: (
            <>
                Event property median (50th percentile).
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 150.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.P75]: {
        name: '75th percentile',
        shortName: '75th percentile',
        description: (
            <>
                Event property 75th percentile.
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 175.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.P90]: {
        name: '90th percentile',
        shortName: '90th percentile',
        description: (
            <>
                Event property 90th percentile.
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 190.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.P95]: {
        name: '95th percentile',
        shortName: '95th percentile',
        description: (
            <>
                Event property 95th percentile.
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 195.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.P99]: {
        name: '99th percentile',
        shortName: '99th percentile',
        description: (
            <>
                Event property 99th percentile.
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 199.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.CustomPercentile]: {
        name: 'Custom percentile',
        shortName: 'custom percentile',
        description: (
            <>
                Event property at a percentile you choose, from 0 to 100.
                <br />
                <br />
                For example 100 events captured with property <code>amount</code> equal to 101..200, result in 180 at
                the 80th percentile.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
    [PropertyMathType.TrimmedMean]: {
        name: 'Trimmed mean',
        shortName: 'trimmed mean',
        description: (
            <>
                Event property average, after dropping the values below and above the percentiles you choose.
                <br />
                <br />
                For example 10 events captured with property <code>amount</code> equal to 1, 2, 2, 3, 3, 3, 4, 4, 5 and
                200, result in 3.25 when keeping the 10th to 90th percentile, instead of an average of 22.7.
            </>
        ),
        category: MathCategory.PropertyValue,
    },
}

export const HOGQL_MATH_DEFINITIONS: Record<HogQLMathType, MathDefinition> = {
    [HogQLMathType.HogQL]: {
        name: 'SQL expression',
        shortName: 'SQL expression',
        description: <>Aggregate with a custom SQL expression.</>,
        category: MathCategory.HogQLExpression,
    },
}

export const COUNT_PER_ACTOR_MATH_DEFINITIONS: Record<CountPerActorMathType, MathDefinition> = {
    [CountPerActorMathType.Average]: {
        name: 'Average',
        shortName: 'average',
        description: <>Event count per actor average.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.Minimum]: {
        name: 'Minimum',
        shortName: 'minimum',
        description: <>Event count per actor minimum.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.Maximum]: {
        name: 'Maximum',
        shortName: 'maximum',
        description: <>Event count per actor maximum.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.Median]: {
        name: 'Median',
        shortName: 'median',
        description: <>Event count per actor 50th percentile.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.P75]: {
        name: '75th percentile',
        shortName: '75th percentile',
        description: <>Event count per actor 75th percentile.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.P90]: {
        name: '90th percentile',
        shortName: '90th percentile',
        description: <>Event count per actor 90th percentile.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.P95]: {
        name: '95th percentile',
        shortName: '95th percentile',
        description: <>Event count per actor 95th percentile.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.P99]: {
        name: '99th percentile',
        shortName: '99th percentile',
        description: <>Event count per actor 99th percentile.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.CustomPercentile]: {
        name: 'Custom percentile',
        shortName: 'custom percentile',
        description: <>Event count per actor at a percentile you choose, from 0 to 100.</>,
        category: MathCategory.EventCountPerActor,
    },
    [CountPerActorMathType.TrimmedMean]: {
        name: 'Trimmed mean',
        shortName: 'trimmed mean',
        description: (
            <>Event count per actor average, after dropping the actors below and above the percentiles you choose.</>
        ),
        category: MathCategory.EventCountPerActor,
    },
}

/** The percentile a custom percentile series starts at, before the user enters their own. */
export const DEFAULT_CUSTOM_PERCENTILE = 80

/** The percentile range a trimmed mean series starts with, before the user enters their own. */
export const DEFAULT_TRIM_LOWER_PERCENTILE = 5
export const DEFAULT_TRIM_UPPER_PERCENTILE = 95

/** The settings a series needs once `math` is picked: its current values, or the defaults when it has none.
 * Math types that don't use a setting get undefined for it, so switching away clears it. */
export function mathSettingsForSelection(math: string | undefined, current: MathSettingsValues): MathSettingsValues {
    const isTrimmedMean = isTrimmedMeanMath(math)
    return {
        math_percentile: isCustomPercentileMath(math)
            ? (current.math_percentile ?? DEFAULT_CUSTOM_PERCENTILE)
            : undefined,
        math_trim_lower_percentile: isTrimmedMean
            ? (current.math_trim_lower_percentile ?? DEFAULT_TRIM_LOWER_PERCENTILE)
            : undefined,
        math_trim_upper_percentile: isTrimmedMean
            ? (current.math_trim_upper_percentile ?? DEFAULT_TRIM_UPPER_PERCENTILE)
            : undefined,
    }
}

/** Deserialize a math selector value.
 *
 * Example: 'avg::1' is parsed into { math: 'avg', math_group_type_index: 1 } */
export function mathTypeToApiValues(mathType: string): {
    math: string
    math_group_type_index?: number
} {
    const [math, mathGroupTypeIndexRaw] = mathType.split('::')
    const mathGroupTypeIndex = mathGroupTypeIndexRaw !== undefined ? parseInt(mathGroupTypeIndexRaw) : NaN
    return !isNaN(mathGroupTypeIndex) ? { math, math_group_type_index: mathGroupTypeIndex } : { math }
}
/** Math types that are scoped to a group type and carry a `::<group_type_index>` suffix. */
const GROUP_INDEXED_MATH_TYPES = new Set<string>([
    GroupMathType.UniqueGroup,
    GroupMathType.FirstTimeForGroup,
    GroupMathType.FirstMatchingEventForGroup,
])

/** Serialize a math selector value. Inverse of mathTypeToApiValues. */
export function apiValueToMathType(math: string | undefined, groupTypeIndex: number | null | undefined): MathType {
    const assembledMath = math || BaseMathType.TotalCount
    if (math !== undefined && GROUP_INDEXED_MATH_TYPES.has(math)) {
        return `${assembledMath}::${groupTypeIndex}` as MathType
    }
    return assembledMath as MathType
}

/** Builds one MathDefinition per group type in the project, keyed by `<math>::<group_type_index>`. */
function groupMathDefinitionsByType(
    math: GroupMathType,
    groupTypes: Map<GroupTypeIndex, GroupType>,
    aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun,
    describe: (label: Noun) => Pick<MathDefinition, 'name' | 'shortName' | 'description'>
): Partial<Record<string, MathDefinition>> {
    return Object.fromEntries(
        Array.from(groupTypes.values()).map((groupType) => {
            const label = aggregationLabel(groupType.group_type_index)
            return [
                apiValueToMathType(math, groupType.group_type_index),
                { ...describe(label), category: MathCategory.ActorCount } as MathDefinition,
            ]
        })
    )
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface mathsLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    canStartUsingGroups: boolean // groupsAccessLogic
    needsUpgradeForGroups: boolean // groupsAccessLogic
    aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun // groupsModel
    groupTypes: Map<GroupTypeIndex, GroupType> // groupsModel
    calendarHeatmapMathDefinitions: Partial<Record<string, MathDefinition>>
    firstMatchingEventForGroupMathDefinitions: Partial<Record<string, MathDefinition>>
    firstTimeForGroupMathDefinitions: Partial<Record<string, MathDefinition>>
    funnelMathDefinitions: Partial<Record<string, MathDefinition>>
    groupsMathDefinitions: Partial<Record<string, MathDefinition>>
    mathDefinitions: Partial<Record<string, MathDefinition>>
    staticActorsOnlyMathDefinitions: Partial<Record<string, MathDefinition>>
    staticMathDefinitions: Partial<Record<string, MathDefinition>>
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface mathsLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        mathDefinitions: (
            groupsMathDefinitions: Partial<Record<string, MathDefinition>>,
            firstTimeForGroupMathDefinitions: Partial<Record<string, MathDefinition>>,
            firstMatchingEventForGroupMathDefinitions: Partial<Record<string, MathDefinition>>
        ) => Partial<Record<string, MathDefinition>>
        staticActorsOnlyMathDefinitions: (
            staticMathDefinitions: Partial<Record<string, MathDefinition>>
        ) => Partial<Record<string, MathDefinition>>
        groupsMathDefinitions: (
            groupTypes: Map<GroupTypeIndex, GroupType>,
            aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun // groupsModel
        ) => Partial<Record<string, MathDefinition>>
        firstTimeForGroupMathDefinitions: (
            groupTypes: Map<GroupTypeIndex, GroupType>,
            aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun // groupsModel
        ) => Partial<Record<string, MathDefinition>>
        firstMatchingEventForGroupMathDefinitions: (
            groupTypes: Map<GroupTypeIndex, GroupType>,
            aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun // groupsModel
        ) => Partial<Record<string, MathDefinition>>
    }
}

export type mathsLogicType = MakeLogicType<mathsLogicValues, {}, Record<string, any>, mathsLogicMeta>

export const mathsLogic = kea<mathsLogicType>([
    path(['scenes', 'trends', 'mathsLogic']),
    connect(() => ({
        values: [
            groupsModel,
            ['groupTypes', 'aggregationLabel'],
            groupsAccessLogic,
            ['needsUpgradeForGroups', 'canStartUsingGroups'],
            featureFlagLogic,
            ['featureFlags'],
        ],
    })),
    selectors({
        mathDefinitions: [
            (s) => [
                s.groupsMathDefinitions,
                s.firstTimeForGroupMathDefinitions,
                s.firstMatchingEventForGroupMathDefinitions,
            ],
            (
                groupsMathDefinitions: Partial<Record<string, MathDefinition>>,
                firstTimeForGroupMathDefinitions: Partial<Record<string, MathDefinition>>,
                firstMatchingEventForGroupMathDefinitions: Partial<Record<string, MathDefinition>>
            ): Partial<Record<string, MathDefinition>> => {
                const allMathDefinitions: Partial<Record<string, MathDefinition>> = {
                    ...BASE_MATH_DEFINITIONS,
                    ...groupsMathDefinitions,
                    ...firstTimeForGroupMathDefinitions,
                    ...firstMatchingEventForGroupMathDefinitions,
                    ...PROPERTY_MATH_DEFINITIONS,
                    ...COUNT_PER_ACTOR_MATH_DEFINITIONS,
                    ...HOGQL_MATH_DEFINITIONS,
                }
                return allMathDefinitions
            },
        ],
        calendarHeatmapMathDefinitions: [
            () => [],
            (): Partial<Record<string, MathDefinition>> =>
                Object.fromEntries(Object.entries(CALENDAR_HEATMAP_MATH_DEFINITIONS)),
        ],
        funnelMathDefinitions: [
            () => [],
            (): Partial<Record<string, MathDefinition>> => {
                const funnelMathDefinitions: Partial<Record<string, MathDefinition>> = {
                    ...FUNNEL_MATH_DEFINITIONS,
                }
                return funnelMathDefinitions
            },
        ],
        // Static means the options do not have nested selectors (like math function)
        staticMathDefinitions: [() => [], (): Partial<Record<string, MathDefinition>> => BASE_MATH_DEFINITIONS],
        staticActorsOnlyMathDefinitions: [
            (s) => [s.staticMathDefinitions],
            (
                staticMathDefinitions: Partial<Record<string, MathDefinition>>
            ): Partial<Record<string, MathDefinition>> => {
                return Object.fromEntries(
                    Object.entries(staticMathDefinitions).filter(
                        ([, mathDefinition]) => mathDefinition?.category === MathCategory.ActorCount
                    )
                )
            },
        ],
        // Definitions based on group types present in the project
        groupsMathDefinitions: [
            (s) => [s.groupTypes, s.aggregationLabel],
            (
                groupTypes: Map<GroupTypeIndex, GroupType>,
                aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun
            ): Partial<Record<string, MathDefinition>> =>
                groupMathDefinitionsByType(GroupMathType.UniqueGroup, groupTypes, aggregationLabel, (label) => ({
                    name: label.plural,
                    shortName: label.plural,
                    description: (
                        <>
                            Number of unique {label.plural} who performed the event in the specified period.
                            <br />
                            <br />
                            <i>
                                Example: If 7 users in a single ${label.singular} perform an event 9 times in the given
                                period, it counts only as 1.
                            </i>
                        </>
                    ),
                })),
        ],
        firstTimeForGroupMathDefinitions: [
            (s) => [s.groupTypes, s.aggregationLabel],
            (
                groupTypes: Map<GroupTypeIndex, GroupType>,
                aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun
            ): Partial<Record<string, MathDefinition>> =>
                groupMathDefinitionsByType(GroupMathType.FirstTimeForGroup, groupTypes, aggregationLabel, (label) => ({
                    name: `First-ever occurrence for ${label.plural}`,
                    shortName: `first time for ${label.plural}`,
                    description: (
                        <>
                            Finds the {label.singular}'s very first occurrence of this event type, then checks if it
                            matches your filters. If the first-ever event doesn't match your filters, the{' '}
                            {label.singular} is excluded.
                        </>
                    ),
                })),
        ],
        firstMatchingEventForGroupMathDefinitions: [
            (s) => [s.groupTypes, s.aggregationLabel],
            (
                groupTypes: Map<GroupTypeIndex, GroupType>,
                aggregationLabel: (groupTypeIndex: number | null | undefined, deferToUserWording?: boolean) => Noun
            ): Partial<Record<string, MathDefinition>> =>
                groupMathDefinitionsByType(
                    GroupMathType.FirstMatchingEventForGroup,
                    groupTypes,
                    aggregationLabel,
                    (label) => ({
                        name: `First occurrence matching filters for ${label.plural}`,
                        shortName: `first matching event for ${label.plural}`,
                        description: (
                            <>
                                Finds the first time the {label.singular} performed this event type that also matches
                                your filters. Previous events that don't match are ignored.
                            </>
                        ),
                    })
                ),
        ],
    }),
])
