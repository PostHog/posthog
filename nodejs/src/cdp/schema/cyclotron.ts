import { z } from 'zod'

import { PushNotificationPayloadSchema } from './pushNotification'

export const CyclotronInputSchema = z.object({
    value: z.any(),
    templating: z.enum(['hog', 'liquid']).optional(),
    secret: z.boolean().optional(),
    bytecode: z.any().optional(),
    bytecode_contract: z.string().optional(),
    order: z.number().optional(),
})

export const CyclotronJobInputSchemaTypeSchema = z.object({
    type: z.enum([
        'string',
        'number',
        'boolean',
        'dictionary',
        'choice',
        'json',
        'integration',
        'integration_multi',
        'integration_field',
        'email',
        'native_email',
        'posthog_assignee',
        'posthog_ticket_tags',
        'posthog_business_hours',
        'push_subscription',
        'customer_analytics_account_properties',
        'customer_analytics_account_relationships',
        'task_model',
        'task_repository',
        'task_mcp_installations',
        'signals_scout',
        'posthog_survey',
        'replay_vision_scan',
        'task_skills',
    ]),
    key: z.string(),
    label: z.string(),
    choices: z
        .array(
            z.object({
                value: z.string(),
                label: z.string(),
            })
        )
        .optional(),
    required: z.boolean().optional(),
    default: z.any().optional(),
    secret: z.boolean().optional(),
    hidden: z.boolean().optional(),
    templating: z.boolean().optional(),
    description: z.string().optional(),
    integration: z.string().optional(),
    integration_key: z.string().optional(),
    integration_field: z.string().optional(),
    requires_field: z.string().optional(),
    requiredScopes: z.string().optional(),
})

export const CyclotronInputMappingSchema = z.object({
    name: z.string(),
    disabled: z.boolean().optional(),
    inputs_schema: z.array(CyclotronJobInputSchemaTypeSchema).optional(),
    inputs: z.record(z.string(), CyclotronInputSchema).optional().nullable(),
    filters: z.any().optional().nullable(),
})

export const HogFunctionInvocationGlobalsSchema = z
    .object({
        project: z
            .object({
                id: z.number(),
                url: z.string(),
            })
            .passthrough(),
        event: z
            .object({
                distinct_id: z.string(),
                properties: z.record(z.string(), z.unknown()),
            })
            .passthrough(),
    })
    .passthrough()

export type CyclotronJobInputSchemaType = z.infer<typeof CyclotronJobInputSchemaTypeSchema>

export type CyclotronInputType = z.infer<typeof CyclotronInputSchema>

export type CyclotronInputMappingType = z.infer<typeof CyclotronInputMappingSchema>

export const CyclotronInvocationQueueParametersFetchAwsSigV4Schema = z.object({
    service: z.string(),
    region: z.string(),
    access_key_id_input: z.string(),
    secret_access_key_input: z.string(),
    session_token_input: z.string().optional(),
})

export const CyclotronInvocationQueueParametersFetchStandardWebhooksSchema = z.object({
    secret_input: z.string(),
    webhook_id: z.string(),
})

export const CyclotronInvocationQueueParametersFetchHmacSha256Schema = z.object({
    secret_input: z.string(),
    webhook_id: z.string(),
})

export const CyclotronInvocationQueueParametersFetchSchema = z.object({
    type: z.literal('fetch'),
    url: z.string(),
    method: z.string(),
    body: z.union([z.string(), z.null()]).optional(),
    max_tries: z.number().optional(),
    headers: z.record(z.string(), z.string()).optional(),
    aws_sigv4: CyclotronInvocationQueueParametersFetchAwsSigV4Schema.optional(),
    standard_webhooks: CyclotronInvocationQueueParametersFetchStandardWebhooksSchema.optional(),
    hmac_sha256: CyclotronInvocationQueueParametersFetchHmacSha256Schema.optional(),
    secret_headers_input: z.string().optional(),
})

export const MAX_WORKFLOW_EMAIL_SENDERS = 10

export const MAX_EMAIL_ATTACHMENTS = 10

export const EmailAttachmentMetadataSchema = z.object({
    filename: z.string(),
    contentType: z.string().optional(),
    contentId: z.string().optional(),
    sizeBytes: z.number().int().nonnegative(),
    sha256: z.string(),
})

export type EmailAttachmentMetadata = z.infer<typeof EmailAttachmentMetadataSchema>

export const CyclotronInvocationQueueParametersEmailSchema = z.object({
    type: z.literal('email'),
    to: z.object({
        email: z.string(),
        name: z.string().optional(),
    }),
    replyTo: z.string().optional(),
    from: z.object({
        integrationId: z.number(),
        integrationIds: z.array(z.number()).max(MAX_WORKFLOW_EMAIL_SENDERS).optional(),
        email: z.string().optional(),
        name: z.string().optional(),
    }),
    cc: z.string().optional(),
    bcc: z.string().optional(),
    subject: z.string(),
    preheader: z.string().optional(),
    text: z.string().optional(),
    html: z.string(),
    attachments: z.array(EmailAttachmentMetadataSchema).max(MAX_EMAIL_ATTACHMENTS).optional(),
    thread: z.object({ inReplyTo: z.string(), references: z.array(z.string()) }).optional(),
    template: z.object({ template_uuid: z.string().optional(), template_key: z.string().optional() }).optional(),
})

export const CyclotronInvocationQueueParametersSendPushNotificationSchema = z.object({
    type: z.literal('sendPushNotification'),
    integrationIds: z.array(z.number()),
    distinctId: z.string(),
    payload: PushNotificationPayloadSchema,
    max_tries: z.number().optional(),
    timeoutMs: z.number().optional(),
})

export type PushNotificationPayloadType = z.infer<typeof PushNotificationPayloadSchema>

export type CyclotronInvocationQueueParametersFetchAwsSigV4Type = z.infer<
    typeof CyclotronInvocationQueueParametersFetchAwsSigV4Schema
>
export type CyclotronInvocationQueueParametersFetchStandardWebhooksType = z.infer<
    typeof CyclotronInvocationQueueParametersFetchStandardWebhooksSchema
>
export type CyclotronInvocationQueueParametersFetchHmacSha256Type = z.infer<
    typeof CyclotronInvocationQueueParametersFetchHmacSha256Schema
>
export type CyclotronInvocationQueueParametersFetchType = z.infer<typeof CyclotronInvocationQueueParametersFetchSchema>
export type CyclotronInvocationQueueParametersEmailType = z.infer<typeof CyclotronInvocationQueueParametersEmailSchema>
export type CyclotronInvocationQueueParametersSendPushNotificationType = z.infer<
    typeof CyclotronInvocationQueueParametersSendPushNotificationSchema
>

export type CyclotronInvocationQueueParametersType =
    | CyclotronInvocationQueueParametersFetchType
    | CyclotronInvocationQueueParametersEmailType
    | CyclotronInvocationQueueParametersSendPushNotificationType
