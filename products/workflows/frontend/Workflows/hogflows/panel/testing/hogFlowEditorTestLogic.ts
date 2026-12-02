import { deepEqual as equal } from 'fast-equals'
import {
    MakeLogicType,
    actions,
    afterMount,
    connect,
    isBreakpoint,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
} from 'kea'
import { forms } from 'kea-forms'
import type { DeepPartial, DeepPartialMap, FieldName, ValidationErrorType } from 'kea-forms'
import { loaders } from 'kea-loaders'
import { subscriptions } from 'kea-subscriptions'
import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import { ApiConfig } from 'lib/api'
import { apiMutator } from 'lib/api-orval-mutator'
import { dayjs } from 'lib/dayjs'
import { groupsAccessLogic } from 'lib/introductions/groupsAccessLogic'
import { escapePropertyAsHogQLIdentifier, hogql } from 'lib/utils/hogql'
import { FEATURE_FLAG_CALLED_EVENT } from 'scenes/feature-flags/flagEvaluationsTable'
import {
    FLAG_CALLS_NOT_LOADABLE,
    exampleFlagCall,
    matchesOnlyFlagCallsOutsideEvents,
} from 'scenes/hog-functions/filters/flagCallsMatching'
import { performWideEventsQueryInTwoPhases } from 'scenes/hog-functions/sampleEventsQuery'
import { teamLogic } from 'scenes/teamLogic'

import { groupsModel } from '~/models/groupsModel'
import { EventsQuery, NodeKind } from '~/queries/schema/schema-general'
import {
    AnyPropertyFilter,
    CyclotronJobInvocationGlobals,
    FilterLogicalOperator,
    GroupType,
    GroupTypeIndex,
    PropertyFilterType,
    PropertyGroupFilter,
    PropertyGroupFilterValue,
    TeamPublicType,
    TeamType,
} from '~/types'

import * as workflowsApi from 'products/workflows/frontend/generated/api'

import { WorkflowLogicProps, workflowLogic } from '../../../workflowLogic'
import type { TriggerAction } from '../../../workflowLogic'
import { hogFlowEditorLogic } from '../../hogFlowEditorLogic'
import type { HogFlowEditorMode } from '../../hogFlowEditorLogic'
import { isSlackMessageTriggerConfig } from '../../registry/triggers/slackTriggerFilters'
import { HogflowTestResult } from '../../steps/types'
import { createExampleEvent, createExampleEventForTrigger } from '../../testEventFactory'
import type { HogFlow } from '../../types'
import { parseTestVariables, testGlobalsError, testVariablesError, withoutUnchangedOverrides } from './testVariables'

// Time range constants for event search
const STANDARD_SEARCH_DAYS = 7
const EXTENDED_SEARCH_DAYS = 30
const STANDARD_SEARCH_RANGE = `-${STANDARD_SEARCH_DAYS}d`
const EXTENDED_SEARCH_RANGE = `-${EXTENDED_SEARCH_DAYS}d`

export interface HogflowTestInvocation {
    globals: string
    mock_async_functions: boolean
    variables?: string
}

// HogQL tuple columns appended to the events query so we can resolve each group type's
// key + properties for the sample, mirroring real execution which resolves them from $groups.
export const groupSelectColumns = (groupTypes: Map<GroupTypeIndex, GroupType>): string[] => {
    const columns: string[] = []
    groupTypes.forEach((groupType) => {
        const name = escapePropertyAsHogQLIdentifier(groupType.group_type)
        columns.push(`tuple(${name}.created_at, ${name}.index, ${name}.key, ${name}.properties, ${name}.updated_at)`)
    })
    return columns
}

// Parse the group tuples appended by groupSelectColumns (offsets start after event + person).
export const parseGroupsFromResult = (
    result: any[],
    groupTypes: Map<GroupTypeIndex, GroupType>
): NonNullable<CyclotronJobInvocationGlobals['groups']> => {
    const groups: NonNullable<CyclotronJobInvocationGlobals['groups']> = {}
    // Use a positional counter, not the Map key: groupSelectColumns appends columns in iteration
    // order, so column n sits at result[2 + n] regardless of each type's group_type_index.
    let position = 0
    groupTypes.forEach((groupType) => {
        const tuple = result?.[2 + position++]
        if (tuple && Array.isArray(tuple) && tuple[2]) {
            let properties = {}
            try {
                properties = JSON.parse(tuple[3])
            } catch {
                // Ignore malformed properties
            }
            groups[groupType.group_type] = {
                type: groupType.group_type,
                index: tuple[1],
                id: tuple[2],
                url: `${window.location.origin}/groups/${tuple[1]}/${encodeURIComponent(tuple[2])}`,
                properties,
            }
        }
    })
    return groups
}

const NON_EVENT_TRIGGER_TYPES: TriggerAction['config']['type'][] = ['schedule', 'manual', 'batch']

export const createGlobalsFromResponse = (
    event: any,
    person: any,
    teamId: number,
    workflowName?: string | null,
    groups: CyclotronJobInvocationGlobals['groups'] = {}
): CyclotronJobInvocationGlobals => {
    const projectUrl = `${window.location.origin}/project/${teamId}`
    // The events query's `person` column names the id `uuid`, and holds only `distinct_id` for an event with no person.
    const personId = person?.uuid ?? person?.id
    return {
        event: {
            uuid: event.uuid,
            distinct_id: event.distinct_id,
            timestamp: event.timestamp,
            elements_chain: event.elements_chain || '',
            url:
                event.url ||
                `${projectUrl}/events/${encodeURIComponent(event.uuid)}/${encodeURIComponent(event.timestamp)}`,
            event: event.event,
            properties: event.properties,
        },
        person: personId
            ? {
                  id: personId,
                  properties: person.properties,
                  name: person.name || 'Unknown person',
                  url: `${window.location.origin}/person/${personId}`,
              }
            : undefined,
        groups,
        project: {
            id: teamId,
            name: 'Default project',
            url: projectUrl,
        },
        source: {
            name: workflowName ?? 'Unnamed',
            url: window.location.href.split('#')[0],
        },
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowEditorTestLogicValues {
    groupsEnabled: boolean // groupsAccessLogic
    groupTypes: Map<GroupTypeIndex, GroupType> // groupsModel
    mode: HogFlowEditorMode // hogFlowEditorLogic
    selectedNodeId: string | null // hogFlowEditorLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    triggerAction: TriggerAction | null // workflowLogic
    workflow: HogFlow // workflowLogic
    workflowSanitized: HogFlow // workflowLogic
    accumulatedVariables: Record<string, any>
    canTryExtendedSearch: boolean
    eventPanelOpen: string[]
    eventSelectorOpen: boolean
    fetchCancelled: boolean
    groupTypesForTest: Map<GroupTypeIndex, GroupType>
    isTestInvocationSubmitting: boolean
    isTestInvocationValid: boolean
    lastSearchedEventName: string | null
    matchingFilters: PropertyGroupFilter
    nextActionId: string | null
    noMatchingEvents: boolean
    sampleGlobals: CyclotronJobInvocationGlobals | null
    sampleGlobalsError: string | null
    sampleGlobalsLoading: boolean
    sampleGlobalsStale: boolean
    shouldFilterTestAccounts: boolean
    shouldLoadSampleGlobals: boolean
    showTestEvent: boolean
    showTestInvocationErrors: boolean
    testInvocation: HogflowTestInvocation
    testInvocationAllErrors: Record<string, any>
    testInvocationChanged: boolean
    testInvocationErrors: DeepPartialMap<HogflowTestInvocation, ValidationErrorType>
    testInvocationHasErrors: boolean
    testInvocationManualErrors: Record<string, any>
    testInvocationTouched: boolean
    testInvocationTouches: Record<string, boolean>
    testInvocationValidationErrors: DeepPartialMap<HogflowTestInvocation, ValidationErrorType>
    testResult: HogflowTestResult | null
    testResultMode: 'diff' | 'raw'
    triggerMatchesOnlyFlagCallsOutsideEvents: boolean
    workflowVariableDefaults: Record<string, any>
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowEditorTestLogicActions {
    setSelectedNodeId: (selectedNodeId: string | null) => {
        selectedNodeId: string | null
    } // hogFlowEditorLogic
    cancelSampleGlobalsLoading: () => {
        value: true
    }
    loadSampleEventByName: (payload: { eventName: string; extendedSearch?: boolean }) => {
        eventName: string
        extendedSearch: boolean | undefined
    }
    loadSampleEventByNameFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSampleEventByNameSuccess: (
        sampleGlobals: CyclotronJobInvocationGlobals | null,
        payload?: {
            eventName: string
            extendedSearch: boolean | undefined
        }
    ) => {
        sampleGlobals: CyclotronJobInvocationGlobals | null
        payload?: {
            eventName: string
            extendedSearch: boolean | undefined
        }
    }
    loadSampleGlobals: (payload?: { eventId?: string; extendedSearch?: boolean }) => {
        eventId: string | undefined
        extendedSearch: boolean | undefined
    }
    loadSampleGlobalsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSampleGlobalsSuccess: (
        sampleGlobals: CyclotronJobInvocationGlobals | null,
        payload?: {
            eventId: string | undefined
            extendedSearch: boolean | undefined
        }
    ) => {
        sampleGlobals: CyclotronJobInvocationGlobals | null
        payload?: {
            eventId: string | undefined
            extendedSearch: boolean | undefined
        }
    }
    markSampleGlobalsStale: () => {
        value: true
    }
    receiveExampleGlobals: (globals: object | null) => {
        globals: object | null
    }
    reloadSampleGlobalsOrDefer: () => {
        value: true
    }
    resetAccumulatedVariables: () => {
        value: true
    }
    resetTestInvocation: (values?: HogflowTestInvocation) => {
        values?: HogflowTestInvocation
    }
    setCanTryExtendedSearch: (canTryExtendedSearch: boolean) => {
        canTryExtendedSearch: boolean
    }
    setEventPanelOpen: (eventPanelOpen: string[]) => {
        eventPanelOpen: string[]
    }
    setEventSelectorOpen: (eventSelectorOpen: boolean) => {
        eventSelectorOpen: boolean
    }
    setLastSearchedEventName: (eventName: string | null) => {
        eventName: string | null
    }
    setNextActionId: (nextActionId: string | null) => {
        nextActionId: string | null
    }
    setNoMatchingEvents: (noMatchingEvents: boolean) => {
        noMatchingEvents: boolean
    }
    setSampleGlobals: (globals?: string | null) => {
        globals: string | null | undefined
    }
    setSampleGlobalsError: (error: string | null) => {
        error: string | null
    }
    setTestInvocationManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setTestInvocationValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setTestInvocationValues: (values: DeepPartial<HogflowTestInvocation>) => {
        values: DeepPartial<HogflowTestInvocation>
    }
    setTestResult: (testResult: HogflowTestResult | null) => {
        testResult: HogflowTestResult | null
    }
    setTestResultMode: (mode: 'diff' | 'raw') => {
        mode: 'diff' | 'raw'
    }
    submitTestInvocation: () => {
        value: boolean
    }
    submitTestInvocationFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitTestInvocationRequest: (testInvocation: HogflowTestInvocation) => {
        testInvocation: HogflowTestInvocation
    }
    submitTestInvocationSuccess: (testInvocation: HogflowTestInvocation) => {
        testInvocation: HogflowTestInvocation
    }
    touchTestInvocationField: (key: string) => {
        key: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowEditorTestLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        triggerMatchesOnlyFlagCallsOutsideEvents: (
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
                | null,
            currentTeam: TeamPublicType | TeamType | null
        ) => boolean
        shouldLoadSampleGlobals: (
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
        showTestEvent: (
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
        groupTypesForTest: (
            groupsEnabled: boolean,
            groupTypes: Map<GroupTypeIndex, GroupType>
        ) => Map<GroupTypeIndex, GroupType>
        shouldFilterTestAccounts: (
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
        matchingFilters: (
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
        ) => PropertyGroupFilter
        workflowVariableDefaults: (workflow: HogFlow) => Record<string, any>
    }
}

export type hogFlowEditorTestLogicType = MakeLogicType<
    hogFlowEditorTestLogicValues,
    hogFlowEditorTestLogicActions,
    WorkflowLogicProps,
    hogFlowEditorTestLogicMeta
>

export const hogFlowEditorTestLogic = kea<hogFlowEditorTestLogicType>([
    path((key) => ['products', 'workflows', 'frontend', 'Workflows', 'hogflows', 'actions', 'workflowTestLogic', key]),
    props({} as WorkflowLogicProps),
    key((props) => `${props.id}`),
    connect((props: WorkflowLogicProps) => ({
        values: [
            workflowLogic(props),
            ['workflow', 'workflowSanitized', 'triggerAction'],
            hogFlowEditorLogic,
            ['selectedNodeId', 'mode'],
            groupsModel,
            ['groupTypes'],
            groupsAccessLogic,
            ['groupsEnabled'],
            teamLogic,
            ['currentTeam'],
        ],
        actions: [hogFlowEditorLogic, ['setSelectedNodeId']],
    })),
    actions({
        setTestResult: (testResult: HogflowTestResult | null) => ({ testResult }),
        reloadSampleGlobalsOrDefer: true,
        markSampleGlobalsStale: true,
        setTestResultMode: (mode: 'raw' | 'diff') => ({ mode }),
        loadSampleGlobals: (payload?: { eventId?: string; extendedSearch?: boolean }) => ({
            eventId: payload?.eventId,
            extendedSearch: payload?.extendedSearch,
        }),
        loadSampleEventByName: (payload: { eventName: string; extendedSearch?: boolean }) => ({
            eventName: payload.eventName,
            extendedSearch: payload.extendedSearch,
        }),
        setSampleGlobals: (globals?: string | null) => ({ globals }),
        setSampleGlobalsError: (error: string | null) => ({ error }),
        setNoMatchingEvents: (noMatchingEvents: boolean) => ({ noMatchingEvents }),
        setCanTryExtendedSearch: (canTryExtendedSearch: boolean) => ({ canTryExtendedSearch }),
        cancelSampleGlobalsLoading: true,
        receiveExampleGlobals: (globals: object | null) => ({ globals }),
        setNextActionId: (nextActionId: string | null) => ({ nextActionId }),
        setEventPanelOpen: (eventPanelOpen: string[]) => ({ eventPanelOpen }),
        setEventSelectorOpen: (eventSelectorOpen: boolean) => ({ eventSelectorOpen }),
        setLastSearchedEventName: (eventName: string | null) => ({ eventName }),
        resetAccumulatedVariables: true,
    }),
    reducers({
        testResult: [
            null as HogflowTestResult | null,
            {
                setTestResult: (_, { testResult }) => testResult,
            },
        ],
        testResultMode: [
            'raw' as 'raw' | 'diff',
            {
                setTestResultMode: (_, { mode }) => mode,
            },
        ],
        sampleGlobalsStale: [
            false,
            {
                markSampleGlobalsStale: () => true,
                loadSampleGlobals: () => false,
            },
        ],
        sampleGlobalsError: [
            null as string | null,
            {
                loadSampleGlobals: () => null,
                setSampleGlobalsError: (_, { error }) => error,
            },
        ],
        noMatchingEvents: [
            false as boolean,
            {
                loadSampleGlobals: () => false,
                setNoMatchingEvents: (_, { noMatchingEvents }) => noMatchingEvents,
            },
        ],
        canTryExtendedSearch: [
            false as boolean,
            {
                loadSampleGlobals: () => false,
                setCanTryExtendedSearch: (_, { canTryExtendedSearch }) => canTryExtendedSearch,
            },
        ],
        fetchCancelled: [
            false as boolean,
            {
                loadSampleGlobals: () => false,
                cancelSampleGlobalsLoading: () => true,
            },
        ],
        nextActionId: [
            null as string | null,
            {
                setNextActionId: (_, { nextActionId }) => nextActionId,
            },
        ],
        sampleGlobals: [
            null as CyclotronJobInvocationGlobals | null,
            {
                setSampleGlobals: (previousGlobals, { globals }) => {
                    try {
                        return globals ? JSON.parse(globals) : previousGlobals
                    } catch {
                        return previousGlobals
                    }
                },
            },
        ],
        eventPanelOpen: [
            ['event'] as string[],
            {
                setEventPanelOpen: (_, { eventPanelOpen }) => eventPanelOpen,
            },
        ],
        eventSelectorOpen: [
            false as boolean,
            {
                setEventSelectorOpen: (_, { eventSelectorOpen }) => eventSelectorOpen,
                loadSampleEventByNameSuccess: () => false, // Close selector after loading
            },
        ],
        lastSearchedEventName: [
            null as string | null,
            {
                setLastSearchedEventName: (_, { eventName }) => eventName,
                loadSampleEventByName: (_, { eventName }) => eventName, // Store the event name when searching
            },
        ],
        // Track variables accumulated from previous step tests
        accumulatedVariables: [
            {} as Record<string, any>,
            {
                setTestResult: (state, { testResult }) =>
                    testResult?.variables ? { ...state, ...testResult.variables } : state,
                resetAccumulatedVariables: () => ({}),
                // Reset when loading fresh sample globals (starting a new test session)
                loadSampleGlobals: () => ({}),
                loadSampleEventByName: () => ({}),
            },
        ],
    }),

    loaders(({ actions, values }) => ({
        sampleGlobals: [
            null as CyclotronJobInvocationGlobals | null,
            {
                loadSampleGlobals: async ({ extendedSearch }, breakpoint) => {
                    if (!values.shouldLoadSampleGlobals) {
                        return null
                    }
                    // Editing a filter changes these on every keystroke. Waiting here collapses a
                    // burst into one query and drops any earlier load still in flight, so the event
                    // shown is the one the current filters asked for.
                    await breakpoint(300)

                    try {
                        // Use extended or standard search range
                        const timeRange = extendedSearch ? EXTENDED_SEARCH_RANGE : STANDARD_SEARCH_RANGE

                        // Fetch multiple events so we can cycle through them
                        const query: EventsQuery = {
                            kind: NodeKind.EventsQuery,
                            fixedProperties: [values.matchingFilters],
                            filterTestAccounts: values.shouldFilterTestAccounts,
                            select: ['*', 'person', ...groupSelectColumns(values.groupTypesForTest)],
                            after: timeRange,
                            limit: 10,
                            orderBy: ['timestamp DESC'],
                            modifiers: {
                                // NOTE: We always want to show events with the person properties at the time the event was created as that is what the function will see
                                personsOnEventsMode: 'person_id_no_override_properties_on_events',
                            },
                        }

                        const response = await performWideEventsQueryInTwoPhases(query)
                        // The wait above only collapses calls still queued. A response that lands after a
                        // newer load started must not overwrite that load's result.
                        breakpoint()

                        if (!response?.results?.[0]) {
                            // No matching events found
                            const flagCallsNotLoadable = values.triggerMatchesOnlyFlagCallsOutsideEvents
                            const triggerFilters =
                                values.triggerAction?.config.type === 'event' ? values.triggerAction.config.filters : {}
                            const pageviewGlobals = createExampleEvent(values.workflow.team_id, values.workflow.name)
                            // A test run applies the trigger filters, so a flag call trigger needs a flag call example.
                            const exampleGlobals = flagCallsNotLoadable
                                ? exampleFlagCall(pageviewGlobals, triggerFilters ?? {})
                                : pageviewGlobals
                            actions.setNoMatchingEvents(true)

                            if (flagCallsNotLoadable) {
                                // A longer search cannot find a flag call that the events table does not hold.
                                actions.setSampleGlobalsError(
                                    `${FLAG_CALLS_NOT_LOADABLE} Using an example ${FEATURE_FLAG_CALLED_EVENT} event instead.`
                                )
                                actions.setCanTryExtendedSearch(false)
                            } else if (extendedSearch) {
                                // Extended search also failed
                                actions.setSampleGlobalsError(
                                    `No events match these filters in the last ${EXTENDED_SEARCH_DAYS} days. Using an example $pageview event instead.`
                                )
                                actions.setCanTryExtendedSearch(false)
                            } else {
                                // First search failed, allow extended search
                                actions.setSampleGlobalsError(
                                    `No events match these filters in the last ${STANDARD_SEARCH_DAYS} days. Using an example $pageview event instead.`
                                )
                                actions.setCanTryExtendedSearch(true)
                            }

                            return exampleGlobals
                        }

                        // Found matching events
                        actions.setNoMatchingEvents(false)
                        actions.setCanTryExtendedSearch(false)

                        // Pick a different event than the current one if possible
                        let resultIndex = 0
                        if (values.sampleGlobals?.event?.uuid && response.results.length > 1) {
                            // Find the index of the current event
                            const currentIndex = response.results.findIndex(
                                (result) => result[0].uuid === values.sampleGlobals?.event?.uuid
                            )
                            // Pick the next event in the list, cycling back to the start if needed
                            if (currentIndex !== -1) {
                                resultIndex = (currentIndex + 1) % response.results.length
                            }
                        }

                        const event = response.results[resultIndex][0]
                        const person = response.results[resultIndex][1]
                        const groups = parseGroupsFromResult(response.results[resultIndex], values.groupTypesForTest)

                        return createGlobalsFromResponse(
                            event,
                            person,
                            values.workflow.team_id,
                            values.workflow.name,
                            groups
                        )
                    } catch (e: any) {
                        // A superseded load must not resolve at all, whether it was cancelled or it
                        // failed. Either way, returning here would set the sample event to null over
                        // the result of the load that replaced it, and raise an error about a load
                        // nobody is waiting for.
                        if (isBreakpoint(e)) {
                            throw e
                        }
                        breakpoint()
                        actions.setSampleGlobalsError('Failed to load matching events. Please try again.')
                        return null
                    }
                },
                loadSampleEventByName: async ({
                    eventName,
                    extendedSearch,
                }): Promise<CyclotronJobInvocationGlobals | null> => {
                    // Load a specific event by name (for non-event triggers)
                    try {
                        const timeRange = extendedSearch ? EXTENDED_SEARCH_RANGE : STANDARD_SEARCH_RANGE

                        const query: EventsQuery = {
                            kind: NodeKind.EventsQuery,
                            fixedProperties: [
                                {
                                    type: FilterLogicalOperator.And,
                                    values: [
                                        {
                                            type: PropertyFilterType.HogQL,
                                            key: hogql`event = ${eventName}`,
                                        },
                                    ],
                                },
                            ],
                            select: ['*', 'person', ...groupSelectColumns(values.groupTypesForTest)],
                            after: timeRange,
                            limit: 1,
                            orderBy: ['timestamp DESC'],
                            modifiers: {
                                personsOnEventsMode: 'person_id_no_override_properties_on_events',
                            },
                        }

                        const response = await performWideEventsQueryInTwoPhases(query)

                        if (!response?.results?.[0]) {
                            // No matching events found, use a trigger-appropriate example event
                            const exampleGlobals = createExampleEventForTrigger(
                                values.triggerAction?.config,
                                values.workflow.team_id,
                                values.workflow.name
                            )

                            if (extendedSearch) {
                                // Extended search also failed
                                actions.setSampleGlobalsError(
                                    `No "${eventName}" events found in the last ${EXTENDED_SEARCH_DAYS} days. Using an example ${exampleGlobals.event.event} event instead.`
                                )
                                actions.setCanTryExtendedSearch(false)
                            } else {
                                // First search failed, allow extended search
                                actions.setSampleGlobalsError(
                                    `No "${eventName}" events found in the last ${STANDARD_SEARCH_DAYS} days. Using an example ${exampleGlobals.event.event} event instead.`
                                )
                                actions.setCanTryExtendedSearch(true)
                            }

                            return exampleGlobals
                        }

                        const event = response.results[0][0]
                        const person = response.results[0][1]
                        const groups = parseGroupsFromResult(response.results[0], values.groupTypesForTest)

                        actions.setSampleGlobalsError(null)
                        actions.setCanTryExtendedSearch(false)
                        return createGlobalsFromResponse(
                            event,
                            person,
                            values.workflow.team_id,
                            values.workflow.name,
                            groups
                        )
                    } catch {
                        actions.setSampleGlobalsError('Failed to load event. Please try again.')
                        return null
                    }
                },
            },
        ],
    })),
    selectors(() => ({
        triggerMatchesOnlyFlagCallsOutsideEvents: [
            (s) => [s.triggerAction, s.currentTeam],
            (triggerAction: TriggerAction | null, currentTeam: TeamPublicType | TeamType | null): boolean =>
                triggerAction?.config.type === 'event' &&
                matchesOnlyFlagCallsOutsideEvents(currentTeam, triggerAction.config.filters ?? {}),
        ],
        shouldLoadSampleGlobals: [
            (s) => [s.triggerAction],
            (triggerAction: TriggerAction | null): boolean => {
                // Only load samples if the trigger is event
                return !!(triggerAction && triggerAction.config.type === 'event')
            },
        ],
        // These triggers start a run without an event, so a test event has no effect on the run.
        showTestEvent: [
            (s) => [s.triggerAction],
            (triggerAction: TriggerAction | null): boolean =>
                !triggerAction || !NON_EVENT_TRIGGER_TYPES.includes(triggerAction.config.type),
        ],
        // Mirror real execution: the worker's getGroupsForEvent gates on group_analytics, so without
        // the addon the test run must also resolve no groups (otherwise a group condition could match
        // here but never in production).
        groupTypesForTest: [
            (s) => [s.groupsEnabled, s.groupTypes],
            (groupsEnabled: boolean, groupTypes: Map<GroupTypeIndex, GroupType>): Map<GroupTypeIndex, GroupType> =>
                groupsEnabled ? groupTypes : new Map(),
        ],
        // The trigger honours this at runtime, so the sample has to as well, or the panel offers an
        // event from a test account that the live trigger would reject.
        shouldFilterTestAccounts: [
            (s) => [s.triggerAction],
            (triggerAction: TriggerAction | null): boolean => {
                if (!triggerAction || triggerAction.config.type !== 'event') {
                    return false
                }
                return !!triggerAction.config.filters?.filter_test_accounts
            },
        ],
        // TODO(workflows): DRY up matchingFilters with implementation in hogFunctionConfigurationLogic
        matchingFilters: [
            (s) => [s.triggerAction],
            (triggerAction: TriggerAction | null): PropertyGroupFilter => {
                if (!triggerAction || triggerAction.config.type !== 'event') {
                    return {
                        type: FilterLogicalOperator.And,
                        values: [],
                    }
                }

                const triggerActionConfig = triggerAction.config

                const seriesProperties: PropertyGroupFilterValue = {
                    type: FilterLogicalOperator.Or,
                    values: [],
                }
                const properties: PropertyGroupFilter = {
                    type: FilterLogicalOperator.And,
                    values: [seriesProperties],
                }
                const allPossibleEventFilters = triggerActionConfig.filters?.events ?? []
                const allPossibleActionFilters = triggerActionConfig.filters?.actions ?? []

                for (const event of allPossibleEventFilters) {
                    const eventProperties: AnyPropertyFilter[] = [...(event.properties ?? [])]
                    if (event.id) {
                        eventProperties.push({
                            type: PropertyFilterType.HogQL,
                            key: hogql`event = ${event.id}`,
                        })
                    }
                    if (eventProperties.length === 0) {
                        eventProperties.push({
                            type: PropertyFilterType.HogQL,
                            key: 'true',
                        })
                    }
                    seriesProperties.values.push({
                        type: FilterLogicalOperator.And,
                        values: eventProperties,
                    })
                }
                for (const action of allPossibleActionFilters) {
                    const actionProperties: AnyPropertyFilter[] = [...(action.properties ?? [])]
                    if (action.id) {
                        actionProperties.push({
                            type: PropertyFilterType.HogQL,
                            key: hogql`matchesAction(${parseInt(action.id)})`,
                        })
                    }
                    seriesProperties.values.push({
                        type: FilterLogicalOperator.And,
                        values: actionProperties,
                    })
                }
                if ((triggerActionConfig.filters?.properties?.length ?? 0) > 0) {
                    const globalProperties: PropertyGroupFilterValue = {
                        type: FilterLogicalOperator.And,
                        values: [],
                    }
                    for (const property of triggerActionConfig.filters?.properties ?? []) {
                        globalProperties.values.push(property as AnyPropertyFilter)
                    }
                    properties.values.push(globalProperties)
                }
                return properties
            },
            { resultEqualityCheck: equal },
        ],
        workflowVariableDefaults: [
            (s) => [s.workflow],
            (workflow: HogFlow): Record<string, any> =>
                workflow.variables?.reduce(
                    (acc, variable) => {
                        acc[variable.key] = variable.default
                        return acc
                    },
                    {} as Record<string, any>
                ) ?? {},
        ],
    })),
    forms(({ actions, values }) => ({
        testInvocation: {
            defaults: {
                mock_async_functions: true,
                variables: '{}',
            } as HogflowTestInvocation,
            errors: (data: HogflowTestInvocation) => {
                const errors: Record<string, string> = {}
                const variablesError = testVariablesError(data.variables)
                if (variablesError) {
                    errors.variables = variablesError
                }
                const globalsError = testGlobalsError(data.globals)
                if (globalsError) {
                    errors.globals = globalsError
                }
                return errors
            },
            submit: async (testInvocation: HogflowTestInvocation) => {
                const action = values.workflow.actions.find((action) => action.id === values.selectedNodeId)
                const properties = {
                    template_id: action && 'template_id' in action.config ? action.config.template_id : undefined,
                    mocked: testInvocation.mock_async_functions,
                    has_variable_overrides: Object.keys(parseTestVariables(testInvocation.variables)).length > 0,
                }
                posthog.capture('workflow step test started', properties)
                try {
                    const globals = JSON.parse(testInvocation.globals)
                    // The generated invocation client returns void, so use its URL with the test response type.
                    const apiResponse = await apiMutator<HogflowTestResult>(
                        workflowsApi.getHogFlowsInvocationsCreateUrl(
                            String(ApiConfig.getCurrentTeamId()),
                            values.workflow.id
                        ),
                        {
                            method: 'POST',
                            body: JSON.stringify({
                                configuration: values.workflowSanitized,
                                globals: {
                                    ...globals,
                                    variables: {
                                        ...values.workflowVariableDefaults,
                                        ...values.accumulatedVariables,
                                        ...globals.variables,
                                        ...parseTestVariables(testInvocation.variables),
                                    },
                                },
                                mock_async_functions: testInvocation.mock_async_functions,
                                current_action_id: values.selectedNodeId ?? undefined,
                            }),
                        }
                    )

                    const result: HogflowTestResult = {
                        ...apiResponse,
                        logs: apiResponse.logs?.map((log) => ({
                            ...log,
                            instanceId: 'test',
                            timestamp: dayjs(log.timestamp),
                        })),
                    }

                    actions.setTestResult(
                        withoutUnchangedOverrides(result, parseTestVariables(testInvocation.variables))
                    )
                    posthog.capture('workflow step tested', { ...properties, status: result.status })
                    actions.setNextActionId(
                        result.nextActionId && result.nextActionId !== values.selectedNodeId
                            ? result.nextActionId
                            : null
                    )

                    return values.testInvocation
                } catch (error: any) {
                    posthog.capture('workflow step tested', { ...properties, status: 'error' })
                    console.error('Workflow test error:', error)
                    lemonToast.error('Error testing workflow')
                    throw error
                }
            },
        },
    })),
    listeners(({ values, actions }) => ({
        reloadSampleGlobalsOrDefer: () => {
            if (values.mode === 'test') {
                actions.loadSampleGlobals()
                return
            }
            actions.markSampleGlobalsStale()
        },
        loadSampleGlobalsSuccess: () => {
            actions.setTestInvocationValue('globals', JSON.stringify(values.sampleGlobals, null, 2))
        },
        setSampleGlobals: () => {
            actions.setTestInvocationValue('globals', JSON.stringify(values.sampleGlobals, null, 2))
        },
        cancelSampleGlobalsLoading: () => {
            // Just mark as cancelled - we'll ignore any results that come back
        },
        setSelectedNodeId: () => {
            // When we switch back to a trigger node, reset the flags
            // so we can try loading again
            if (values.noMatchingEvents) {
                actions.setNoMatchingEvents(false)
                actions.setCanTryExtendedSearch(false)
            }
        },
    })),

    subscriptions(({ actions, values }) => ({
        // Build mounts this panel too, because the output mapping UI reads the sample event. A
        // reload there would spend a query for someone who may never open Test, so it waits.
        mode: (mode, previousMode) => {
            if (mode !== 'test' || mode === previousMode || !values.sampleGlobalsStale) {
                return
            }
            actions.loadSampleGlobals()
        },
        shouldFilterTestAccounts: (value, previousValue) => {
            if (previousValue === undefined || value === previousValue || !values.shouldLoadSampleGlobals) {
                return
            }
            actions.reloadSampleGlobalsOrDefer()
        },
        matchingFilters: (filters, previousFilters) => {
            // The panel renders the pick-an-event-by-name selector only while this is false, so
            // returning here is what leaves a deliberate pick alone.
            if (previousFilters === undefined || !values.shouldLoadSampleGlobals) {
                return
            }
            // The selector rebuilds on any workflow edit, so compare the filters themselves rather
            // than the object identity, or an unrelated change to a step would refetch the event.
            if (JSON.stringify(filters) === JSON.stringify(previousFilters)) {
                return
            }
            actions.reloadSampleGlobalsOrDefer()
        },
    })),

    afterMount(({ actions, values }) => {
        // If we can load actual events (i.e., trigger is configured), load them automatically
        if (values.shouldLoadSampleGlobals) {
            actions.loadSampleGlobals()
        } else {
            // Only use example event if we can't load actual events
            const exampleGlobals = createExampleEventForTrigger(
                values.triggerAction?.config,
                values.workflow.team_id,
                values.workflow.name
            )
            actions.loadSampleGlobalsSuccess(exampleGlobals)
            if (isSlackMessageTriggerConfig(values.triggerAction?.config)) {
                actions.setSampleGlobalsError(
                    "A real Slack message can't be loaded here. This example matches your channel and who-can-start-a-run filters. Edit it to test any other filters, such as message text."
                )
            }
        }
    }),
])
