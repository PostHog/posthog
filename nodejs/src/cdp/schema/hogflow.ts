import { z } from 'zod'

import { CyclotronInputMappingSchema, CyclotronInputSchema, CyclotronJobInputSchemaTypeSchema } from './cyclotron'

export const HogFlowEmailSendingRateLimitSchema = z.object({
    count: z.number().int().positive(),
    period: z.enum(['minute', 'hour']),
})

export type HogFlowEmailSendingRateLimit = z.infer<typeof HogFlowEmailSendingRateLimitSchema>

const HogFlowOutputVariableSchema = z.object({
    key: z.string(),
    result_path: z.string().optional().nullable(),
    spread: z.boolean().optional().nullable(),
    label: z.string().optional().nullable(),
})

const legacyStringOutputVariable = z.string().transform((key): z.infer<typeof HogFlowOutputVariableSchema> => ({ key }))

const SandboxEmailValueSchema = z
    .object({
        to: z.object({ email: z.string(), name: z.string().optional() }).strict(),
        subject: z.string(),
        preheader: z.string().optional(),
        text: z.string().optional(),
        html: z.string().optional(),
        design: z.any().optional(),
    })
    .strict()

const _commonActionFields = {
    id: z.string(),
    name: z.string(),
    description: z.string(),
    on_error: z.enum(['continue', 'abort']).optional(),
    created_at: z.number(),
    updated_at: z.number(),
    filters: z.any(),
    output_variable: z
        .union([
            HogFlowOutputVariableSchema,
            z.array(z.union([HogFlowOutputVariableSchema, legacyStringOutputVariable])),
            legacyStringOutputVariable,
        ])
        .optional()
        .nullable(),
}

const HogFlowTriggerSchema = z.discriminatedUnion('type', [
    z.object({
        type: z.literal('event'),
        filters: z.object({
            events: z.array(z.any()).optional(),
            properties: z.array(z.any()).optional(),
            actions: z.array(z.any()).optional(),
        }),
    }),
    z.object({
        type: z.literal('webhook'),
        template_uuid: z.string().optional(),
        template_id: z.string(),
        inputs: z.record(z.string(), CyclotronInputSchema),
    }),
    z.object({
        type: z.literal('manual'),
        template_uuid: z.string().optional(),
        template_id: z.string(),
        inputs: z.record(z.string(), CyclotronInputSchema),
    }),
    z.object({
        type: z.literal('tracking_pixel'),
        template_uuid: z.string().optional(),
        template_id: z.string(),
        inputs: z.record(z.string(), CyclotronInputSchema),
    }),
    z.object({
        type: z.literal('schedule'),
    }),
    z.object({
        type: z.literal('api'),
    }),
    z.object({
        type: z.literal('cohort'),
        cohort_id: z.number(),
        transition: z.enum(['entered', 'left']),
    }),
    z.object({
        type: z.literal('batch'),
        filters: z.object({
            audience_type: z.enum(['persons', 'accounts']).optional(),
            properties: z.array(z.any()),
            filter_test_accounts: z.boolean().optional(),
            tag_names: z.array(z.string()).optional(),
            assignment_status: z.enum(['all', 'assigned', 'unassigned']).optional(),
            assigned_to_user_ids: z.array(z.number()).optional(),
            all_roles_unassigned: z.boolean().optional(),
        }),
    }),
    z.object({
        type: z.literal('data-warehouse-table'),
        table_name: z.string(),
        filters: z.object({
            properties: z.array(z.any()).optional(),
        }),
        key_property: z.string().optional(),
    }),
    z.object({
        type: z.literal('internal-event'),
        filters: z.object({
            source: z.literal('internal-events'),
            events: z.array(z.any()).min(1),
            properties: z.array(z.any()).optional(),
        }),
    }),
    z.object({
        type: z.literal('data-warehouse-view'),
        table_name: z.string(),
        filters: z.object({
            properties: z.array(z.any()).optional(),
        }),
        key_property: z.string().optional(),
    }),
])

export const HogFlowActionSchema = z.discriminatedUnion('type', [
    z.object({
        ..._commonActionFields,
        type: z.literal('trigger'),
        config: HogFlowTriggerSchema,
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('conditional_branch'),
        config: z.object({
            conditions: z.array(
                z.object({
                    filters: z.any(),
                    name: z.string().optional(),
                })
            ),
        }),
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('random_cohort_branch'),
        config: z.object({
            cohorts: z.array(
                z.object({
                    percentage: z.number(),
                    name: z.string().optional(),
                })
            ),
        }),
    }),

    z.object({
        ..._commonActionFields,
        type: z.literal('delay'),
        config: z.object({
            delay_duration: z.string().optional(),
            delay_until: z
                .object({
                    expression: z.string(),
                    offset: z.string().optional(),
                    timezone: z.string().nullish(),
                    use_person_timezone: z.boolean().optional(),
                    fallback_timezone: z.string().nullish(),
                    bytecode: z.any().optional(),
                    bytecode_error: z.string().optional(),
                })
                .optional(),
            max_delay_duration: z.string().optional(),
        }),
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('wait_until_condition'),
        config: z.object({
            condition: z.object({
                filters: z.any(),
                name: z.string().optional(),
            }),
            events: z
                .array(
                    z.object({
                        filters: z.any(),
                        name: z.string().optional(),
                    })
                )
                .optional(),
            max_wait_duration: z.string(),
        }),
    }),

    z.object({
        ..._commonActionFields,
        type: z.literal('wait_until_time_window'),
        config: z.object({
            timezone: z.string().nullable(),
            use_person_timezone: z.boolean().optional(),
            fallback_timezone: z.string().nullable().optional(),
            day: z.union([
                z.literal('any'),
                z.literal('weekday'),
                z.literal('weekend'),
                z.array(z.enum(['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'])).min(1),
            ]),
            time: z.union([z.literal('any'), z.tuple([z.string(), z.string()])]),
        }),
    }),

    z.object({
        ..._commonActionFields,
        type: z.literal('function_email'),
        config: z.object({
            message_category_id: z.string().optional(),
            message_category_type: z.enum(['marketing', 'transactional']).optional(),
            tracking_enabled: z.boolean().optional(),
            sensitive: z.boolean().optional(),
            click_tracking_enabled: z.boolean().optional(),
            utm_tags_enabled: z.boolean().optional(),
            run_link_tag_enabled: z.boolean().optional(),
            skip_frequency_cap: z.boolean().optional(),
            utm_params: z
                .object({
                    utm_source: z.string().optional(),
                    utm_medium: z.string().optional(),
                    utm_campaign: z.string().optional(),
                    utm_content: z.string().optional(),
                })
                .optional(),
            template_uuid: z.string().optional(),
            template_key: z.string().optional(),
            template_id: z.literal('template-email'),
            inputs: z.record(z.string(), CyclotronInputSchema),
            mappings: z.array(CyclotronInputMappingSchema).optional(),
        }),
    }),

    z.object({
        ..._commonActionFields,
        type: z.literal('email_sandbox'),
        config: z
            .object({
                message_category_id: z.string().optional(),
                message_category_type: z.enum(['marketing', 'transactional']).optional(),
                inputs: z
                    .object({
                        email: CyclotronInputSchema.extend({ value: SandboxEmailValueSchema }),
                    })
                    .strict(),
            })
            .strict(),
    }),

    z.object({
        ..._commonActionFields,
        type: z.literal('function'),
        config: z.object({
            template_uuid: z.string().optional(),
            template_id: z.string(),
            inputs: z.record(z.string(), CyclotronInputSchema),
            mappings: z.array(CyclotronInputMappingSchema).optional(),
        }),
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('function_sms'),
        config: z.object({
            message_category_id: z.string().optional(),
            message_category_type: z.enum(['marketing', 'transactional']).optional(),
            template_uuid: z.string().optional(),
            template_id: z.literal('template-twilio'),
            inputs: z.record(z.string(), CyclotronInputSchema),
            mappings: z.array(CyclotronInputMappingSchema).optional(),
        }),
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('function_push'),
        config: z.object({
            message_category_id: z.string().optional(),
            message_category_type: z.enum(['marketing', 'transactional']).optional(),
            template_uuid: z.string().optional(),
            template_id: z.literal('template-native-push'),
            sensitive: z.boolean().optional(),
            inputs: z.record(z.string(), CyclotronInputSchema),
            mappings: z.array(CyclotronInputMappingSchema).optional(),
        }),
    }),
    z.object({
        ..._commonActionFields,
        type: z.literal('exit'),
        config: z.object({
            reason: z.string().optional(),
        }),
    }),
])

const HogFlowEdgeSchema = z.object({
    from: z.string(),
    to: z.string(),
    type: z.enum(['continue', 'branch']),
    index: z.number().optional(),
})

const HogFlowTriggerMaskingSchema = z.object({
    ttl: z.number().nullable(),
    hash: z.string(),
    bytecode: z.array(z.union([z.string(), z.number()])),
    threshold: z.number().nullable(),
})

export const HogFlowSchema = z.object({
    id: z.string(),
    team_id: z.number(),
    version: z.number(),
    name: z.string(),
    status: z.enum(['active', 'draft', 'archived']),
    trigger: HogFlowTriggerSchema,
    trigger_masking: HogFlowTriggerMaskingSchema.optional().nullable(),
    conversion: z
        .object({
            window: z.string().nullable().optional(),
            filters: z.any(),
            bytecode: z.array(z.union([z.string(), z.number()])),
            events: z
                .array(
                    z.object({
                        filters: z.any(),
                        name: z.string().optional(),
                    })
                )
                .optional(),
        })
        .optional(),
    exit_condition: z.enum([
        'exit_on_conversion',
        'exit_on_trigger_not_matched',
        'exit_on_trigger_not_matched_or_conversion',
        'exit_only_at_end',
    ]),
    email_sending_rate_limit: HogFlowEmailSendingRateLimitSchema.optional().nullable(),
    email_sending_paused_at: z.union([z.number(), z.string(), z.date()]).optional().nullable(),
    email_sending_paused_reason: z.string().optional().nullable(),
    email_sending_paused_by: z.string().optional().nullable(),
    actions: z.array(HogFlowActionSchema),
    encrypted_inputs: z.record(z.string(), z.record(z.string(), CyclotronInputSchema)).optional().nullable(),
    abort_action: z.string().optional(),
    edges: z.array(HogFlowEdgeSchema),
    variables: z.array(CyclotronJobInputSchemaTypeSchema).optional().nullable(),
    billable_action_types: z.array(z.string()).optional().nullable(),
    action_redirects: z.record(z.string(), z.string()).optional().nullable(),
    updated_at: z.union([z.number(), z.string(), z.date()]).optional(),
})

export type RowScopedTrigger = Extract<
    HogFlow['trigger'],
    { type: 'data-warehouse-table' | 'data-warehouse-view' | 'internal-event' }
>

export function isRowScopedTrigger(trigger: HogFlow['trigger']): trigger is RowScopedTrigger {
    return (
        trigger?.type === 'data-warehouse-table' ||
        trigger?.type === 'data-warehouse-view' ||
        trigger?.type === 'internal-event'
    )
}

export const SLACK_MESSAGE_RECEIVED_EVENT = '$slack_message_received'

export const GITHUB_EVENT_RECEIVED_EVENT = '$github_event_received'

export function getInternalEventFilterEventIds(filters: unknown): string[] | null {
    if (!filters || typeof filters !== 'object') {
        return null
    }

    const { source, events, actions, data_warehouse } = filters as {
        source?: unknown
        events?: unknown
        actions?: unknown
        data_warehouse?: unknown
    }
    const hasUnsupportedFilters =
        (actions !== undefined && (!Array.isArray(actions) || actions.length > 0)) ||
        (data_warehouse !== undefined && (!Array.isArray(data_warehouse) || data_warehouse.length > 0))
    if (source !== 'internal-events' || !Array.isArray(events) || !events.length || hasUnsupportedFilters) {
        return null
    }

    const eventIds = events.map((event) => (event && typeof event === 'object' ? (event as { id?: unknown }).id : null))
    return eventIds.every((eventId): eventId is string => typeof eventId === 'string' && eventId.trim().length > 0)
        ? eventIds
        : null
}

export function hasMatchingInternalEventFilter(filters: unknown, eventName: string): boolean {
    return getInternalEventFilterEventIds(filters)?.includes(eventName) ?? false
}

export const WAREHOUSE_SOURCE_ROW_EVENT = '$warehouse_source_row'

export const WAREHOUSE_VIEW_ROW_EVENT = '$warehouse_view_row'

export const DWH_SOURCE_TABLE_PROPERTY = '$source_table'

export function rowScopedTriggerTypeForEvent(eventName: string | undefined): RowScopedTrigger['type'] | null {
    if (eventName === WAREHOUSE_VIEW_ROW_EVENT) {
        return 'data-warehouse-view'
    }
    if (eventName === WAREHOUSE_SOURCE_ROW_EVENT) {
        return 'data-warehouse-table'
    }
    return null
}

export interface HogFlow extends z.infer<typeof HogFlowSchema> {}
export type HogFlowAction = z.infer<typeof HogFlowActionSchema> & Record<string, unknown>
export interface HogFlowEdge extends z.infer<typeof HogFlowEdgeSchema> {}
