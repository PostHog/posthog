import { Edge, Node } from '@xyflow/react'
import z from 'zod'

import { CyclotronJobInputsValidationResult } from 'lib/components/CyclotronJob/CyclotronJobInputsValidation'
import { EmailFieldErrors } from 'scenes/hog-functions/email-templater/types'

import { AccessControlLevel, UserBasicType } from '~/types'

import { HogFlowOriginProductEnumApi } from '../../generated/api.schemas'
import { CyclotronJobInputSchemaTypeSchema, HogFlowActionSchema, HogFlowTriggerSchema } from './steps/types'

const HogFlowEdgeSchema = z.object({
    from: z.string(),
    to: z.string(),
    type: z.enum(['continue', 'branch']),
    index: z.number().optional(),
})

export const HogFlowSchema = z.object({
    id: z.string(),
    team_id: z.number(),
    version: z.number(),
    name: z.string(),
    description: z.string().optional(),
    status: z.enum(['active', 'draft', 'archived']),
    trigger: HogFlowTriggerSchema.optional(),
    trigger_masking: z
        .object({
            ttl: z.number().nullable(),
            hash: z.string(),
            bytecode: z.array(z.union([z.string(), z.number()])),
            threshold: z.number().nullable(),
        })
        .optional()
        .nullable(),
    conversion: z
        .object({
            window: z.string().optional(),
            filters: z.any(),
            events: z
                .array(
                    z.object({
                        filters: z.any().optional().nullable(),
                        name: z.string().optional(),
                    })
                )
                .optional(),
            bytecode: z.array(z.union([z.string(), z.number()])).optional(),
        })
        .optional(),
    exit_condition: z.enum([
        'exit_on_conversion',
        'exit_on_trigger_not_matched',
        'exit_on_trigger_not_matched_or_conversion',
        'exit_only_at_end',
    ]),
    email_sending_rate_limit: z
        .object({
            count: z.number(),
            period: z.enum(['minute', 'hour']),
        })
        .optional()
        .nullable(),
    actions: z.array(HogFlowActionSchema),
    abort_action: z.string().optional(),
    edges: z.array(HogFlowEdgeSchema),
    variables: z.array(CyclotronJobInputSchemaTypeSchema).optional().nullable(),
    updated_at: z.string(),
    created_at: z.string(),
})

export const HogFlowTemplateSchema = HogFlowSchema.omit({ status: true }).extend({
    image_url: z.string().optional().nullable(),
    tags: z.array(z.string()).default([]),
    scope: z.enum(['team', 'global', 'organization']).optional().nullable(),
})

export const HogFlowBatchJobSchema = z.object({
    id: z.string(),
    hog_flow: z.string(),
    variables: z.record(z.string(), z.any()),
    status: z.enum(['waiting', 'queued', 'active', 'completed', 'partially_failed', 'cancelled', 'failed']),
    filters: z.any(),
    created_at: z.string(),
    updated_at: z.string(),
})

export interface HogFlow extends z.infer<typeof HogFlowSchema> {
    created_by?: UserBasicType | null
    origin_product?: HogFlowOriginProductEnumApi | null
    user_access_level?: AccessControlLevel
    draft?: Partial<HogFlow> | null
    draft_updated_at?: string | null
    email_sending_paused_at?: string | null
    email_sending_paused_reason?: string
    email_sending_paused_by?: string
    email_sending_pause_requires_support?: boolean
    email_sending_resumed_at?: string | null
    pending_suggestions?: number | null
    suggestions_enabled?: boolean | null
    tags?: string[]
}

export interface HogFlowEdge extends z.infer<typeof HogFlowEdgeSchema> {}
export interface HogFlowActionEdge extends Edge<{ edge: HogFlowEdge }> {}

export type HogFlowAction = z.infer<typeof HogFlowActionSchema> & Record<string, unknown>
export interface HogFlowActionNode extends Node<HogFlowAction> {}

export type DropzoneNode = Node<{ edge: HogFlowActionEdge; isBranchJoinDropzone?: boolean }>

export type HogFlowActionValidationResult = CyclotronJobInputsValidationResult & {
    schema: z.ZodError | null
    emailErrors?: EmailFieldErrors
}

export interface HogFlowTemplate extends z.infer<typeof HogFlowTemplateSchema> {
    created_by?: UserBasicType | null
}

export interface HogFlowBatchJob extends z.infer<typeof HogFlowBatchJobSchema> {
    created_by?: UserBasicType | null
}

export interface HogFlowSchedule {
    id: string
    rrule: string
    starts_at: string
    timezone?: string
    variables?: Record<string, unknown>
    status?: string
    next_run_at?: string | null
    created_at?: string
    updated_at?: string
}
