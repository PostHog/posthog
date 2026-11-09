/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const hogFunctionsCreateBodyNameMax = 400

export const hogFunctionsCreateBodyInputsSchemaItemRequiredDefault = false
export const hogFunctionsCreateBodyInputsSchemaItemSecretDefault = false
export const hogFunctionsCreateBodyInputsSchemaItemHiddenDefault = false
export const hogFunctionsCreateBodyFiltersOneSourceDefault = `events`
export const hogFunctionsCreateBodyMaskingOneTtlMin = 60
export const hogFunctionsCreateBodyMaskingOneTtlMax = 86400

export const hogFunctionsCreateBodyMappingsItemInputsSchemaItemRequiredDefault = false
export const hogFunctionsCreateBodyMappingsItemInputsSchemaItemSecretDefault = false
export const hogFunctionsCreateBodyMappingsItemInputsSchemaItemHiddenDefault = false
export const hogFunctionsCreateBodyMappingsItemFiltersSourceDefault = `events`
export const hogFunctionsCreateBodyTemplateIdMax = 400

export const hogFunctionsCreateBodyExecutionOrderMin = 0
export const hogFunctionsCreateBodyExecutionOrderMax = 32767

export const HogFunctionsCreateBody = /* @__PURE__ */ zod.object({
    type: zod
        .union([
            zod
                .enum([
                    'destination',
                    'site_destination',
                    'internal_destination',
                    'source_webhook',
                    'warehouse_source_webhook',
                    'site_app',
                    'transformation',
                    'transformation_log',
                    'legacy_destination',
                ])
                .describe(
                    '\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.\n\n\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
        ),
    name: zod.string().max(hogFunctionsCreateBodyNameMax).nullish().describe('Display name for the function.'),
    description: zod.string().optional().describe('Human-readable description of what this function does.'),
    enabled: zod.boolean().optional().describe('Whether the function is active and processing events.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set to true to archive the function.'),
    hog: zod
        .string()
        .optional()
        .describe('Source code. Hog language for most types; TypeScript for site_destination and site_app.'),
    inputs_schema: zod
        .array(
            zod.object({
                type: zod
                    .enum([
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
                        'non_failure_status_codes',
                        'customer_analytics_account_properties',
                        'customer_analytics_account_relationships',
                        'task_model',
                        'task_repository',
                        'task_mcp_installations',
                        'task_sandbox_environment',
                        'signals_scout',
                        'posthog_survey',
                        'task_skills',
                        'replay_vision_scan',
                    ])
                    .describe(
                        '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                    ),
                key: zod.string(),
                label: zod.string().optional(),
                choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                searchable: zod.boolean().optional(),
                required: zod.boolean().default(hogFunctionsCreateBodyInputsSchemaItemRequiredDefault),
                default: zod.unknown().optional(),
                secret: zod.boolean().default(hogFunctionsCreateBodyInputsSchemaItemSecretDefault),
                hidden: zod.boolean().default(hogFunctionsCreateBodyInputsSchemaItemHiddenDefault),
                description: zod.string().optional(),
                integration: zod.string().optional(),
                integration_key: zod.string().optional(),
                requires_field: zod.string().optional(),
                integration_field: zod.string().optional(),
                requiredScopes: zod.string().optional(),
                templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                auth: zod
                    .object({
                        scheme: zod
                            .enum(['bearer', 'header', 'basic', 'query', 'body'])
                            .describe(
                                '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            )
                            .describe(
                                'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            ),
                        name: zod
                            .string()
                            .optional()
                            .describe('The header or query parameter that holds the credential.'),
                        prefix: zod
                            .string()
                            .optional()
                            .describe("Text the header value starts with, such as 'Token '."),
                        path: zod.string().optional().describe('The dotted path of the JSON body key for scheme body.'),
                        opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                        username_input: zod
                            .string()
                            .optional()
                            .describe('For scheme basic on a secret: the non-secret input that holds the username.'),
                        username_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the username.'
                            ),
                        password_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the password.'
                            ),
                        field: zod
                            .string()
                            .optional()
                            .describe('For an integration: the connection field that holds the credential.'),
                        origins: zod
                            .array(zod.string())
                            .optional()
                            .describe(
                                'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                            ),
                        origin_input: zod
                            .string()
                            .optional()
                            .describe(
                                'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                            ),
                    })
                    .optional()
                    .describe(
                        'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                    ),
            })
        )
        .optional()
        .describe('Schema defining the configurable input parameters for this function.'),
    inputs: zod
        .record(
            zod.string(),
            zod.object({
                value: zod.unknown().optional(),
                templating: zod.enum(['hog', 'liquid']).optional().describe('\* `hog` - hog\n\* `liquid` - liquid'),
                bytecode: zod.array(zod.unknown()),
                bytecode_contract: zod.string(),
                order: zod.number(),
                transpiled: zod.unknown(),
            })
        )
        .optional()
        .describe('Values for each input defined in inputs_schema.'),
    filters: zod
        .object({
            source: zod
                .enum(['events', 'internal-events', 'person-updates', 'data-warehouse-table', 'data-warehouse-view'])
                .describe(
                    '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                )
                .default(hogFunctionsCreateBodyFiltersOneSourceDefault),
            actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            bytecode: zod.unknown().optional(),
            transpiled: zod.unknown().optional(),
            filter_test_accounts: zod.boolean().optional(),
            filter_group: zod
                .unknown()
                .optional()
                .describe(
                    'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                ),
            bytecode_error: zod.string().optional(),
            bytecode_contract: zod.string().optional(),
        })
        .optional()
        .describe('Event filters that control which events trigger this function.'),
    masking: zod
        .union([
            zod.object({
                ttl: zod
                    .number()
                    .min(hogFunctionsCreateBodyMaskingOneTtlMin)
                    .max(hogFunctionsCreateBodyMaskingOneTtlMax)
                    .describe('Time-to-live in seconds for the masking cache (60–86400).'),
                threshold: zod.number().nullish().describe('Optional threshold count before masking applies.'),
                hash: zod.string().describe('Hog expression used to compute the masking hash.'),
                bytecode: zod
                    .unknown()
                    .optional()
                    .describe('Compiled bytecode for the hash expression. Auto-generated.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('PII masking configuration with TTL, threshold, and hash expression.'),
    mappings: zod
        .array(
            zod.object({
                inputs_schema: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum([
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
                                    'non_failure_status_codes',
                                    'customer_analytics_account_properties',
                                    'customer_analytics_account_relationships',
                                    'task_model',
                                    'task_repository',
                                    'task_mcp_installations',
                                    'task_sandbox_environment',
                                    'signals_scout',
                                    'posthog_survey',
                                    'task_skills',
                                    'replay_vision_scan',
                                ])
                                .describe(
                                    '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                                ),
                            key: zod.string(),
                            label: zod.string().optional(),
                            choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                            searchable: zod.boolean().optional(),
                            required: zod
                                .boolean()
                                .default(hogFunctionsCreateBodyMappingsItemInputsSchemaItemRequiredDefault),
                            default: zod.unknown().optional(),
                            secret: zod
                                .boolean()
                                .default(hogFunctionsCreateBodyMappingsItemInputsSchemaItemSecretDefault),
                            hidden: zod
                                .boolean()
                                .default(hogFunctionsCreateBodyMappingsItemInputsSchemaItemHiddenDefault),
                            description: zod.string().optional(),
                            integration: zod.string().optional(),
                            integration_key: zod.string().optional(),
                            requires_field: zod.string().optional(),
                            integration_field: zod.string().optional(),
                            requiredScopes: zod.string().optional(),
                            templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                            auth: zod
                                .object({
                                    scheme: zod
                                        .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                        .describe(
                                            '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        )
                                        .describe(
                                            'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe('The header or query parameter that holds the credential.'),
                                    prefix: zod
                                        .string()
                                        .optional()
                                        .describe("Text the header value starts with, such as 'Token '."),
                                    path: zod
                                        .string()
                                        .optional()
                                        .describe('The dotted path of the JSON body key for scheme body.'),
                                    opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                                    username_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on a secret: the non-secret input that holds the username.'
                                        ),
                                    username_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the username.'
                                        ),
                                    password_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the password.'
                                        ),
                                    field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For an integration: the connection field that holds the credential.'
                                        ),
                                    origins: zod
                                        .array(zod.string())
                                        .optional()
                                        .describe(
                                            'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                        ),
                                    origin_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                        ),
                                })
                                .optional()
                                .describe(
                                    'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                                ),
                        })
                    )
                    .optional(),
                inputs: zod
                    .record(
                        zod.string(),
                        zod.object({
                            value: zod.unknown().optional(),
                            templating: zod
                                .enum(['hog', 'liquid'])
                                .optional()
                                .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                            bytecode: zod.array(zod.unknown()),
                            bytecode_contract: zod.string(),
                            order: zod.number(),
                            transpiled: zod.unknown(),
                        })
                    )
                    .optional(),
                name: zod.string().optional(),
                filters: zod
                    .object({
                        source: zod
                            .enum([
                                'events',
                                'internal-events',
                                'person-updates',
                                'data-warehouse-table',
                                'data-warehouse-view',
                            ])
                            .describe(
                                '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                            )
                            .default(hogFunctionsCreateBodyMappingsItemFiltersSourceDefault),
                        actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        bytecode: zod.unknown().optional(),
                        transpiled: zod.unknown().optional(),
                        filter_test_accounts: zod.boolean().optional(),
                        filter_group: zod
                            .unknown()
                            .optional()
                            .describe(
                                'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                            ),
                        bytecode_error: zod.string().optional(),
                        bytecode_contract: zod.string().optional(),
                    })
                    .optional(),
            })
        )
        .nullish()
        .describe('Event-to-destination field mappings. Only for destination and site_destination types.'),
    icon_url: zod.string().nullish().describe("URL for the function's icon displayed in the UI."),
    template_id: zod
        .string()
        .max(hogFunctionsCreateBodyTemplateIdMax)
        .nullish()
        .describe('ID of the template to create this function from.'),
    execution_order: zod
        .number()
        .min(hogFunctionsCreateBodyExecutionOrderMin)
        .max(hogFunctionsCreateBodyExecutionOrderMax)
        .nullish()
        .describe('Execution priority for transformations. Lower values run first.'),
    _create_in_folder: zod.string().optional(),
    base_updated_at: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) you last read. If the stored side is newer, the write fails with 409 instead of overwriting the concurrent edit. Omit to overwrite unconditionally.'
        ),
})

export const hogFunctionsUpdateBodyNameMax = 400

export const hogFunctionsUpdateBodyInputsSchemaItemRequiredDefault = false
export const hogFunctionsUpdateBodyInputsSchemaItemSecretDefault = false
export const hogFunctionsUpdateBodyInputsSchemaItemHiddenDefault = false
export const hogFunctionsUpdateBodyFiltersOneSourceDefault = `events`
export const hogFunctionsUpdateBodyMaskingOneTtlMin = 60
export const hogFunctionsUpdateBodyMaskingOneTtlMax = 86400

export const hogFunctionsUpdateBodyMappingsItemInputsSchemaItemRequiredDefault = false
export const hogFunctionsUpdateBodyMappingsItemInputsSchemaItemSecretDefault = false
export const hogFunctionsUpdateBodyMappingsItemInputsSchemaItemHiddenDefault = false
export const hogFunctionsUpdateBodyMappingsItemFiltersSourceDefault = `events`
export const hogFunctionsUpdateBodyTemplateIdMax = 400

export const hogFunctionsUpdateBodyExecutionOrderMin = 0
export const hogFunctionsUpdateBodyExecutionOrderMax = 32767

export const HogFunctionsUpdateBody = /* @__PURE__ */ zod.object({
    type: zod
        .union([
            zod
                .enum([
                    'destination',
                    'site_destination',
                    'internal_destination',
                    'source_webhook',
                    'warehouse_source_webhook',
                    'site_app',
                    'transformation',
                    'transformation_log',
                    'legacy_destination',
                ])
                .describe(
                    '\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.\n\n\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
        ),
    name: zod.string().max(hogFunctionsUpdateBodyNameMax).nullish().describe('Display name for the function.'),
    description: zod.string().optional().describe('Human-readable description of what this function does.'),
    enabled: zod.boolean().optional().describe('Whether the function is active and processing events.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set to true to archive the function.'),
    hog: zod
        .string()
        .optional()
        .describe('Source code. Hog language for most types; TypeScript for site_destination and site_app.'),
    inputs_schema: zod
        .array(
            zod.object({
                type: zod
                    .enum([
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
                        'non_failure_status_codes',
                        'customer_analytics_account_properties',
                        'customer_analytics_account_relationships',
                        'task_model',
                        'task_repository',
                        'task_mcp_installations',
                        'task_sandbox_environment',
                        'signals_scout',
                        'posthog_survey',
                        'task_skills',
                        'replay_vision_scan',
                    ])
                    .describe(
                        '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                    ),
                key: zod.string(),
                label: zod.string().optional(),
                choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                searchable: zod.boolean().optional(),
                required: zod.boolean().default(hogFunctionsUpdateBodyInputsSchemaItemRequiredDefault),
                default: zod.unknown().optional(),
                secret: zod.boolean().default(hogFunctionsUpdateBodyInputsSchemaItemSecretDefault),
                hidden: zod.boolean().default(hogFunctionsUpdateBodyInputsSchemaItemHiddenDefault),
                description: zod.string().optional(),
                integration: zod.string().optional(),
                integration_key: zod.string().optional(),
                requires_field: zod.string().optional(),
                integration_field: zod.string().optional(),
                requiredScopes: zod.string().optional(),
                templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                auth: zod
                    .object({
                        scheme: zod
                            .enum(['bearer', 'header', 'basic', 'query', 'body'])
                            .describe(
                                '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            )
                            .describe(
                                'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            ),
                        name: zod
                            .string()
                            .optional()
                            .describe('The header or query parameter that holds the credential.'),
                        prefix: zod
                            .string()
                            .optional()
                            .describe("Text the header value starts with, such as 'Token '."),
                        path: zod.string().optional().describe('The dotted path of the JSON body key for scheme body.'),
                        opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                        username_input: zod
                            .string()
                            .optional()
                            .describe('For scheme basic on a secret: the non-secret input that holds the username.'),
                        username_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the username.'
                            ),
                        password_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the password.'
                            ),
                        field: zod
                            .string()
                            .optional()
                            .describe('For an integration: the connection field that holds the credential.'),
                        origins: zod
                            .array(zod.string())
                            .optional()
                            .describe(
                                'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                            ),
                        origin_input: zod
                            .string()
                            .optional()
                            .describe(
                                'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                            ),
                    })
                    .optional()
                    .describe(
                        'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                    ),
            })
        )
        .optional()
        .describe('Schema defining the configurable input parameters for this function.'),
    inputs: zod
        .record(
            zod.string(),
            zod.object({
                value: zod.unknown().optional(),
                templating: zod.enum(['hog', 'liquid']).optional().describe('\* `hog` - hog\n\* `liquid` - liquid'),
                bytecode: zod.array(zod.unknown()),
                bytecode_contract: zod.string(),
                order: zod.number(),
                transpiled: zod.unknown(),
            })
        )
        .optional()
        .describe('Values for each input defined in inputs_schema.'),
    filters: zod
        .object({
            source: zod
                .enum(['events', 'internal-events', 'person-updates', 'data-warehouse-table', 'data-warehouse-view'])
                .describe(
                    '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                )
                .default(hogFunctionsUpdateBodyFiltersOneSourceDefault),
            actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            bytecode: zod.unknown().optional(),
            transpiled: zod.unknown().optional(),
            filter_test_accounts: zod.boolean().optional(),
            filter_group: zod
                .unknown()
                .optional()
                .describe(
                    'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                ),
            bytecode_error: zod.string().optional(),
            bytecode_contract: zod.string().optional(),
        })
        .optional()
        .describe('Event filters that control which events trigger this function.'),
    masking: zod
        .union([
            zod.object({
                ttl: zod
                    .number()
                    .min(hogFunctionsUpdateBodyMaskingOneTtlMin)
                    .max(hogFunctionsUpdateBodyMaskingOneTtlMax)
                    .describe('Time-to-live in seconds for the masking cache (60–86400).'),
                threshold: zod.number().nullish().describe('Optional threshold count before masking applies.'),
                hash: zod.string().describe('Hog expression used to compute the masking hash.'),
                bytecode: zod
                    .unknown()
                    .optional()
                    .describe('Compiled bytecode for the hash expression. Auto-generated.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('PII masking configuration with TTL, threshold, and hash expression.'),
    mappings: zod
        .array(
            zod.object({
                inputs_schema: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum([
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
                                    'non_failure_status_codes',
                                    'customer_analytics_account_properties',
                                    'customer_analytics_account_relationships',
                                    'task_model',
                                    'task_repository',
                                    'task_mcp_installations',
                                    'task_sandbox_environment',
                                    'signals_scout',
                                    'posthog_survey',
                                    'task_skills',
                                    'replay_vision_scan',
                                ])
                                .describe(
                                    '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                                ),
                            key: zod.string(),
                            label: zod.string().optional(),
                            choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                            searchable: zod.boolean().optional(),
                            required: zod
                                .boolean()
                                .default(hogFunctionsUpdateBodyMappingsItemInputsSchemaItemRequiredDefault),
                            default: zod.unknown().optional(),
                            secret: zod
                                .boolean()
                                .default(hogFunctionsUpdateBodyMappingsItemInputsSchemaItemSecretDefault),
                            hidden: zod
                                .boolean()
                                .default(hogFunctionsUpdateBodyMappingsItemInputsSchemaItemHiddenDefault),
                            description: zod.string().optional(),
                            integration: zod.string().optional(),
                            integration_key: zod.string().optional(),
                            requires_field: zod.string().optional(),
                            integration_field: zod.string().optional(),
                            requiredScopes: zod.string().optional(),
                            templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                            auth: zod
                                .object({
                                    scheme: zod
                                        .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                        .describe(
                                            '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        )
                                        .describe(
                                            'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe('The header or query parameter that holds the credential.'),
                                    prefix: zod
                                        .string()
                                        .optional()
                                        .describe("Text the header value starts with, such as 'Token '."),
                                    path: zod
                                        .string()
                                        .optional()
                                        .describe('The dotted path of the JSON body key for scheme body.'),
                                    opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                                    username_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on a secret: the non-secret input that holds the username.'
                                        ),
                                    username_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the username.'
                                        ),
                                    password_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the password.'
                                        ),
                                    field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For an integration: the connection field that holds the credential.'
                                        ),
                                    origins: zod
                                        .array(zod.string())
                                        .optional()
                                        .describe(
                                            'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                        ),
                                    origin_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                        ),
                                })
                                .optional()
                                .describe(
                                    'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                                ),
                        })
                    )
                    .optional(),
                inputs: zod
                    .record(
                        zod.string(),
                        zod.object({
                            value: zod.unknown().optional(),
                            templating: zod
                                .enum(['hog', 'liquid'])
                                .optional()
                                .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                            bytecode: zod.array(zod.unknown()),
                            bytecode_contract: zod.string(),
                            order: zod.number(),
                            transpiled: zod.unknown(),
                        })
                    )
                    .optional(),
                name: zod.string().optional(),
                filters: zod
                    .object({
                        source: zod
                            .enum([
                                'events',
                                'internal-events',
                                'person-updates',
                                'data-warehouse-table',
                                'data-warehouse-view',
                            ])
                            .describe(
                                '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                            )
                            .default(hogFunctionsUpdateBodyMappingsItemFiltersSourceDefault),
                        actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        bytecode: zod.unknown().optional(),
                        transpiled: zod.unknown().optional(),
                        filter_test_accounts: zod.boolean().optional(),
                        filter_group: zod
                            .unknown()
                            .optional()
                            .describe(
                                'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                            ),
                        bytecode_error: zod.string().optional(),
                        bytecode_contract: zod.string().optional(),
                    })
                    .optional(),
            })
        )
        .nullish()
        .describe('Event-to-destination field mappings. Only for destination and site_destination types.'),
    icon_url: zod.string().nullish().describe("URL for the function's icon displayed in the UI."),
    template_id: zod
        .string()
        .max(hogFunctionsUpdateBodyTemplateIdMax)
        .nullish()
        .describe('ID of the template to create this function from.'),
    execution_order: zod
        .number()
        .min(hogFunctionsUpdateBodyExecutionOrderMin)
        .max(hogFunctionsUpdateBodyExecutionOrderMax)
        .nullish()
        .describe('Execution priority for transformations. Lower values run first.'),
    _create_in_folder: zod.string().optional(),
    base_updated_at: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) you last read. If the stored side is newer, the write fails with 409 instead of overwriting the concurrent edit. Omit to overwrite unconditionally.'
        ),
})

export const hogFunctionsPartialUpdateBodyNameMax = 400

export const hogFunctionsPartialUpdateBodyInputsSchemaItemRequiredDefault = false
export const hogFunctionsPartialUpdateBodyInputsSchemaItemSecretDefault = false
export const hogFunctionsPartialUpdateBodyInputsSchemaItemHiddenDefault = false
export const hogFunctionsPartialUpdateBodyFiltersOneSourceDefault = `events`
export const hogFunctionsPartialUpdateBodyMaskingOneTtlMin = 60
export const hogFunctionsPartialUpdateBodyMaskingOneTtlMax = 86400

export const hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemRequiredDefault = false
export const hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemSecretDefault = false
export const hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemHiddenDefault = false
export const hogFunctionsPartialUpdateBodyMappingsItemFiltersSourceDefault = `events`
export const hogFunctionsPartialUpdateBodyTemplateIdMax = 400

export const hogFunctionsPartialUpdateBodyExecutionOrderMin = 0
export const hogFunctionsPartialUpdateBodyExecutionOrderMax = 32767

export const HogFunctionsPartialUpdateBody = /* @__PURE__ */ zod.object({
    type: zod
        .union([
            zod
                .enum([
                    'destination',
                    'site_destination',
                    'internal_destination',
                    'source_webhook',
                    'warehouse_source_webhook',
                    'site_app',
                    'transformation',
                    'transformation_log',
                    'legacy_destination',
                ])
                .describe(
                    '\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.\n\n\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
        ),
    name: zod.string().max(hogFunctionsPartialUpdateBodyNameMax).nullish().describe('Display name for the function.'),
    description: zod.string().optional().describe('Human-readable description of what this function does.'),
    enabled: zod.boolean().optional().describe('Whether the function is active and processing events.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set to true to archive the function.'),
    hog: zod
        .string()
        .optional()
        .describe('Source code. Hog language for most types; TypeScript for site_destination and site_app.'),
    inputs_schema: zod
        .array(
            zod.object({
                type: zod
                    .enum([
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
                        'non_failure_status_codes',
                        'customer_analytics_account_properties',
                        'customer_analytics_account_relationships',
                        'task_model',
                        'task_repository',
                        'task_mcp_installations',
                        'task_sandbox_environment',
                        'signals_scout',
                        'posthog_survey',
                        'task_skills',
                        'replay_vision_scan',
                    ])
                    .describe(
                        '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                    ),
                key: zod.string(),
                label: zod.string().optional(),
                choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                searchable: zod.boolean().optional(),
                required: zod.boolean().default(hogFunctionsPartialUpdateBodyInputsSchemaItemRequiredDefault),
                default: zod.unknown().optional(),
                secret: zod.boolean().default(hogFunctionsPartialUpdateBodyInputsSchemaItemSecretDefault),
                hidden: zod.boolean().default(hogFunctionsPartialUpdateBodyInputsSchemaItemHiddenDefault),
                description: zod.string().optional(),
                integration: zod.string().optional(),
                integration_key: zod.string().optional(),
                requires_field: zod.string().optional(),
                integration_field: zod.string().optional(),
                requiredScopes: zod.string().optional(),
                templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                auth: zod
                    .object({
                        scheme: zod
                            .enum(['bearer', 'header', 'basic', 'query', 'body'])
                            .describe(
                                '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            )
                            .describe(
                                'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            ),
                        name: zod
                            .string()
                            .optional()
                            .describe('The header or query parameter that holds the credential.'),
                        prefix: zod
                            .string()
                            .optional()
                            .describe("Text the header value starts with, such as 'Token '."),
                        path: zod.string().optional().describe('The dotted path of the JSON body key for scheme body.'),
                        opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                        username_input: zod
                            .string()
                            .optional()
                            .describe('For scheme basic on a secret: the non-secret input that holds the username.'),
                        username_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the username.'
                            ),
                        password_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the password.'
                            ),
                        field: zod
                            .string()
                            .optional()
                            .describe('For an integration: the connection field that holds the credential.'),
                        origins: zod
                            .array(zod.string())
                            .optional()
                            .describe(
                                'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                            ),
                        origin_input: zod
                            .string()
                            .optional()
                            .describe(
                                'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                            ),
                    })
                    .optional()
                    .describe(
                        'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                    ),
            })
        )
        .optional()
        .describe('Schema defining the configurable input parameters for this function.'),
    inputs: zod
        .record(
            zod.string(),
            zod.object({
                value: zod.unknown().optional(),
                templating: zod.enum(['hog', 'liquid']).optional().describe('\* `hog` - hog\n\* `liquid` - liquid'),
                bytecode: zod.array(zod.unknown()),
                bytecode_contract: zod.string(),
                order: zod.number(),
                transpiled: zod.unknown(),
            })
        )
        .optional()
        .describe('Values for each input defined in inputs_schema.'),
    filters: zod
        .object({
            source: zod
                .enum(['events', 'internal-events', 'person-updates', 'data-warehouse-table', 'data-warehouse-view'])
                .describe(
                    '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                )
                .default(hogFunctionsPartialUpdateBodyFiltersOneSourceDefault),
            actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            bytecode: zod.unknown().optional(),
            transpiled: zod.unknown().optional(),
            filter_test_accounts: zod.boolean().optional(),
            filter_group: zod
                .unknown()
                .optional()
                .describe(
                    'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                ),
            bytecode_error: zod.string().optional(),
            bytecode_contract: zod.string().optional(),
        })
        .optional()
        .describe('Event filters that control which events trigger this function.'),
    masking: zod
        .union([
            zod.object({
                ttl: zod
                    .number()
                    .min(hogFunctionsPartialUpdateBodyMaskingOneTtlMin)
                    .max(hogFunctionsPartialUpdateBodyMaskingOneTtlMax)
                    .describe('Time-to-live in seconds for the masking cache (60–86400).'),
                threshold: zod.number().nullish().describe('Optional threshold count before masking applies.'),
                hash: zod.string().describe('Hog expression used to compute the masking hash.'),
                bytecode: zod
                    .unknown()
                    .optional()
                    .describe('Compiled bytecode for the hash expression. Auto-generated.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('PII masking configuration with TTL, threshold, and hash expression.'),
    mappings: zod
        .array(
            zod.object({
                inputs_schema: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum([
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
                                    'non_failure_status_codes',
                                    'customer_analytics_account_properties',
                                    'customer_analytics_account_relationships',
                                    'task_model',
                                    'task_repository',
                                    'task_mcp_installations',
                                    'task_sandbox_environment',
                                    'signals_scout',
                                    'posthog_survey',
                                    'task_skills',
                                    'replay_vision_scan',
                                ])
                                .describe(
                                    '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                                ),
                            key: zod.string(),
                            label: zod.string().optional(),
                            choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                            searchable: zod.boolean().optional(),
                            required: zod
                                .boolean()
                                .default(hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemRequiredDefault),
                            default: zod.unknown().optional(),
                            secret: zod
                                .boolean()
                                .default(hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemSecretDefault),
                            hidden: zod
                                .boolean()
                                .default(hogFunctionsPartialUpdateBodyMappingsItemInputsSchemaItemHiddenDefault),
                            description: zod.string().optional(),
                            integration: zod.string().optional(),
                            integration_key: zod.string().optional(),
                            requires_field: zod.string().optional(),
                            integration_field: zod.string().optional(),
                            requiredScopes: zod.string().optional(),
                            templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                            auth: zod
                                .object({
                                    scheme: zod
                                        .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                        .describe(
                                            '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        )
                                        .describe(
                                            'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe('The header or query parameter that holds the credential.'),
                                    prefix: zod
                                        .string()
                                        .optional()
                                        .describe("Text the header value starts with, such as 'Token '."),
                                    path: zod
                                        .string()
                                        .optional()
                                        .describe('The dotted path of the JSON body key for scheme body.'),
                                    opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                                    username_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on a secret: the non-secret input that holds the username.'
                                        ),
                                    username_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the username.'
                                        ),
                                    password_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the password.'
                                        ),
                                    field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For an integration: the connection field that holds the credential.'
                                        ),
                                    origins: zod
                                        .array(zod.string())
                                        .optional()
                                        .describe(
                                            'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                        ),
                                    origin_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                        ),
                                })
                                .optional()
                                .describe(
                                    'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                                ),
                        })
                    )
                    .optional(),
                inputs: zod
                    .record(
                        zod.string(),
                        zod.object({
                            value: zod.unknown().optional(),
                            templating: zod
                                .enum(['hog', 'liquid'])
                                .optional()
                                .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                            bytecode: zod.array(zod.unknown()),
                            bytecode_contract: zod.string(),
                            order: zod.number(),
                            transpiled: zod.unknown(),
                        })
                    )
                    .optional(),
                name: zod.string().optional(),
                filters: zod
                    .object({
                        source: zod
                            .enum([
                                'events',
                                'internal-events',
                                'person-updates',
                                'data-warehouse-table',
                                'data-warehouse-view',
                            ])
                            .describe(
                                '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                            )
                            .default(hogFunctionsPartialUpdateBodyMappingsItemFiltersSourceDefault),
                        actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        bytecode: zod.unknown().optional(),
                        transpiled: zod.unknown().optional(),
                        filter_test_accounts: zod.boolean().optional(),
                        filter_group: zod
                            .unknown()
                            .optional()
                            .describe(
                                'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                            ),
                        bytecode_error: zod.string().optional(),
                        bytecode_contract: zod.string().optional(),
                    })
                    .optional(),
            })
        )
        .nullish()
        .describe('Event-to-destination field mappings. Only for destination and site_destination types.'),
    icon_url: zod.string().nullish().describe("URL for the function's icon displayed in the UI."),
    template_id: zod
        .string()
        .max(hogFunctionsPartialUpdateBodyTemplateIdMax)
        .nullish()
        .describe('ID of the template to create this function from.'),
    execution_order: zod
        .number()
        .min(hogFunctionsPartialUpdateBodyExecutionOrderMin)
        .max(hogFunctionsPartialUpdateBodyExecutionOrderMax)
        .nullish()
        .describe('Execution priority for transformations. Lower values run first.'),
    _create_in_folder: zod.string().optional(),
    base_updated_at: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) you last read. If the stored side is newer, the write fails with 409 instead of overwriting the concurrent edit. Omit to overwrite unconditionally.'
        ),
})

export const hogFunctionsEnableBackfillsCreateBodyNameMax = 400

export const hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemRequiredDefault = false
export const hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemSecretDefault = false
export const hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemHiddenDefault = false
export const hogFunctionsEnableBackfillsCreateBodyFiltersOneSourceDefault = `events`
export const hogFunctionsEnableBackfillsCreateBodyMaskingOneTtlMin = 60
export const hogFunctionsEnableBackfillsCreateBodyMaskingOneTtlMax = 86400

export const hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemRequiredDefault = false
export const hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemSecretDefault = false
export const hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemHiddenDefault = false
export const hogFunctionsEnableBackfillsCreateBodyMappingsItemFiltersSourceDefault = `events`
export const hogFunctionsEnableBackfillsCreateBodyTemplateIdMax = 400

export const hogFunctionsEnableBackfillsCreateBodyExecutionOrderMin = 0
export const hogFunctionsEnableBackfillsCreateBodyExecutionOrderMax = 32767

export const HogFunctionsEnableBackfillsCreateBody = /* @__PURE__ */ zod.object({
    type: zod
        .union([
            zod
                .enum([
                    'destination',
                    'site_destination',
                    'internal_destination',
                    'source_webhook',
                    'warehouse_source_webhook',
                    'site_app',
                    'transformation',
                    'transformation_log',
                    'legacy_destination',
                ])
                .describe(
                    '\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.\n\n\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
        ),
    name: zod
        .string()
        .max(hogFunctionsEnableBackfillsCreateBodyNameMax)
        .nullish()
        .describe('Display name for the function.'),
    description: zod.string().optional().describe('Human-readable description of what this function does.'),
    enabled: zod.boolean().optional().describe('Whether the function is active and processing events.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set to true to archive the function.'),
    hog: zod
        .string()
        .optional()
        .describe('Source code. Hog language for most types; TypeScript for site_destination and site_app.'),
    inputs_schema: zod
        .array(
            zod.object({
                type: zod
                    .enum([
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
                        'non_failure_status_codes',
                        'customer_analytics_account_properties',
                        'customer_analytics_account_relationships',
                        'task_model',
                        'task_repository',
                        'task_mcp_installations',
                        'task_sandbox_environment',
                        'signals_scout',
                        'posthog_survey',
                        'task_skills',
                        'replay_vision_scan',
                    ])
                    .describe(
                        '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                    ),
                key: zod.string(),
                label: zod.string().optional(),
                choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                searchable: zod.boolean().optional(),
                required: zod.boolean().default(hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemRequiredDefault),
                default: zod.unknown().optional(),
                secret: zod.boolean().default(hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemSecretDefault),
                hidden: zod.boolean().default(hogFunctionsEnableBackfillsCreateBodyInputsSchemaItemHiddenDefault),
                description: zod.string().optional(),
                integration: zod.string().optional(),
                integration_key: zod.string().optional(),
                requires_field: zod.string().optional(),
                integration_field: zod.string().optional(),
                requiredScopes: zod.string().optional(),
                templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                auth: zod
                    .object({
                        scheme: zod
                            .enum(['bearer', 'header', 'basic', 'query', 'body'])
                            .describe(
                                '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            )
                            .describe(
                                'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                            ),
                        name: zod
                            .string()
                            .optional()
                            .describe('The header or query parameter that holds the credential.'),
                        prefix: zod
                            .string()
                            .optional()
                            .describe("Text the header value starts with, such as 'Token '."),
                        path: zod.string().optional().describe('The dotted path of the JSON body key for scheme body.'),
                        opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                        username_input: zod
                            .string()
                            .optional()
                            .describe('For scheme basic on a secret: the non-secret input that holds the username.'),
                        username_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the username.'
                            ),
                        password_field: zod
                            .string()
                            .optional()
                            .describe(
                                'For scheme basic on an integration: the connection field that holds the password.'
                            ),
                        field: zod
                            .string()
                            .optional()
                            .describe('For an integration: the connection field that holds the credential.'),
                        origins: zod
                            .array(zod.string())
                            .optional()
                            .describe(
                                'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                            ),
                        origin_input: zod
                            .string()
                            .optional()
                            .describe(
                                'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                            ),
                    })
                    .optional()
                    .describe(
                        'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                    ),
            })
        )
        .optional()
        .describe('Schema defining the configurable input parameters for this function.'),
    inputs: zod
        .record(
            zod.string(),
            zod.object({
                value: zod.unknown().optional(),
                templating: zod.enum(['hog', 'liquid']).optional().describe('\* `hog` - hog\n\* `liquid` - liquid'),
                bytecode: zod.array(zod.unknown()),
                bytecode_contract: zod.string(),
                order: zod.number(),
                transpiled: zod.unknown(),
            })
        )
        .optional()
        .describe('Values for each input defined in inputs_schema.'),
    filters: zod
        .object({
            source: zod
                .enum(['events', 'internal-events', 'person-updates', 'data-warehouse-table', 'data-warehouse-view'])
                .describe(
                    '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                )
                .default(hogFunctionsEnableBackfillsCreateBodyFiltersOneSourceDefault),
            actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
            bytecode: zod.unknown().optional(),
            transpiled: zod.unknown().optional(),
            filter_test_accounts: zod.boolean().optional(),
            filter_group: zod
                .unknown()
                .optional()
                .describe(
                    'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                ),
            bytecode_error: zod.string().optional(),
            bytecode_contract: zod.string().optional(),
        })
        .optional()
        .describe('Event filters that control which events trigger this function.'),
    masking: zod
        .union([
            zod.object({
                ttl: zod
                    .number()
                    .min(hogFunctionsEnableBackfillsCreateBodyMaskingOneTtlMin)
                    .max(hogFunctionsEnableBackfillsCreateBodyMaskingOneTtlMax)
                    .describe('Time-to-live in seconds for the masking cache (60–86400).'),
                threshold: zod.number().nullish().describe('Optional threshold count before masking applies.'),
                hash: zod.string().describe('Hog expression used to compute the masking hash.'),
                bytecode: zod
                    .unknown()
                    .optional()
                    .describe('Compiled bytecode for the hash expression. Auto-generated.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('PII masking configuration with TTL, threshold, and hash expression.'),
    mappings: zod
        .array(
            zod.object({
                inputs_schema: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum([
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
                                    'non_failure_status_codes',
                                    'customer_analytics_account_properties',
                                    'customer_analytics_account_relationships',
                                    'task_model',
                                    'task_repository',
                                    'task_mcp_installations',
                                    'task_sandbox_environment',
                                    'signals_scout',
                                    'posthog_survey',
                                    'task_skills',
                                    'replay_vision_scan',
                                ])
                                .describe(
                                    '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                                ),
                            key: zod.string(),
                            label: zod.string().optional(),
                            choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                            searchable: zod.boolean().optional(),
                            required: zod
                                .boolean()
                                .default(
                                    hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemRequiredDefault
                                ),
                            default: zod.unknown().optional(),
                            secret: zod
                                .boolean()
                                .default(
                                    hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemSecretDefault
                                ),
                            hidden: zod
                                .boolean()
                                .default(
                                    hogFunctionsEnableBackfillsCreateBodyMappingsItemInputsSchemaItemHiddenDefault
                                ),
                            description: zod.string().optional(),
                            integration: zod.string().optional(),
                            integration_key: zod.string().optional(),
                            requires_field: zod.string().optional(),
                            integration_field: zod.string().optional(),
                            requiredScopes: zod.string().optional(),
                            templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                            auth: zod
                                .object({
                                    scheme: zod
                                        .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                        .describe(
                                            '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        )
                                        .describe(
                                            'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe('The header or query parameter that holds the credential.'),
                                    prefix: zod
                                        .string()
                                        .optional()
                                        .describe("Text the header value starts with, such as 'Token '."),
                                    path: zod
                                        .string()
                                        .optional()
                                        .describe('The dotted path of the JSON body key for scheme body.'),
                                    opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                                    username_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on a secret: the non-secret input that holds the username.'
                                        ),
                                    username_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the username.'
                                        ),
                                    password_field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For scheme basic on an integration: the connection field that holds the password.'
                                        ),
                                    field: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For an integration: the connection field that holds the credential.'
                                        ),
                                    origins: zod
                                        .array(zod.string())
                                        .optional()
                                        .describe(
                                            'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                        ),
                                    origin_input: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                        ),
                                })
                                .optional()
                                .describe(
                                    'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                                ),
                        })
                    )
                    .optional(),
                inputs: zod
                    .record(
                        zod.string(),
                        zod.object({
                            value: zod.unknown().optional(),
                            templating: zod
                                .enum(['hog', 'liquid'])
                                .optional()
                                .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                            bytecode: zod.array(zod.unknown()),
                            bytecode_contract: zod.string(),
                            order: zod.number(),
                            transpiled: zod.unknown(),
                        })
                    )
                    .optional(),
                name: zod.string().optional(),
                filters: zod
                    .object({
                        source: zod
                            .enum([
                                'events',
                                'internal-events',
                                'person-updates',
                                'data-warehouse-table',
                                'data-warehouse-view',
                            ])
                            .describe(
                                '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                            )
                            .default(hogFunctionsEnableBackfillsCreateBodyMappingsItemFiltersSourceDefault),
                        actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        bytecode: zod.unknown().optional(),
                        transpiled: zod.unknown().optional(),
                        filter_test_accounts: zod.boolean().optional(),
                        filter_group: zod
                            .unknown()
                            .optional()
                            .describe(
                                'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                            ),
                        bytecode_error: zod.string().optional(),
                        bytecode_contract: zod.string().optional(),
                    })
                    .optional(),
            })
        )
        .nullish()
        .describe('Event-to-destination field mappings. Only for destination and site_destination types.'),
    icon_url: zod.string().nullish().describe("URL for the function's icon displayed in the UI."),
    template_id: zod
        .string()
        .max(hogFunctionsEnableBackfillsCreateBodyTemplateIdMax)
        .nullish()
        .describe('ID of the template to create this function from.'),
    execution_order: zod
        .number()
        .min(hogFunctionsEnableBackfillsCreateBodyExecutionOrderMin)
        .max(hogFunctionsEnableBackfillsCreateBodyExecutionOrderMax)
        .nullish()
        .describe('Execution priority for transformations. Lower values run first.'),
    _create_in_folder: zod.string().optional(),
    base_updated_at: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) you last read. If the stored side is newer, the write fails with 409 instead of overwriting the concurrent edit. Omit to overwrite unconditionally.'
        ),
})

export const hogFunctionsInvocationsCreateBodyConfigurationOneNameMax = 400

export const hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneDistinctIdMax = 200

export const hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneFirstNameMax = 150

export const hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneLastNameMax = 150

export const hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneEmailMax = 254

export const hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemRequiredDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemSecretDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemHiddenDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneFiltersOneSourceDefault = `events`
export const hogFunctionsInvocationsCreateBodyConfigurationOneMaskingOneTtlMin = 60
export const hogFunctionsInvocationsCreateBodyConfigurationOneMaskingOneTtlMax = 86400

export const hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemRequiredDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemSecretDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemHiddenDefault = false
export const hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemFiltersSourceDefault = `events`
export const hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneNameMax = 400

export const hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneCodeLanguageMax = 20

export const hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneTypeMax = 50

export const hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneStatusMax = 20

export const hogFunctionsInvocationsCreateBodyConfigurationOneTemplateIdMax = 400

export const hogFunctionsInvocationsCreateBodyConfigurationOneExecutionOrderMin = 0
export const hogFunctionsInvocationsCreateBodyConfigurationOneExecutionOrderMax = 32767

export const hogFunctionsInvocationsCreateBodyUseDraftDefault = false
export const hogFunctionsInvocationsCreateBodyMockAsyncFunctionsDefault = true

export const HogFunctionsInvocationsCreateBody = /* @__PURE__ */ zod.object({
    configuration: zod
        .object({
            id: zod.uuid(),
            type: zod
                .union([
                    zod
                        .enum([
                            'destination',
                            'site_destination',
                            'internal_destination',
                            'source_webhook',
                            'warehouse_source_webhook',
                            'site_app',
                            'transformation',
                            'transformation_log',
                            'legacy_destination',
                        ])
                        .describe(
                            '\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                        ),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.\n\n\* `destination` - Destination\n\* `site_destination` - Site Destination\n\* `internal_destination` - Internal Destination\n\* `source_webhook` - Source Webhook\n\* `warehouse_source_webhook` - Warehouse Source Webhook\n\* `site_app` - Site App\n\* `transformation` - Transformation\n\* `transformation_log` - Transformation Log\n\* `legacy_destination` - Legacy Destination'
                ),
            name: zod
                .string()
                .max(hogFunctionsInvocationsCreateBodyConfigurationOneNameMax)
                .nullish()
                .describe('Display name for the function.'),
            description: zod.string().optional().describe('Human-readable description of what this function does.'),
            created_at: zod.iso.datetime({ offset: true }),
            created_by: zod.object({
                id: zod.number(),
                uuid: zod.uuid(),
                distinct_id: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneDistinctIdMax)
                    .nullish(),
                type: zod
                    .enum(['human', 'service_account'])
                    .describe('\* `human` - Human\n\* `service_account` - Service account')
                    .describe(
                        'Whether this user is a human or a service account.\n\n\* `human` - Human\n\* `service_account` - Service account'
                    ),
                first_name: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneFirstNameMax)
                    .optional(),
                last_name: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneLastNameMax)
                    .optional(),
                email: zod.email().max(hogFunctionsInvocationsCreateBodyConfigurationOneCreatedByOneEmailMax),
                is_email_verified: zod.boolean().nullish(),
                hedgehog_config: zod.record(zod.string(), zod.unknown()).nullable(),
                role_at_organization: zod
                    .union([
                        zod
                            .enum([
                                'engineering',
                                'data',
                                'product',
                                'founder',
                                'leadership',
                                'marketing',
                                'sales',
                                'student',
                                'other',
                            ])
                            .describe(
                                '\* `engineering` - Engineering\n\* `data` - Data\n\* `product` - Product Management\n\* `founder` - Founder\n\* `leadership` - Leadership\n\* `marketing` - Marketing\n\* `sales` - Sales \/ Success\n\* `student` - Student\n\* `other` - Other'
                            ),
                        zod.enum(['']),
                        zod.null(),
                    ])
                    .optional(),
            }),
            updated_at: zod.iso.datetime({ offset: true }),
            enabled: zod.boolean().optional().describe('Whether the function is active and processing events.'),
            deleted: zod.boolean().optional().describe('Soft-delete flag. Set to true to archive the function.'),
            hog: zod
                .string()
                .optional()
                .describe('Source code. Hog language for most types; TypeScript for site_destination and site_app.'),
            bytecode: zod.unknown(),
            transpiled: zod.string().nullable(),
            inputs_schema: zod
                .array(
                    zod.object({
                        type: zod
                            .enum([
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
                                'non_failure_status_codes',
                                'customer_analytics_account_properties',
                                'customer_analytics_account_relationships',
                                'task_model',
                                'task_repository',
                                'task_mcp_installations',
                                'task_sandbox_environment',
                                'signals_scout',
                                'posthog_survey',
                                'task_skills',
                                'replay_vision_scan',
                            ])
                            .describe(
                                '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                            ),
                        key: zod.string(),
                        label: zod.string().optional(),
                        choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                        searchable: zod.boolean().optional(),
                        required: zod
                            .boolean()
                            .default(hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemRequiredDefault),
                        default: zod.unknown().optional(),
                        secret: zod
                            .boolean()
                            .default(hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemSecretDefault),
                        hidden: zod
                            .boolean()
                            .default(hogFunctionsInvocationsCreateBodyConfigurationOneInputsSchemaItemHiddenDefault),
                        description: zod.string().optional(),
                        integration: zod.string().optional(),
                        integration_key: zod.string().optional(),
                        requires_field: zod.string().optional(),
                        integration_field: zod.string().optional(),
                        requiredScopes: zod.string().optional(),
                        templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                        auth: zod
                            .object({
                                scheme: zod
                                    .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                    .describe(
                                        '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                    )
                                    .describe(
                                        'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                    ),
                                name: zod
                                    .string()
                                    .optional()
                                    .describe('The header or query parameter that holds the credential.'),
                                prefix: zod
                                    .string()
                                    .optional()
                                    .describe("Text the header value starts with, such as 'Token '."),
                                path: zod
                                    .string()
                                    .optional()
                                    .describe('The dotted path of the JSON body key for scheme body.'),
                                opt_in: zod.boolean().optional().describe('Must be true for scheme query or body.'),
                                username_input: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        'For scheme basic on a secret: the non-secret input that holds the username.'
                                    ),
                                username_field: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        'For scheme basic on an integration: the connection field that holds the username.'
                                    ),
                                password_field: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        'For scheme basic on an integration: the connection field that holds the password.'
                                    ),
                                field: zod
                                    .string()
                                    .optional()
                                    .describe('For an integration: the connection field that holds the credential.'),
                                origins: zod
                                    .array(zod.string())
                                    .optional()
                                    .describe(
                                        'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                    ),
                                origin_input: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                    ),
                            })
                            .optional()
                            .describe(
                                'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                            ),
                    })
                )
                .optional()
                .describe('Schema defining the configurable input parameters for this function.'),
            inputs: zod
                .record(
                    zod.string(),
                    zod.object({
                        value: zod.unknown().optional(),
                        templating: zod
                            .enum(['hog', 'liquid'])
                            .optional()
                            .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                        bytecode: zod.array(zod.unknown()),
                        bytecode_contract: zod.string(),
                        order: zod.number(),
                        transpiled: zod.unknown(),
                    })
                )
                .optional()
                .describe('Values for each input defined in inputs_schema.'),
            filters: zod
                .object({
                    source: zod
                        .enum([
                            'events',
                            'internal-events',
                            'person-updates',
                            'data-warehouse-table',
                            'data-warehouse-view',
                        ])
                        .describe(
                            '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                        )
                        .default(hogFunctionsInvocationsCreateBodyConfigurationOneFiltersOneSourceDefault),
                    actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                    events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                    data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                    properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                    bytecode: zod.unknown().optional(),
                    transpiled: zod.unknown().optional(),
                    filter_test_accounts: zod.boolean().optional(),
                    filter_group: zod
                        .unknown()
                        .optional()
                        .describe(
                            'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                        ),
                    bytecode_error: zod.string().optional(),
                    bytecode_contract: zod.string().optional(),
                })
                .optional()
                .describe('Event filters that control which events trigger this function.'),
            masking: zod
                .union([
                    zod.object({
                        ttl: zod
                            .number()
                            .min(hogFunctionsInvocationsCreateBodyConfigurationOneMaskingOneTtlMin)
                            .max(hogFunctionsInvocationsCreateBodyConfigurationOneMaskingOneTtlMax)
                            .describe('Time-to-live in seconds for the masking cache (60–86400).'),
                        threshold: zod.number().nullish().describe('Optional threshold count before masking applies.'),
                        hash: zod.string().describe('Hog expression used to compute the masking hash.'),
                        bytecode: zod
                            .unknown()
                            .optional()
                            .describe('Compiled bytecode for the hash expression. Auto-generated.'),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe('PII masking configuration with TTL, threshold, and hash expression.'),
            mappings: zod
                .array(
                    zod.object({
                        inputs_schema: zod
                            .array(
                                zod.object({
                                    type: zod
                                        .enum([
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
                                            'non_failure_status_codes',
                                            'customer_analytics_account_properties',
                                            'customer_analytics_account_relationships',
                                            'task_model',
                                            'task_repository',
                                            'task_mcp_installations',
                                            'task_sandbox_environment',
                                            'signals_scout',
                                            'posthog_survey',
                                            'task_skills',
                                            'replay_vision_scan',
                                        ])
                                        .describe(
                                            '\* `string` - string\n\* `number` - number\n\* `boolean` - boolean\n\* `dictionary` - dictionary\n\* `choice` - choice\n\* `json` - json\n\* `integration` - integration\n\* `integration_multi` - integration_multi\n\* `integration_field` - integration_field\n\* `email` - email\n\* `native_email` - native_email\n\* `posthog_assignee` - posthog_assignee\n\* `posthog_ticket_tags` - posthog_ticket_tags\n\* `posthog_business_hours` - posthog_business_hours\n\* `non_failure_status_codes` - non_failure_status_codes\n\* `customer_analytics_account_properties` - customer_analytics_account_properties\n\* `customer_analytics_account_relationships` - customer_analytics_account_relationships\n\* `task_model` - task_model\n\* `task_repository` - task_repository\n\* `task_mcp_installations` - task_mcp_installations\n\* `task_sandbox_environment` - task_sandbox_environment\n\* `signals_scout` - signals_scout\n\* `posthog_survey` - posthog_survey\n\* `task_skills` - task_skills\n\* `replay_vision_scan` - replay_vision_scan'
                                        ),
                                    key: zod.string(),
                                    label: zod.string().optional(),
                                    choices: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                    searchable: zod.boolean().optional(),
                                    required: zod
                                        .boolean()
                                        .default(
                                            hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemRequiredDefault
                                        ),
                                    default: zod.unknown().optional(),
                                    secret: zod
                                        .boolean()
                                        .default(
                                            hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemSecretDefault
                                        ),
                                    hidden: zod
                                        .boolean()
                                        .default(
                                            hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemInputsSchemaItemHiddenDefault
                                        ),
                                    description: zod.string().optional(),
                                    integration: zod.string().optional(),
                                    integration_key: zod.string().optional(),
                                    requires_field: zod.string().optional(),
                                    integration_field: zod.string().optional(),
                                    requiredScopes: zod.string().optional(),
                                    templating: zod.union([zod.boolean(), zod.enum(['hog', 'liquid'])]).optional(),
                                    auth: zod
                                        .object({
                                            scheme: zod
                                                .enum(['bearer', 'header', 'basic', 'query', 'body'])
                                                .describe(
                                                    '\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                                )
                                                .describe(
                                                    'Where the worker puts the credential. query and body need opt_in.\n\n\* `bearer` - bearer\n\* `header` - header\n\* `basic` - basic\n\* `query` - query\n\* `body` - body'
                                                ),
                                            name: zod
                                                .string()
                                                .optional()
                                                .describe('The header or query parameter that holds the credential.'),
                                            prefix: zod
                                                .string()
                                                .optional()
                                                .describe("Text the header value starts with, such as 'Token '."),
                                            path: zod
                                                .string()
                                                .optional()
                                                .describe('The dotted path of the JSON body key for scheme body.'),
                                            opt_in: zod
                                                .boolean()
                                                .optional()
                                                .describe('Must be true for scheme query or body.'),
                                            username_input: zod
                                                .string()
                                                .optional()
                                                .describe(
                                                    'For scheme basic on a secret: the non-secret input that holds the username.'
                                                ),
                                            username_field: zod
                                                .string()
                                                .optional()
                                                .describe(
                                                    'For scheme basic on an integration: the connection field that holds the username.'
                                                ),
                                            password_field: zod
                                                .string()
                                                .optional()
                                                .describe(
                                                    'For scheme basic on an integration: the connection field that holds the password.'
                                                ),
                                            field: zod
                                                .string()
                                                .optional()
                                                .describe(
                                                    'For an integration: the connection field that holds the credential.'
                                                ),
                                            origins: zod
                                                .array(zod.string())
                                                .optional()
                                                .describe(
                                                    'For a secret: the origins, such as https:\/\/api.example.com, the secret may be sent to.'
                                                ),
                                            origin_input: zod
                                                .string()
                                                .optional()
                                                .describe(
                                                    'For a secret: the URL input whose origin, when the secret is typed, becomes the only allowed origin.'
                                                ),
                                        })
                                        .optional()
                                        .describe(
                                            'How the worker applies this credential to a fetch that passes the input as `auth`. Code never reads the value.'
                                        ),
                                })
                            )
                            .optional(),
                        inputs: zod
                            .record(
                                zod.string(),
                                zod.object({
                                    value: zod.unknown().optional(),
                                    templating: zod
                                        .enum(['hog', 'liquid'])
                                        .optional()
                                        .describe('\* `hog` - hog\n\* `liquid` - liquid'),
                                    bytecode: zod.array(zod.unknown()),
                                    bytecode_contract: zod.string(),
                                    order: zod.number(),
                                    transpiled: zod.unknown(),
                                })
                            )
                            .optional(),
                        name: zod.string().optional(),
                        filters: zod
                            .object({
                                source: zod
                                    .enum([
                                        'events',
                                        'internal-events',
                                        'person-updates',
                                        'data-warehouse-table',
                                        'data-warehouse-view',
                                    ])
                                    .describe(
                                        '\* `events` - events\n\* `internal-events` - internal-events\n\* `person-updates` - person-updates\n\* `data-warehouse-table` - data-warehouse-table\n\* `data-warehouse-view` - data-warehouse-view'
                                    )
                                    .default(
                                        hogFunctionsInvocationsCreateBodyConfigurationOneMappingsItemFiltersSourceDefault
                                    ),
                                actions: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                events: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                data_warehouse: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                properties: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                bytecode: zod.unknown().optional(),
                                transpiled: zod.unknown().optional(),
                                filter_test_accounts: zod.boolean().optional(),
                                filter_group: zod
                                    .unknown()
                                    .optional()
                                    .describe(
                                        'Log transformations only. An AND\/OR tree of log property filters; only matching records are transformed.'
                                    ),
                                bytecode_error: zod.string().optional(),
                                bytecode_contract: zod.string().optional(),
                            })
                            .optional(),
                    })
                )
                .nullish()
                .describe('Event-to-destination field mappings. Only for destination and site_destination types.'),
            icon_url: zod.string().nullish().describe("URL for the function's icon displayed in the UI."),
            template: zod.object({
                id: zod.string().describe("Unique template identifier (e.g. 'template-slack')."),
                name: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneNameMax)
                    .describe('Display name of the template.'),
                description: zod.string().nullish().describe('What this template does.'),
                code: zod.string().describe('Source code of the template.'),
                code_language: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneCodeLanguageMax)
                    .optional()
                    .describe("Programming language: 'hog' or 'javascript'."),
                inputs_schema: zod
                    .unknown()
                    .describe('Schema defining configurable inputs for functions created from this template.'),
                type: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneTypeMax)
                    .describe('Function type this template creates.'),
                status: zod
                    .string()
                    .max(hogFunctionsInvocationsCreateBodyConfigurationOneTemplateOneStatusMax)
                    .optional()
                    .describe('Lifecycle status: alpha, beta, stable, deprecated, or hidden.'),
                category: zod.unknown().optional().describe('Category tags for organizing templates.'),
                free: zod.boolean().optional().describe('Whether available on free plans.'),
                icon_url: zod.string().nullish().describe("URL for the template's icon."),
                filters: zod.unknown().optional().describe('Default event filters.'),
                masking: zod.unknown().optional().describe('Default PII masking configuration.'),
                mapping_templates: zod
                    .array(
                        zod.object({
                            name: zod.string().describe('Name of this mapping template.'),
                            include_by_default: zod
                                .boolean()
                                .nullish()
                                .describe('Whether this mapping is enabled by default.'),
                            use_all_events_by_default: zod
                                .boolean()
                                .nullish()
                                .describe(
                                    'Whether this mapping should match all events by default, hiding the event filter UI.'
                                ),
                            filters: zod.unknown().optional().describe('Event filters specific to this mapping.'),
                            inputs: zod.unknown().optional().describe('Input values specific to this mapping.'),
                            inputs_schema: zod
                                .unknown()
                                .optional()
                                .describe('Additional input schema fields specific to this mapping.'),
                        })
                    )
                    .nullish()
                    .describe('Pre-defined mapping configurations for destination templates.'),
            }),
            template_id: zod
                .string()
                .max(hogFunctionsInvocationsCreateBodyConfigurationOneTemplateIdMax)
                .nullish()
                .describe('ID of the template to create this function from.'),
            status: zod.union([
                zod.object({
                    state: zod
                        .union([
                            zod.literal(0),
                            zod.literal(1),
                            zod.literal(2),
                            zod.literal(3),
                            zod.literal(11),
                            zod.literal(12),
                        ])
                        .describe('\* `0` - 0\n\* `1` - 1\n\* `2` - 2\n\* `3` - 3\n\* `11` - 11\n\* `12` - 12'),
                    tokens: zod.number(),
                }),
                zod.null(),
            ]),
            execution_order: zod
                .number()
                .min(hogFunctionsInvocationsCreateBodyConfigurationOneExecutionOrderMin)
                .max(hogFunctionsInvocationsCreateBodyConfigurationOneExecutionOrderMax)
                .nullish()
                .describe('Execution priority for transformations. Lower values run first.'),
            _create_in_folder: zod.string().optional(),
            batch_export_id: zod.uuid().nullable(),
            search_match_type: zod
                .union([zod.enum(['exact', 'similar']), zod.null()])
                .describe(
                    'How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`.'
                ),
            version: zod
                .number()
                .describe('Incremented every time the live config changes. See the revisions endpoint.'),
            draft: zod
                .unknown()
                .describe(
                    'Config staged for review but not live yet: a full snapshot of hog, inputs_schema, inputs, filters, mappings and masking. Null when nothing is staged. Publish or discard it to clear.'
                ),
            draft_updated_at: zod.iso
                .datetime({ offset: true })
                .nullable()
                .describe('When config was last staged for review, or null when nothing is staged.'),
            base_updated_at: zod.iso
                .datetime({ offset: true })
                .optional()
                .describe(
                    'Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) you last read. If the stored side is newer, the write fails with 409 instead of overwriting the concurrent edit. Omit to overwrite unconditionally.'
                ),
        })
        .optional()
        .describe(
            'Function configuration to test. Omit it to test the saved function, or set use_draft to test its staged draft.'
        ),
    use_draft: zod
        .boolean()
        .default(hogFunctionsInvocationsCreateBodyUseDraftDefault)
        .describe(
            "Test the function's staged draft instead of passing a configuration. Staged secret inputs are used; secrets the draft doesn't change fall back to the live values. 400 when nothing is staged."
        ),
    globals: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe('Mock global variables available during test invocation.'),
    clickhouse_event: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe('Mock ClickHouse event data to test the function with.'),
    mock_async_functions: zod
        .boolean()
        .default(hogFunctionsInvocationsCreateBodyMockAsyncFunctionsDefault)
        .describe('When true (default), async functions like fetch() are simulated.'),
    invocation_id: zod.string().nullish().describe('Optional invocation ID for correlation.'),
})

export const hogFunctionsPublishCreateBodyConfirmDefault = false

export const HogFunctionsPublishCreateBody = /* @__PURE__ */ zod.object({
    confirm: zod
        .boolean()
        .default(hogFunctionsPublishCreateBodyConfirmDefault)
        .describe(
            'False (default) previews the publish: returns which config fields would change without changing anything. True applies the staged draft to the live function.'
        ),
    confirm_token: zod
        .string()
        .optional()
        .describe(
            'From the preview response, and required when confirm=true on an enabled function. Expires after 15 minutes, and any edit to the draft or the live config invalidates it (409), so you always publish the exact draft you previewed.'
        ),
})

/**
 * Rerun past invocations of this hog function from their stored payloads.
 *
 * The CDP worker reads matching rows from the `hog_invocation_results`
 * ClickHouse table, rehydrates the invocation from the stored
 * `invocation_globals`, and re-enqueues onto cyclotron. Each rerun
 * run reuses the original `invocation_id` with `is_retry=1` set on the
 * new lifecycle row so the UI can surface that it was a rerun.
 *
 * Only types a cyclotron worker executes (`TYPES_THAT_CAN_RERUN`) can be
 * rerun: rerun re-enqueues onto the cyclotron hog queue, and other types
 * run elsewhere (source webhooks inline in the cdp-api HTTP handler,
 * transformations during ingestion, `site_*` transpiled to client-side
 * JS). A re-enqueued invocation of one of those would never drain and
 * wedges the partition, so a rerun of a non-rerunnable type is rejected
 * with a 400 here. A disabled function is rejected the same way: the
 * worker skips its invocations, so the rerun could never execute.
 *
 * Because rerun replays historical event/person/group data, it requires
 * `person:read` and `group:read` on top of `hog_function:write`.
 */
export const hogFunctionsRerunCreateBodyFilterOneErrorMessageContainsMax = 200

export const hogFunctionsRerunCreateBodyFilterOneMaxAttemptsMax = 255

export const hogFunctionsRerunCreateBodyFilterOneMaxCountMax = 10000

export const hogFunctionsRerunCreateBodyFilterOneInvocationIdsMax = 10000

export const HogFunctionsRerunCreateBody = /* @__PURE__ */ zod
    .object({
        filter: zod
            .object({
                window_start: zod.iso
                    .datetime({ offset: true })
                    .describe('Inclusive lower bound on `scheduled_at` (UTC).'),
                window_end: zod.iso
                    .datetime({ offset: true })
                    .describe('Exclusive upper bound on `scheduled_at` (UTC).'),
                status: zod
                    .array(
                        zod
                            .enum(['running', 'succeeded', 'failed', 'canceled'])
                            .describe(
                                '\* `running` - running\n\* `succeeded` - succeeded\n\* `failed` - failed\n\* `canceled` - canceled'
                            )
                    )
                    .optional()
                    .describe("Restrict to invocations whose latest status is one of these. Defaults to ['failed']."),
                error_kind: zod
                    .array(zod.string())
                    .optional()
                    .describe(
                        "Restrict to invocations whose error_kind matches one of these (e.g. 'http_5xx', 'timeout')."
                    ),
                error_message_contains: zod
                    .string()
                    .max(hogFunctionsRerunCreateBodyFilterOneErrorMessageContainsMax)
                    .optional()
                    .describe(
                        "Restrict to invocations whose error_message contains this substring (case-insensitive). Use to isolate one failure mode when error_kind is too coarse (most app-level errors share the 'hog_error' kind)."
                    ),
                max_attempts: zod
                    .number()
                    .min(1)
                    .max(hogFunctionsRerunCreateBodyFilterOneMaxAttemptsMax)
                    .optional()
                    .describe('Skip invocations that have already been attempted this many times or more.'),
                max_count: zod
                    .number()
                    .min(1)
                    .max(hogFunctionsRerunCreateBodyFilterOneMaxCountMax)
                    .optional()
                    .describe('Maximum number of invocations to rerun in this request. Server-side cap is 10000.'),
                invocation_ids: zod
                    .array(zod.string())
                    .max(hogFunctionsRerunCreateBodyFilterOneInvocationIdsMax)
                    .optional()
                    .describe(
                        'Optional restriction to specific invocation IDs within the window. Capped at 10000 per request. Always combined with `window_start`\/`window_end` so the ClickHouse query can be partition-pruned.'
                    ),
            })
            .describe('Filter shape for the rerun endpoint. `window_start`\/`window_end` are required.')
            .describe(
                'Required. `window_start` \/ `window_end` pin the query to a small set of date partitions on the `hog_invocation_results` table. Optional `invocation_ids` restricts to specific invocations within that window.'
            ),
    })
    .describe('Rerun invocations of a hog function or hog flow from their stored payloads.')

export const hogFunctionsRevisionsRestoreCreateBodyOverwriteDefault = false

export const HogFunctionsRevisionsRestoreCreateBody = /* @__PURE__ */ zod.object({
    overwrite: zod
        .boolean()
        .default(hogFunctionsRevisionsRestoreCreateBodyOverwriteDefault)
        .describe(
            "Replace the open staged draft with this revision's config. Without it, restoring while a draft is open returns 409."
        ),
    expected_draft_updated_at: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe(
            'The draft_updated_at of the staged draft this overwrite was confirmed against. If a draft exists with a different stamp (it was staged or edited since the confirmation was shown), the restore returns 409 instead of overwriting it. Omit to overwrite unconditionally.'
        ),
})

/**
 * Update the execution order of multiple HogFunctions.
 */
export const hogFunctionsRearrangePartialUpdateBodyOrdersMinOne = 0
export const hogFunctionsRearrangePartialUpdateBodyOrdersMaxOne = 32767

export const HogFunctionsRearrangePartialUpdateBody = /* @__PURE__ */ zod.object({
    orders: zod
        .record(
            zod.string(),
            zod
                .number()
                .min(hogFunctionsRearrangePartialUpdateBodyOrdersMinOne)
                .max(hogFunctionsRearrangePartialUpdateBodyOrdersMaxOne)
        )
        .optional()
        .describe('Map of hog function UUIDs to their new execution_order values, from 0 to 32767.'),
})
