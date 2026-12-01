import { MakeLogicType, actions, connect, kea, key, listeners, path, props } from 'kea'

import { WorkflowLogicProps, workflowLogic } from '../../workflowLogic'
import type { HogFlow, HogFlowAction } from '../types'
import { isDuration, parseDuration, splitPartialDuration } from './durations'

const AUTO_DESCRIPTION_REGEX = /^Wait for \d*\.?\d+ (second|minute|hour|day)s?\.$/
const LEGACY_DEFAULT_DESCRIPTION = 'Wait for a specified duration.'
const UNCONFIGURED_UNTIL_DESCRIPTION = 'Wait until a date on the person or event.'

const BARE_IDENTIFIER_REGEX = /^[A-Za-z_][A-Za-z0-9_]*$/
const DOTTED_EXPRESSION_REGEX = /^(?:(person)\.)?properties\.([A-Za-z_][A-Za-z0-9_]*)$/
const BRACKETED_EXPRESSION_REGEX = /^(?:(person)\.)?properties\['((?:[^'\\]|\\.)*)'\]$/

const UNIT_LABELS: Record<string, string> = {
    s: 'second',
    m: 'minute',
    h: 'hour',
    d: 'day',
}

export type DelayActionConfig = Extract<HogFlowAction, { type: 'delay' }>['config']

export type DelayMode = 'duration' | 'until'
export type DelayOffsetDirection = 'on' | 'before' | 'after'
export type DelayPropertySource = 'person' | 'event'

export interface DelayProperty {
    source: DelayPropertySource
    key: string
}

export interface DelayOffset {
    duration: string
    direction: DelayOffsetDirection
}

export interface DelayTimezone {
    timezone?: string | null
    use_person_timezone?: boolean
    fallback_timezone?: string | null
}

export const DEFAULT_DELAY_TIMEZONE = 'UTC'

export const DEFAULT_DELAY_DURATION = '10m'
export const DEFAULT_MAX_DELAY_DURATION = '30d'

export function getDelayMode(config: DelayActionConfig): DelayMode {
    return config.delay_until ? 'until' : 'duration'
}

export function buildDelayExpression({ source, key }: DelayProperty): string {
    const prefix = source === 'person' ? 'person.properties' : 'properties'
    if (BARE_IDENTIFIER_REGEX.test(key)) {
        return `${prefix}.${key}`
    }
    return `${prefix}['${key.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}']`
}

export function parseDelayExpression(expression: string): DelayProperty | null {
    const dotted = expression.match(DOTTED_EXPRESSION_REGEX)
    if (dotted) {
        return { source: dotted[1] === 'person' ? 'person' : 'event', key: dotted[2] }
    }
    const bracketed = expression.match(BRACKETED_EXPRESSION_REGEX)
    if (bracketed) {
        return { source: bracketed[1] === 'person' ? 'person' : 'event', key: bracketed[2].replace(/\\(.)/g, '$1') }
    }
    return null
}

export function buildDelayOffset({ duration, direction }: DelayOffset): string | undefined {
    if (direction === 'on' || !isDuration(duration)) {
        return undefined
    }
    return `${direction === 'before' ? '-' : ''}${duration}`
}

export function parseDelayOffset(offset: string | undefined): DelayOffset {
    const parsed = offset ? parseDuration(offset) : null
    if (!parsed) {
        return { duration: '1d', direction: 'on' }
    }
    return { duration: `${parsed.amountText}${parsed.unit}`, direction: parsed.negative ? 'before' : 'after' }
}

export function getDurationText(duration: string): string | null {
    const { amountText, unit } = splitPartialDuration(duration)
    const number = parseFloat(amountText)
    if (!Number.isFinite(number)) {
        return null
    }
    const unitLabel = UNIT_LABELS[unit] ?? 'minute'
    return `${number} ${unitLabel}${number !== 1 ? 's' : ''}`
}

export function getDelayDescription(config: DelayActionConfig): string {
    if (config.delay_until) {
        const expression = config.delay_until.expression
        if (!expression.trim()) {
            return UNCONFIGURED_UNTIL_DESCRIPTION
        }
        const dateText = parseDelayExpression(expression)?.key ?? expression
        const offsetText = getDurationText(config.delay_until.offset?.replace('-', '') ?? '')
        if (!offsetText || !config.delay_until.offset) {
            return `Wait until ${dateText}.`
        }
        const direction = config.delay_until.offset.startsWith('-') ? 'before' : 'after'
        return `Wait until ${offsetText} ${direction} ${dateText}.`
    }

    const durationText = getDurationText(config.delay_duration ?? '')
    return durationText ? `Wait for ${durationText}.` : LEGACY_DEFAULT_DESCRIPTION
}

export function shouldAutoUpdateDescription(description: string | undefined, config?: DelayActionConfig): boolean {
    return (
        !description ||
        description.trim() === '' ||
        AUTO_DESCRIPTION_REGEX.test(description) ||
        description === LEGACY_DEFAULT_DESCRIPTION ||
        description === UNCONFIGURED_UNTIL_DESCRIPTION ||
        (config !== undefined && description === getDelayDescription(config))
    )
}

function findDelayAction(workflow: HogFlow, actionId: string): Extract<HogFlowAction, { type: 'delay' }> | undefined {
    const action = workflow.actions.find((a) => a.id === actionId)
    return action?.type === 'delay' ? (action as Extract<HogFlowAction, { type: 'delay' }>) : undefined
}

export type StepDelayLogicProps = {
    workflowLogicProps: WorkflowLogicProps
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface stepDelayLogicValues {
    workflow: HogFlow // workflowLogic
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface stepDelayLogicActions {
    setWorkflowAction: (
        actionId: string,
        action: HogFlowAction
    ) => {
        action: HogFlowAction
        actionId: string
    } // workflowLogic
    setWorkflowActionConfig: (
        actionId: string,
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
                      events: any[]
                      properties?: any[] | undefined
                      source: 'internal-events'
                  }
                  type: 'internal-event'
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
                  cohort_id: number | null
                  transition: 'entered' | 'left'
                  type: 'cohort'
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
                  template_id: 'template-twilio'
                  template_uuid?: string | undefined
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
    } // workflowLogic
    setDelayMode: (
        actionId: string,
        mode: DelayMode
    ) => {
        actionId: string
        mode: DelayMode
    }
    setDelayOffset: (
        actionId: string,
        offset: DelayOffset
    ) => {
        actionId: string
        offset: DelayOffset
    }
    setDelayProperty: (
        actionId: string,
        property: DelayProperty
    ) => {
        actionId: string
        property: DelayProperty
    }
    setDelayTimezone: (
        actionId: string,
        timezone: DelayTimezone
    ) => {
        actionId: string
        timezone: DelayTimezone
    }
    setDelayWorkflowActionConfig: (
        actionId: string,
        config: DelayActionConfig
    ) => {
        actionId: string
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
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface stepDelayLogicMeta {
    key: string
}

export type stepDelayLogicType = MakeLogicType<
    stepDelayLogicValues,
    stepDelayLogicActions,
    StepDelayLogicProps,
    stepDelayLogicMeta
>

export const stepDelayLogic = kea<stepDelayLogicType>([
    path((key) => ['products', 'workflows', 'frontend', 'Workflows', 'hogflows', 'steps', 'stepDelayLogic', key]),
    props({} as StepDelayLogicProps),
    key(({ workflowLogicProps }: StepDelayLogicProps) => workflowLogicProps.id || 'new'),
    connect(({ workflowLogicProps }: StepDelayLogicProps) => ({
        values: [workflowLogic(workflowLogicProps), ['workflow']],
        actions: [workflowLogic(workflowLogicProps), ['setWorkflowActionConfig', 'setWorkflowAction']],
    })),
    actions({
        setDelayWorkflowActionConfig: (actionId: string, config: DelayActionConfig) => ({ actionId, config }),
        setDelayMode: (actionId: string, mode: DelayMode) => ({ actionId, mode }),
        setDelayProperty: (actionId: string, property: DelayProperty) => ({ actionId, property }),
        setDelayOffset: (actionId: string, offset: DelayOffset) => ({ actionId, offset }),
        setDelayTimezone: (actionId: string, timezone: DelayTimezone) => ({ actionId, timezone }),
    }),
    listeners(({ values, actions, cache }) => ({
        setDelayWorkflowActionConfig: ({ actionId, config }) => {
            const previous = findDelayAction(values.workflow, actionId)

            actions.setWorkflowActionConfig(actionId, config)

            if (!previous || !shouldAutoUpdateDescription(previous.description, previous.config)) {
                return
            }
            const action = findDelayAction(values.workflow, actionId)
            if (action) {
                actions.setWorkflowAction(actionId, { ...action, description: getDelayDescription(config) })
            }
        },

        setDelayMode: ({ actionId, mode }) => {
            const action = findDelayAction(values.workflow, actionId)
            const leaving = action ? getDelayMode(action.config) : undefined
            if (!action || leaving === mode) {
                return
            }
            const remembered: Record<string, DelayActionConfig> = (cache.configByMode ??= {})
            const restored = remembered[`${actionId}:${mode}`]
            remembered[`${actionId}:${leaving}`] = action.config

            if (mode === 'duration') {
                actions.setDelayWorkflowActionConfig(actionId, {
                    delay_duration: restored?.delay_duration ?? DEFAULT_DELAY_DURATION,
                })
                return
            }
            const maxDelayDuration = action.config.max_delay_duration ?? restored?.max_delay_duration
            actions.setDelayWorkflowActionConfig(actionId, {
                delay_until: restored?.delay_until ?? { expression: '' },
                ...(maxDelayDuration ? { max_delay_duration: maxDelayDuration } : {}),
            })
        },

        setDelayProperty: ({ actionId, property }) => {
            const action = findDelayAction(values.workflow, actionId)
            if (!action?.config.delay_until) {
                return
            }
            actions.setDelayWorkflowActionConfig(actionId, {
                ...action.config,
                delay_until: {
                    ...action.config.delay_until,
                    expression: buildDelayExpression(property),
                },
            })
        },

        setDelayOffset: ({ actionId, offset }) => {
            const action = findDelayAction(values.workflow, actionId)
            if (!action?.config.delay_until) {
                return
            }
            const serialized = buildDelayOffset(offset)
            if (serialized === undefined && offset.direction !== 'on') {
                return
            }
            actions.setDelayWorkflowActionConfig(actionId, {
                ...action.config,
                delay_until: {
                    ...action.config.delay_until,
                    offset: serialized,
                },
            })
        },

        setDelayTimezone: ({ actionId, timezone }) => {
            const action = findDelayAction(values.workflow, actionId)
            if (!action?.config.delay_until) {
                return
            }
            actions.setDelayWorkflowActionConfig(actionId, {
                ...action.config,
                delay_until: { ...action.config.delay_until, ...timezone },
            })
        },
    })),
])
