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

export const reusableWidgetsUpdateDemoDataBodyFrameNameMax = 200

export const reusableWidgetsUpdateDemoDataBodyRowsMax = 20

export const ReusableWidgetsUpdateDemoDataBody = /* @__PURE__ */ zod.object({
    version_id: zod.uuid().describe('Current or draft version whose demo data should be edited.'),
    frame_name: zod
        .string()
        .max(reusableWidgetsUpdateDemoDataBodyFrameNameMax)
        .describe('Logical input slot whose saved rows should be replaced.'),
    rows: zod
        .array(zod.array(zod.unknown()))
        .max(reusableWidgetsUpdateDemoDataBodyRowsMax)
        .describe("Saved demo rows in input-contract column order. Replaces this slot's entire sample, up to 20 rows."),
})

export const ReusableWidgetsDiscardVersionBody = /* @__PURE__ */ zod.object({
    pending_version_id: zod.uuid().describe('Draft version being reviewed.'),
    expected_current_version_id: zod.uuid().describe('Published version observed when the review action started.'),
})

export const reusableWidgetsGenerateBodyPromptMax = 50000

export const reusableWidgetsGenerateBodyModelDefault = `claude-sonnet-5-5`
export const reusableWidgetsGenerateBodyGenerationOperationDefault = `regenerate`

export const ReusableWidgetsGenerateBody = /* @__PURE__ */ zod.object({
    prompt: zod
        .string()
        .max(reusableWidgetsGenerateBodyPromptMax)
        .describe(
            'Instructions for the generated widget. Initial and improvement instructions accept up to 20,000 characters; regeneration accepts complete instructions up to 50,000 characters.'
        ),
    generation_id: zod.uuid().describe('Idempotency key for this generation job.'),
    model: zod
        .enum(['claude-haiku-5-5', 'claude-sonnet-5', 'claude-sonnet-5-5', 'claude-opus-5-5'])
        .describe(
            '\* `claude-haiku-5-5` - claude-haiku-5-5\n\* `claude-sonnet-5` - claude-sonnet-5\n\* `claude-sonnet-5-5` - claude-sonnet-5-5\n\* `claude-opus-5-5` - claude-opus-5-5'
        )
        .default(reusableWidgetsGenerateBodyModelDefault)
        .describe(
            'AI model used to generate the widget.\n\n\* `claude-haiku-5-5` - claude-haiku-5-5\n\* `claude-sonnet-5` - claude-sonnet-5\n\* `claude-sonnet-5-5` - claude-sonnet-5-5\n\* `claude-opus-5-5` - claude-opus-5-5'
        ),
    generation_operation: zod
        .enum(['initial', 'regenerate', 'improve'])
        .describe('\* `initial` - initial\n\* `regenerate` - regenerate\n\* `improve` - improve')
        .default(reusableWidgetsGenerateBodyGenerationOperationDefault)
        .describe(
            'Whether to generate from scratch or improve the current source.\n\n\* `initial` - initial\n\* `regenerate` - regenerate\n\* `improve` - improve'
        ),
    expected_current_version_id: zod
        .uuid()
        .optional()
        .describe('Current widget version the improvement is based on. Required for improve operations.'),
})

export const ReusableWidgetsRestoreBody = /* @__PURE__ */ zod.object({
    version_id: zod.uuid().describe('Published version to copy into a new latest version.'),
    expected_current_version_id: zod.uuid().describe('Latest version observed before restoring.'),
})

export const ReusableWidgetsSaveVersionBody = /* @__PURE__ */ zod.object({
    pending_version_id: zod.uuid().describe('Draft version being reviewed.'),
    expected_current_version_id: zod.uuid().describe('Published version observed when the review action started.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksCreateBodyTitleMax = 256

export const notebooksCreateBodyVersionMin = -2147483648
export const notebooksCreateBodyVersionMax = 2147483647

export const notebooksCreateBodyVariablesItemNameMax = 200

export const notebooksCreateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksCreateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksCreateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksCreateBodyAppDraftOneTitleDefault = ``
export const notebooksCreateBodyAppDraftOneTitleMax = 256

export const notebooksCreateBodyAppDraftOneDescriptionDefault = ``
export const notebooksCreateBodyAppDraftOneDescriptionMax = 2000

export const notebooksCreateBodyAppDraftOneFullWidthDefault = false
export const notebooksCreateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksCreateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksCreateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksCreateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksCreateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksCreateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksCreateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksCreateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksCreateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksCreateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksCreateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksCreateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksCreateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksCreateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksCreateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksCreateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksCreateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksCreateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksCreateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksCreateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksCreateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksCreateBodyAppPublishedOneTitleDefault = ``
export const notebooksCreateBodyAppPublishedOneTitleMax = 256

export const notebooksCreateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksCreateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksCreateBodyAppPublishedOneFullWidthDefault = false
export const notebooksCreateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksCreateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksCreateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksCreateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksCreateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksCreateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksCreateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksCreateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksCreateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksCreateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksCreateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksCreateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksCreateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksCreateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksCreateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksCreateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksCreateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksCreateBodyAppRevisionMin = 0

export const NotebooksCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksCreateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksCreateBodyVersionMin)
        .max(notebooksCreateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksCreateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksCreateBodyAppDraftOneTitleMax)
                    .default(notebooksCreateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksCreateBodyAppDraftOneDescriptionMax)
                    .default(notebooksCreateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksCreateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksCreateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksCreateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksCreateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(notebooksCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax)
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksCreateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(zod.string().max(notebooksCreateBodyAppDraftOneBlocksItemTableColumnsItemMax))
                                .max(notebooksCreateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksCreateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(zod.string().max(notebooksCreateBodyAppDraftOneBlocksItemOptionsItemMax))
                                .max(notebooksCreateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(notebooksCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax)
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(notebooksCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax)
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax)
                                            .default(notebooksCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault)
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(notebooksCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax)
                                            .default(
                                                notebooksCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksCreateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksCreateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksCreateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksCreateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksCreateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksCreateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksCreateBodyAppPublishedOneTitleMax)
                    .default(notebooksCreateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksCreateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksCreateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksCreateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksCreateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(notebooksCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax)
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod.string().max(notebooksCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(zod.string().max(notebooksCreateBodyAppPublishedOneBlocksItemOptionsItemMax))
                                .max(notebooksCreateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax)
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax)
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax)
                                            .default(
                                                notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax)
                                            .default(
                                                notebooksCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksCreateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksCreateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksCreateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksUpdateBodyTitleMax = 256

export const notebooksUpdateBodyVersionMin = -2147483648
export const notebooksUpdateBodyVersionMax = 2147483647

export const notebooksUpdateBodyVariablesItemNameMax = 200

export const notebooksUpdateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksUpdateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksUpdateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksUpdateBodyAppDraftOneTitleDefault = ``
export const notebooksUpdateBodyAppDraftOneTitleMax = 256

export const notebooksUpdateBodyAppDraftOneDescriptionDefault = ``
export const notebooksUpdateBodyAppDraftOneDescriptionMax = 2000

export const notebooksUpdateBodyAppDraftOneFullWidthDefault = false
export const notebooksUpdateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksUpdateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksUpdateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksUpdateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksUpdateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksUpdateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksUpdateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksUpdateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksUpdateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksUpdateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksUpdateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksUpdateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksUpdateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksUpdateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksUpdateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksUpdateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksUpdateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksUpdateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksUpdateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksUpdateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksUpdateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksUpdateBodyAppPublishedOneTitleDefault = ``
export const notebooksUpdateBodyAppPublishedOneTitleMax = 256

export const notebooksUpdateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksUpdateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksUpdateBodyAppPublishedOneFullWidthDefault = false
export const notebooksUpdateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksUpdateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksUpdateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksUpdateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksUpdateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksUpdateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksUpdateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksUpdateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksUpdateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksUpdateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksUpdateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksUpdateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksUpdateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksUpdateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksUpdateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksUpdateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksUpdateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksUpdateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksUpdateBodyAppRevisionMin = 0

export const NotebooksUpdateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksUpdateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksUpdateBodyVersionMin)
        .max(notebooksUpdateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksUpdateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksUpdateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksUpdateBodyAppDraftOneTitleMax)
                    .default(notebooksUpdateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksUpdateBodyAppDraftOneDescriptionMax)
                    .default(notebooksUpdateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksUpdateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksUpdateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax)
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(zod.string().max(notebooksUpdateBodyAppDraftOneBlocksItemTableColumnsItemMax))
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(zod.string().max(notebooksUpdateBodyAppDraftOneBlocksItemOptionsItemMax))
                                .max(notebooksUpdateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneColumnMax)
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneVariableMax)
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdMax)
                                            .default(notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault)
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneConditionMax)
                                            .default(
                                                notebooksUpdateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksUpdateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksUpdateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksUpdateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksUpdateBodyAppPublishedOneTitleMax)
                    .default(notebooksUpdateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksUpdateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksUpdateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksUpdateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksUpdateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax)
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod.string().max(notebooksUpdateBodyAppPublishedOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(zod.string().max(notebooksUpdateBodyAppPublishedOneBlocksItemOptionsItemMax))
                                .max(notebooksUpdateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneColumnMax)
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneVariableMax)
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax)
                                            .default(
                                                notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionMax)
                                            .default(
                                                notebooksUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksUpdateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksUpdateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksUpdateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksPartialUpdateBodyTitleMax = 256

export const notebooksPartialUpdateBodyVersionMin = -2147483648
export const notebooksPartialUpdateBodyVersionMax = 2147483647

export const notebooksPartialUpdateBodyVariablesItemNameMax = 200

export const notebooksPartialUpdateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksPartialUpdateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksPartialUpdateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksPartialUpdateBodyAppDraftOneTitleDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneTitleMax = 256

export const notebooksPartialUpdateBodyAppDraftOneDescriptionDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneDescriptionMax = 2000

export const notebooksPartialUpdateBodyAppDraftOneFullWidthDefault = false
export const notebooksPartialUpdateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksPartialUpdateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksPartialUpdateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksPartialUpdateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksPartialUpdateBodyAppPublishedOneTitleDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneTitleMax = 256

export const notebooksPartialUpdateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksPartialUpdateBodyAppPublishedOneFullWidthDefault = false
export const notebooksPartialUpdateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksPartialUpdateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksPartialUpdateBodyAppRevisionMin = 0

export const NotebooksPartialUpdateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksPartialUpdateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksPartialUpdateBodyVersionMin)
        .max(notebooksPartialUpdateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksPartialUpdateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksPartialUpdateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksPartialUpdateBodyAppDraftOneTitleMax)
                    .default(notebooksPartialUpdateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksPartialUpdateBodyAppDraftOneDescriptionMax)
                    .default(notebooksPartialUpdateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksPartialUpdateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksPartialUpdateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod.string().max(notebooksPartialUpdateBodyAppDraftOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(zod.string().max(notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionsItemMax))
                                .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneColumnMax)
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneVariableMax)
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdMax)
                                            .default(
                                                notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksPartialUpdateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksPartialUpdateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksPartialUpdateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksPartialUpdateBodyAppPublishedOneTitleMax)
                    .default(notebooksPartialUpdateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksPartialUpdateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksPartialUpdateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksPartialUpdateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksPartialUpdateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod.string().max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksPartialUpdateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksPartialUpdateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksPartialUpdateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksPartialUpdateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksPartialUpdateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksAppComputeCreateBodyRevisionMin = 0

export const notebooksAppComputeCreateBodyVariablesItemNameMax = 200

export const notebooksAppComputeCreateBodyNodeIdMax = 200

export const NotebooksAppComputeCreateBody = /* @__PURE__ */ zod.object({
    revision: zod.number().min(notebooksAppComputeCreateBodyRevisionMin),
    variables: zod.array(
        zod
            .object({
                name: zod
                    .string()
                    .max(notebooksAppComputeCreateBodyVariablesItemNameMax)
                    .describe('Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'),
                type: zod
                    .string()
                    .describe(
                        "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                    ),
                value: zod
                    .unknown()
                    .optional()
                    .describe(
                        "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                    ),
            })
            .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
    ),
    node_id: zod.string().max(notebooksAppComputeCreateBodyNodeIdMax),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksAppDraftComputeCreateBodyRevisionMin = 0

export const notebooksAppDraftComputeCreateBodyVariablesItemNameMax = 200

export const notebooksAppDraftComputeCreateBodyNodeIdMax = 200

export const notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemIdMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemTitleMax = 256

export const notebooksAppDraftComputeCreateBodyLayoutTitleDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutTitleMax = 256

export const notebooksAppDraftComputeCreateBodyLayoutDescriptionDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutDescriptionMax = 2000

export const notebooksAppDraftComputeCreateBodyLayoutFullWidthDefault = false
export const notebooksAppDraftComputeCreateBodyLayoutTabsItemIdMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutTabsItemTitleMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemIdMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTabIdMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTitleDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTitleMax = 256

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemWidthDefault = 12
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemWidthMax = 12

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemHeightMin = 120
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemHeightMax = 1600

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemNodeIdDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemNodeIdMax = 160

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTextDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTextMax = 20000

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemVariableDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemVariableMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemEndVariableDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemEndVariableMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemInputKindDefault = `auto`
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTableColumnsItemMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemTableColumnsMax = 9

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionColumnDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionColumnMax = 256

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionsItemMax = 1000

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionsMax = 100

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneColumnMax = 256

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneVariableMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneTabIdDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneTabIdMax = 80

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneConditionDefault = ``
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneConditionMax = 1200

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemMinDefault = 0
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemMaxDefault = 100
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemStepDefault = 1
export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemStepMin = 0.000001

export const notebooksAppDraftComputeCreateBodyLayoutBlocksItemDisplayDefault = `output`

export const NotebooksAppDraftComputeCreateBody = /* @__PURE__ */ zod.object({
    revision: zod.number().min(notebooksAppDraftComputeCreateBodyRevisionMin),
    variables: zod.array(
        zod
            .object({
                name: zod
                    .string()
                    .max(notebooksAppDraftComputeCreateBodyVariablesItemNameMax)
                    .describe('Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'),
                type: zod
                    .string()
                    .describe(
                        "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                    ),
                value: zod
                    .unknown()
                    .optional()
                    .describe(
                        "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                    ),
            })
            .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
    ),
    node_id: zod.string().max(notebooksAppDraftComputeCreateBodyNodeIdMax),
    layout: zod.object({
        chart_settings: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemIdMax)
                        .regex(notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemIdRegExp)
                        .describe('Stable ID of a generated chart or metric wrapper.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutChartSettingsItemTitleMax)
                        .optional()
                        .describe('Title displayed above the chart or metric.'),
                    color: zod
                        .enum(['blue', 'purple', 'green', 'orange', 'red'])
                        .describe(
                            '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                        )
                        .optional()
                        .describe(
                            'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                        ),
                    number_format: zod
                        .enum(['number', 'integer', 'compact', 'percent'])
                        .describe(
                            '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                        )
                        .optional()
                        .describe(
                            'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                        ),
                    show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                })
            )
            .optional()
            .describe(
                'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
            ),
        presentation: zod
            .enum(['canvas', 'grid'])
            .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
            .optional()
            .describe(
                'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
            ),
        title: zod
            .string()
            .max(notebooksAppDraftComputeCreateBodyLayoutTitleMax)
            .default(notebooksAppDraftComputeCreateBodyLayoutTitleDefault)
            .describe('App title, falling back to the notebook title.'),
        description: zod
            .string()
            .max(notebooksAppDraftComputeCreateBodyLayoutDescriptionMax)
            .default(notebooksAppDraftComputeCreateBodyLayoutDescriptionDefault)
            .describe('Description displayed below the app title.'),
        full_width: zod
            .boolean()
            .default(notebooksAppDraftComputeCreateBodyLayoutFullWidthDefault)
            .describe('Use all available width instead of a centered page.'),
        tabs: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutTabsItemIdMax)
                        .describe('Stable tab identifier.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutTabsItemTitleMax)
                        .describe('Tab label.'),
                })
            )
            .describe('Ordered app tabs.'),
        blocks: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemIdMax)
                        .describe('Stable component identifier within the app.'),
                    kind: zod
                        .enum(['cell', 'widget', 'text', 'input', 'divider'])
                        .describe(
                            '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                        )
                        .describe(
                            'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                        ),
                    tab_id: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTabIdMax)
                        .describe('Tab containing this component.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTitleMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTitleDefault)
                        .describe('Optional component title.'),
                    width: zod
                        .number()
                        .min(1)
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemWidthMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemWidthDefault)
                        .describe('Width in a twelve-column grid.'),
                    height: zod
                        .number()
                        .min(notebooksAppDraftComputeCreateBodyLayoutBlocksItemHeightMin)
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemHeightMax)
                        .optional()
                        .describe('Card height in pixels. Omit for automatic height.'),
                    node_id: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemNodeIdMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemNodeIdDefault)
                        .describe('Source notebook cell ID or app widget placement ID.'),
                    widget_version_id: zod
                        .uuid()
                        .optional()
                        .describe(
                            'Generated version frozen in this app release. Assigned by the server on publication.'
                        ),
                    canvas_exports: zod
                        .array(
                            zod.object({
                                slot: zod
                                    .string()
                                    .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemCanvasExportsItemSlotMax)
                                    .describe('Dataframe slot read by the React canvas.'),
                                source_node_id: zod
                                    .string()
                                    .max(
                                        notebooksAppDraftComputeCreateBodyLayoutBlocksItemCanvasExportsItemSourceNodeIdMax
                                    )
                                    .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                            })
                        )
                        .optional()
                        .describe(
                            'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                        ),
                    text: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTextMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTextDefault)
                        .describe('Markdown for a text component.'),
                    variable: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemVariableMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemVariableDefault)
                        .describe('Notebook variable controlled by an input.'),
                    end_variable: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemEndVariableMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemEndVariableDefault)
                        .describe('End date variable for a date range.'),
                    input_kind: zod
                        .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                        .describe(
                            '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                        )
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemInputKindDefault)
                        .describe(
                            'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                        ),
                    table_columns: zod
                        .array(zod.string().max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTableColumnsItemMax))
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemTableColumnsMax)
                        .optional()
                        .describe('Additional list variables displayed alongside the first column of a table input.'),
                    option_column: zod
                        .string()
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionColumnMax)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionColumnDefault)
                        .describe('Column supplying choices for a query dropdown.'),
                    options: zod
                        .array(zod.string().max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionsItemMax))
                        .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemOptionsMax)
                        .optional()
                        .describe('Allowed values for a dropdown.'),
                    selection: zod
                        .union([
                            zod.object({
                                column: zod
                                    .string()
                                    .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneColumnMax)
                                    .describe('Result column whose selected value sets the input.'),
                                variable: zod
                                    .string()
                                    .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneVariableMax)
                                    .describe('Published input to update.'),
                                tab_id: zod
                                    .string()
                                    .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneTabIdMax)
                                    .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneTabIdDefault)
                                    .describe('Tab to open after selection.'),
                                condition: zod
                                    .string()
                                    .max(notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneConditionMax)
                                    .default(
                                        notebooksAppDraftComputeCreateBodyLayoutBlocksItemSelectionOneConditionDefault
                                    )
                                    .describe('Optional Hog condition over row, value, and inputs.'),
                                condition_bytecode: zod
                                    .array(zod.unknown())
                                    .optional()
                                    .describe('Hog bytecode compiled by the server for this selection.'),
                            }),
                            zod.null(),
                        ])
                        .optional()
                        .describe('Action when a viewer selects a result.'),
                    min: zod
                        .number()
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemMinDefault)
                        .describe('Slider minimum.'),
                    max: zod
                        .number()
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemMaxDefault)
                        .describe('Slider maximum.'),
                    step: zod
                        .number()
                        .min(notebooksAppDraftComputeCreateBodyLayoutBlocksItemStepMin)
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemStepDefault)
                        .describe('Slider increment.'),
                    display: zod
                        .enum(['output', 'source', 'both'])
                        .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                        .default(notebooksAppDraftComputeCreateBodyLayoutBlocksItemDisplayDefault)
                        .describe(
                            'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                        ),
                })
            )
            .describe('Ordered components, arranged in rows within each tab.'),
    }),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksAppDraftQueriesCreateBodyRevisionMin = 0

export const notebooksAppDraftQueriesCreateBodyVariablesItemNameMax = 200

export const notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemIdMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemTitleMax = 256

export const notebooksAppDraftQueriesCreateBodyLayoutTitleDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutTitleMax = 256

export const notebooksAppDraftQueriesCreateBodyLayoutDescriptionDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutDescriptionMax = 2000

export const notebooksAppDraftQueriesCreateBodyLayoutFullWidthDefault = false
export const notebooksAppDraftQueriesCreateBodyLayoutTabsItemIdMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutTabsItemTitleMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemIdMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTabIdMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTitleDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTitleMax = 256

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemWidthDefault = 12
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemWidthMax = 12

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemHeightMin = 120
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemHeightMax = 1600

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemNodeIdDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemNodeIdMax = 160

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTextDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTextMax = 20000

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemVariableDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemVariableMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemEndVariableDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemEndVariableMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemInputKindDefault = `auto`
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTableColumnsItemMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTableColumnsMax = 9

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionColumnDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionColumnMax = 256

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionsItemMax = 1000

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionsMax = 100

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneColumnMax = 256

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneVariableMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneTabIdDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneTabIdMax = 80

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneConditionDefault = ``
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneConditionMax = 1200

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemMinDefault = 0
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemMaxDefault = 100
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemStepDefault = 1
export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemStepMin = 0.000001

export const notebooksAppDraftQueriesCreateBodyLayoutBlocksItemDisplayDefault = `output`

export const NotebooksAppDraftQueriesCreateBody = /* @__PURE__ */ zod.object({
    revision: zod.number().min(notebooksAppDraftQueriesCreateBodyRevisionMin),
    variables: zod.array(
        zod
            .object({
                name: zod
                    .string()
                    .max(notebooksAppDraftQueriesCreateBodyVariablesItemNameMax)
                    .describe('Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'),
                type: zod
                    .string()
                    .describe(
                        "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                    ),
                value: zod
                    .unknown()
                    .optional()
                    .describe(
                        "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                    ),
            })
            .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
    ),
    layout: zod.object({
        chart_settings: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemIdMax)
                        .regex(notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemIdRegExp)
                        .describe('Stable ID of a generated chart or metric wrapper.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutChartSettingsItemTitleMax)
                        .optional()
                        .describe('Title displayed above the chart or metric.'),
                    color: zod
                        .enum(['blue', 'purple', 'green', 'orange', 'red'])
                        .describe(
                            '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                        )
                        .optional()
                        .describe(
                            'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                        ),
                    number_format: zod
                        .enum(['number', 'integer', 'compact', 'percent'])
                        .describe(
                            '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                        )
                        .optional()
                        .describe(
                            'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                        ),
                    show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                })
            )
            .optional()
            .describe(
                'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
            ),
        presentation: zod
            .enum(['canvas', 'grid'])
            .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
            .optional()
            .describe(
                'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
            ),
        title: zod
            .string()
            .max(notebooksAppDraftQueriesCreateBodyLayoutTitleMax)
            .default(notebooksAppDraftQueriesCreateBodyLayoutTitleDefault)
            .describe('App title, falling back to the notebook title.'),
        description: zod
            .string()
            .max(notebooksAppDraftQueriesCreateBodyLayoutDescriptionMax)
            .default(notebooksAppDraftQueriesCreateBodyLayoutDescriptionDefault)
            .describe('Description displayed below the app title.'),
        full_width: zod
            .boolean()
            .default(notebooksAppDraftQueriesCreateBodyLayoutFullWidthDefault)
            .describe('Use all available width instead of a centered page.'),
        tabs: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutTabsItemIdMax)
                        .describe('Stable tab identifier.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutTabsItemTitleMax)
                        .describe('Tab label.'),
                })
            )
            .describe('Ordered app tabs.'),
        blocks: zod
            .array(
                zod.object({
                    id: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemIdMax)
                        .describe('Stable component identifier within the app.'),
                    kind: zod
                        .enum(['cell', 'widget', 'text', 'input', 'divider'])
                        .describe(
                            '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                        )
                        .describe(
                            'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                        ),
                    tab_id: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTabIdMax)
                        .describe('Tab containing this component.'),
                    title: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTitleMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTitleDefault)
                        .describe('Optional component title.'),
                    width: zod
                        .number()
                        .min(1)
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemWidthMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemWidthDefault)
                        .describe('Width in a twelve-column grid.'),
                    height: zod
                        .number()
                        .min(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemHeightMin)
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemHeightMax)
                        .optional()
                        .describe('Card height in pixels. Omit for automatic height.'),
                    node_id: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemNodeIdMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemNodeIdDefault)
                        .describe('Source notebook cell ID or app widget placement ID.'),
                    widget_version_id: zod
                        .uuid()
                        .optional()
                        .describe(
                            'Generated version frozen in this app release. Assigned by the server on publication.'
                        ),
                    canvas_exports: zod
                        .array(
                            zod.object({
                                slot: zod
                                    .string()
                                    .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemCanvasExportsItemSlotMax)
                                    .describe('Dataframe slot read by the React canvas.'),
                                source_node_id: zod
                                    .string()
                                    .max(
                                        notebooksAppDraftQueriesCreateBodyLayoutBlocksItemCanvasExportsItemSourceNodeIdMax
                                    )
                                    .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                            })
                        )
                        .optional()
                        .describe(
                            'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                        ),
                    text: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTextMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTextDefault)
                        .describe('Markdown for a text component.'),
                    variable: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemVariableMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemVariableDefault)
                        .describe('Notebook variable controlled by an input.'),
                    end_variable: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemEndVariableMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemEndVariableDefault)
                        .describe('End date variable for a date range.'),
                    input_kind: zod
                        .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                        .describe(
                            '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                        )
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemInputKindDefault)
                        .describe(
                            'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                        ),
                    table_columns: zod
                        .array(zod.string().max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTableColumnsItemMax))
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemTableColumnsMax)
                        .optional()
                        .describe('Additional list variables displayed alongside the first column of a table input.'),
                    option_column: zod
                        .string()
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionColumnMax)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionColumnDefault)
                        .describe('Column supplying choices for a query dropdown.'),
                    options: zod
                        .array(zod.string().max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionsItemMax))
                        .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemOptionsMax)
                        .optional()
                        .describe('Allowed values for a dropdown.'),
                    selection: zod
                        .union([
                            zod.object({
                                column: zod
                                    .string()
                                    .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneColumnMax)
                                    .describe('Result column whose selected value sets the input.'),
                                variable: zod
                                    .string()
                                    .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneVariableMax)
                                    .describe('Published input to update.'),
                                tab_id: zod
                                    .string()
                                    .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneTabIdMax)
                                    .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneTabIdDefault)
                                    .describe('Tab to open after selection.'),
                                condition: zod
                                    .string()
                                    .max(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneConditionMax)
                                    .default(
                                        notebooksAppDraftQueriesCreateBodyLayoutBlocksItemSelectionOneConditionDefault
                                    )
                                    .describe('Optional Hog condition over row, value, and inputs.'),
                                condition_bytecode: zod
                                    .array(zod.unknown())
                                    .optional()
                                    .describe('Hog bytecode compiled by the server for this selection.'),
                            }),
                            zod.null(),
                        ])
                        .optional()
                        .describe('Action when a viewer selects a result.'),
                    min: zod
                        .number()
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemMinDefault)
                        .describe('Slider minimum.'),
                    max: zod
                        .number()
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemMaxDefault)
                        .describe('Slider maximum.'),
                    step: zod
                        .number()
                        .min(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemStepMin)
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemStepDefault)
                        .describe('Slider increment.'),
                    display: zod
                        .enum(['output', 'source', 'both'])
                        .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                        .default(notebooksAppDraftQueriesCreateBodyLayoutBlocksItemDisplayDefault)
                        .describe(
                            'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                        ),
                })
            )
            .describe('Ordered components, arranged in rows within each tab.'),
    }),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksAppPreviewCreateBodyChartSettingsItemIdMax = 80

export const notebooksAppPreviewCreateBodyChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksAppPreviewCreateBodyChartSettingsItemTitleMax = 256

export const notebooksAppPreviewCreateBodyTitleDefault = ``
export const notebooksAppPreviewCreateBodyTitleMax = 256

export const notebooksAppPreviewCreateBodyDescriptionDefault = ``
export const notebooksAppPreviewCreateBodyDescriptionMax = 2000

export const notebooksAppPreviewCreateBodyFullWidthDefault = false
export const notebooksAppPreviewCreateBodyTabsItemIdMax = 80

export const notebooksAppPreviewCreateBodyTabsItemTitleMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemIdMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemTabIdMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemTitleDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemTitleMax = 256

export const notebooksAppPreviewCreateBodyBlocksItemWidthDefault = 12
export const notebooksAppPreviewCreateBodyBlocksItemWidthMax = 12

export const notebooksAppPreviewCreateBodyBlocksItemHeightMin = 120
export const notebooksAppPreviewCreateBodyBlocksItemHeightMax = 1600

export const notebooksAppPreviewCreateBodyBlocksItemNodeIdDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemNodeIdMax = 160

export const notebooksAppPreviewCreateBodyBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksAppPreviewCreateBodyBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksAppPreviewCreateBodyBlocksItemTextDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemTextMax = 20000

export const notebooksAppPreviewCreateBodyBlocksItemVariableDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemVariableMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemEndVariableDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemEndVariableMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemInputKindDefault = `auto`
export const notebooksAppPreviewCreateBodyBlocksItemTableColumnsItemMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemTableColumnsMax = 9

export const notebooksAppPreviewCreateBodyBlocksItemOptionColumnDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemOptionColumnMax = 256

export const notebooksAppPreviewCreateBodyBlocksItemOptionsItemMax = 1000

export const notebooksAppPreviewCreateBodyBlocksItemOptionsMax = 100

export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneColumnMax = 256

export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneVariableMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneTabIdDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneTabIdMax = 80

export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneConditionDefault = ``
export const notebooksAppPreviewCreateBodyBlocksItemSelectionOneConditionMax = 1200

export const notebooksAppPreviewCreateBodyBlocksItemMinDefault = 0
export const notebooksAppPreviewCreateBodyBlocksItemMaxDefault = 100
export const notebooksAppPreviewCreateBodyBlocksItemStepDefault = 1
export const notebooksAppPreviewCreateBodyBlocksItemStepMin = 0.000001

export const notebooksAppPreviewCreateBodyBlocksItemDisplayDefault = `output`

export const NotebooksAppPreviewCreateBody = /* @__PURE__ */ zod.object({
    chart_settings: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyChartSettingsItemIdMax)
                    .regex(notebooksAppPreviewCreateBodyChartSettingsItemIdRegExp)
                    .describe('Stable ID of a generated chart or metric wrapper.'),
                title: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyChartSettingsItemTitleMax)
                    .optional()
                    .describe('Title displayed above the chart or metric.'),
                color: zod
                    .enum(['blue', 'purple', 'green', 'orange', 'red'])
                    .describe(
                        '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                    )
                    .optional()
                    .describe(
                        'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                    ),
                number_format: zod
                    .enum(['number', 'integer', 'compact', 'percent'])
                    .describe(
                        '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                    )
                    .optional()
                    .describe(
                        'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                    ),
                show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
            })
        )
        .optional()
        .describe(
            'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
        ),
    presentation: zod
        .enum(['canvas', 'grid'])
        .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
        .optional()
        .describe(
            'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
        ),
    title: zod
        .string()
        .max(notebooksAppPreviewCreateBodyTitleMax)
        .default(notebooksAppPreviewCreateBodyTitleDefault)
        .describe('App title, falling back to the notebook title.'),
    description: zod
        .string()
        .max(notebooksAppPreviewCreateBodyDescriptionMax)
        .default(notebooksAppPreviewCreateBodyDescriptionDefault)
        .describe('Description displayed below the app title.'),
    full_width: zod
        .boolean()
        .default(notebooksAppPreviewCreateBodyFullWidthDefault)
        .describe('Use all available width instead of a centered page.'),
    tabs: zod
        .array(
            zod.object({
                id: zod.string().max(notebooksAppPreviewCreateBodyTabsItemIdMax).describe('Stable tab identifier.'),
                title: zod.string().max(notebooksAppPreviewCreateBodyTabsItemTitleMax).describe('Tab label.'),
            })
        )
        .describe('Ordered app tabs.'),
    blocks: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemIdMax)
                    .describe('Stable component identifier within the app.'),
                kind: zod
                    .enum(['cell', 'widget', 'text', 'input', 'divider'])
                    .describe(
                        '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                    )
                    .describe(
                        'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                    ),
                tab_id: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemTabIdMax)
                    .describe('Tab containing this component.'),
                title: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemTitleMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemTitleDefault)
                    .describe('Optional component title.'),
                width: zod
                    .number()
                    .min(1)
                    .max(notebooksAppPreviewCreateBodyBlocksItemWidthMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemWidthDefault)
                    .describe('Width in a twelve-column grid.'),
                height: zod
                    .number()
                    .min(notebooksAppPreviewCreateBodyBlocksItemHeightMin)
                    .max(notebooksAppPreviewCreateBodyBlocksItemHeightMax)
                    .optional()
                    .describe('Card height in pixels. Omit for automatic height.'),
                node_id: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemNodeIdMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemNodeIdDefault)
                    .describe('Source notebook cell ID or app widget placement ID.'),
                widget_version_id: zod
                    .uuid()
                    .optional()
                    .describe('Generated version frozen in this app release. Assigned by the server on publication.'),
                canvas_exports: zod
                    .array(
                        zod.object({
                            slot: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemCanvasExportsItemSlotMax)
                                .describe('Dataframe slot read by the React canvas.'),
                            source_node_id: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemCanvasExportsItemSourceNodeIdMax)
                                .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                    ),
                text: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemTextMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemTextDefault)
                    .describe('Markdown for a text component.'),
                variable: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemVariableMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemVariableDefault)
                    .describe('Notebook variable controlled by an input.'),
                end_variable: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemEndVariableMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemEndVariableDefault)
                    .describe('End date variable for a date range.'),
                input_kind: zod
                    .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                    .describe(
                        '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                    )
                    .default(notebooksAppPreviewCreateBodyBlocksItemInputKindDefault)
                    .describe(
                        'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                    ),
                table_columns: zod
                    .array(zod.string().max(notebooksAppPreviewCreateBodyBlocksItemTableColumnsItemMax))
                    .max(notebooksAppPreviewCreateBodyBlocksItemTableColumnsMax)
                    .optional()
                    .describe('Additional list variables displayed alongside the first column of a table input.'),
                option_column: zod
                    .string()
                    .max(notebooksAppPreviewCreateBodyBlocksItemOptionColumnMax)
                    .default(notebooksAppPreviewCreateBodyBlocksItemOptionColumnDefault)
                    .describe('Column supplying choices for a query dropdown.'),
                options: zod
                    .array(zod.string().max(notebooksAppPreviewCreateBodyBlocksItemOptionsItemMax))
                    .max(notebooksAppPreviewCreateBodyBlocksItemOptionsMax)
                    .optional()
                    .describe('Allowed values for a dropdown.'),
                selection: zod
                    .union([
                        zod.object({
                            column: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemSelectionOneColumnMax)
                                .describe('Result column whose selected value sets the input.'),
                            variable: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemSelectionOneVariableMax)
                                .describe('Published input to update.'),
                            tab_id: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemSelectionOneTabIdMax)
                                .default(notebooksAppPreviewCreateBodyBlocksItemSelectionOneTabIdDefault)
                                .describe('Tab to open after selection.'),
                            condition: zod
                                .string()
                                .max(notebooksAppPreviewCreateBodyBlocksItemSelectionOneConditionMax)
                                .default(notebooksAppPreviewCreateBodyBlocksItemSelectionOneConditionDefault)
                                .describe('Optional Hog condition over row, value, and inputs.'),
                            condition_bytecode: zod
                                .array(zod.unknown())
                                .optional()
                                .describe('Hog bytecode compiled by the server for this selection.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Action when a viewer selects a result.'),
                min: zod
                    .number()
                    .default(notebooksAppPreviewCreateBodyBlocksItemMinDefault)
                    .describe('Slider minimum.'),
                max: zod
                    .number()
                    .default(notebooksAppPreviewCreateBodyBlocksItemMaxDefault)
                    .describe('Slider maximum.'),
                step: zod
                    .number()
                    .min(notebooksAppPreviewCreateBodyBlocksItemStepMin)
                    .default(notebooksAppPreviewCreateBodyBlocksItemStepDefault)
                    .describe('Slider increment.'),
                display: zod
                    .enum(['output', 'source', 'both'])
                    .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                    .default(notebooksAppPreviewCreateBodyBlocksItemDisplayDefault)
                    .describe(
                        'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                    ),
            })
        )
        .describe('Ordered components, arranged in rows within each tab.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksAppQueriesCreateBodyRevisionMin = 0

export const notebooksAppQueriesCreateBodyVariablesItemNameMax = 200

export const NotebooksAppQueriesCreateBody = /* @__PURE__ */ zod.object({
    revision: zod.number().min(notebooksAppQueriesCreateBodyRevisionMin),
    variables: zod.array(
        zod
            .object({
                name: zod
                    .string()
                    .max(notebooksAppQueriesCreateBodyVariablesItemNameMax)
                    .describe('Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'),
                type: zod
                    .string()
                    .describe(
                        "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                    ),
                value: zod
                    .unknown()
                    .optional()
                    .describe(
                        "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                    ),
            })
            .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
    ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksCollabMarkdownSaveCreateBodyTextContentDefault = ``
export const notebooksCollabMarkdownSaveCreateBodyCursorOneHeadMin = 0

export const notebooksCollabMarkdownSaveCreateBodyCursorOneNodeIndexMin = 0

export const notebooksCollabMarkdownSaveCreateBodyCursorOneOffsetMin = 0

export const notebooksCollabMarkdownSaveCreateBodyCursorOneListItemIndexMin = 0

export const NotebooksCollabMarkdownSaveCreateBody = /* @__PURE__ */ zod.object({
    client_id: zod
        .string()
        .describe('Unique identifier for the client session, used to skip self-echo on the update stream.'),
    version: zod
        .number()
        .describe('The notebook version the submitted content is based on (optimistic concurrency baseline).'),
    content: zod
        .unknown()
        .describe('The full markdown notebook document: a ProseMirror doc wrapping a single markdown node.'),
    text_content: zod
        .string()
        .default(notebooksCollabMarkdownSaveCreateBodyTextContentDefault)
        .describe('Plain text for search indexing.'),
    title: zod.string().optional().describe('Updated notebook title.'),
    cursor: zod
        .object({
            head: zod
                .number()
                .min(notebooksCollabMarkdownSaveCreateBodyCursorOneHeadMin)
                .optional()
                .describe('ProseMirror selection head position (rich v1 notebooks).'),
            node_index: zod
                .number()
                .min(notebooksCollabMarkdownSaveCreateBodyCursorOneNodeIndexMin)
                .optional()
                .describe("Index of the caret's block node in the markdown notebook document (markdown notebooks)."),
            offset: zod
                .number()
                .min(notebooksCollabMarkdownSaveCreateBodyCursorOneOffsetMin)
                .optional()
                .describe('Caret offset in the plain text of the focused editable element, in UTF-16 code units.'),
            list_item_index: zod
                .number()
                .min(notebooksCollabMarkdownSaveCreateBodyCursorOneListItemIndexMin)
                .optional()
                .describe('Index of the focused list item when the caret is inside a list block.'),
        })
        .optional()
        .describe(
            "The author's caret in the saved markdown, broadcast with the update so other clients can move the author's remote caret together with the text change."
        ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksCollabPresenceCreateBodyClientIdMax = 200

export const notebooksCollabPresenceCreateBodyVersionMin = 0

export const notebooksCollabPresenceCreateBodyCursorOneHeadMin = 0

export const notebooksCollabPresenceCreateBodyCursorOneNodeIndexMin = 0

export const notebooksCollabPresenceCreateBodyCursorOneOffsetMin = 0

export const notebooksCollabPresenceCreateBodyCursorOneListItemIndexMin = 0

export const NotebooksCollabPresenceCreateBody = /* @__PURE__ */ zod.object({
    client_id: zod
        .string()
        .max(notebooksCollabPresenceCreateBodyClientIdMax)
        .describe('Unique identifier for the client session, used to skip self-echo on the update stream.'),
    version: zod
        .number()
        .min(notebooksCollabPresenceCreateBodyVersionMin)
        .describe('The notebook version the cursor position is relative to.'),
    cursor: zod
        .object({
            head: zod
                .number()
                .min(notebooksCollabPresenceCreateBodyCursorOneHeadMin)
                .optional()
                .describe('ProseMirror selection head position (rich v1 notebooks).'),
            node_index: zod
                .number()
                .min(notebooksCollabPresenceCreateBodyCursorOneNodeIndexMin)
                .optional()
                .describe("Index of the caret's block node in the markdown notebook document (markdown notebooks)."),
            offset: zod
                .number()
                .min(notebooksCollabPresenceCreateBodyCursorOneOffsetMin)
                .optional()
                .describe('Caret offset in the plain text of the focused editable element, in UTF-16 code units.'),
            list_item_index: zod
                .number()
                .min(notebooksCollabPresenceCreateBodyCursorOneListItemIndexMin)
                .optional()
                .describe('Index of the focused list item when the caret is inside a list block.'),
        })
        .describe("The caller's caret position, broadcast to other clients on this notebook's collab stream."),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksCollabSaveCreateBodyTextContentDefault = ``

export const NotebooksCollabSaveCreateBody = /* @__PURE__ */ zod.object({
    client_id: zod.string().describe('Unique identifier for the client session.'),
    version: zod.number().describe("The collab version the client's steps are based on."),
    steps: zod.array(zod.unknown()).describe('List of ProseMirror step JSON objects to apply.'),
    content: zod.unknown().describe('The resulting ProseMirror document after applying the steps locally.'),
    text_content: zod
        .string()
        .default(notebooksCollabSaveCreateBodyTextContentDefault)
        .describe('Plain text for search indexing.'),
    title: zod.string().optional().describe('Updated notebook title.'),
    cursor_head: zod.number().nullish().describe('ProseMirror cursor head position after applying steps.'),
})

/**
 * Completions for the cursor position in a Python cell, from the notebook's running kernel. Returns no matches when no kernel is running or the kernel is busy, and never starts one.
 */
export const notebooksKernelCompleteCreateBodyCodeMax = 100000

export const notebooksKernelCompleteCreateBodyCursorPosMin = 0

export const NotebooksKernelCompleteCreateBody = /* @__PURE__ */ zod.object({
    code: zod
        .string()
        .max(notebooksKernelCompleteCreateBodyCodeMax)
        .describe('The full source of the cell being edited.'),
    cursor_pos: zod
        .number()
        .min(notebooksKernelCompleteCreateBodyCursorPosMin)
        .describe('Character offset of the cursor in `code`, counting from 0.'),
})

/**
 * Set the notebook's kernel compute configuration. Applies at sandbox provision time: a currently running kernel keeps its resources until restarted.
 */
export const NotebooksKernelConfigCreateBody = /* @__PURE__ */ zod.object({
    cpu_cores: zod
        .number()
        .optional()
        .describe("CPU cores for the notebook's sandbox kernel; must be a supported option."),
    memory_gb: zod
        .number()
        .optional()
        .describe("Memory in GB for the notebook's sandbox kernel; must be a supported option."),
    idle_timeout_seconds: zod
        .number()
        .optional()
        .describe(
            'Maximum lifetime of the sandbox kernel in seconds. It shuts down this long after it starts, even while in use. A running kernel keeps its current lifetime until it restarts.'
        ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksKernelExecuteCreateBodyTitleMax = 256

export const notebooksKernelExecuteCreateBodyVersionMin = -2147483648
export const notebooksKernelExecuteCreateBodyVersionMax = 2147483647

export const notebooksKernelExecuteCreateBodyVariablesItemNameMax = 200

export const notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppDraftOneTitleDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppDraftOneDescriptionDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneDescriptionMax = 2000

export const notebooksKernelExecuteCreateBodyAppDraftOneFullWidthDefault = false
export const notebooksKernelExecuteCreateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppPublishedOneTitleDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksKernelExecuteCreateBodyAppPublishedOneFullWidthDefault = false
export const notebooksKernelExecuteCreateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksKernelExecuteCreateBodyAppRevisionMin = 0

export const NotebooksKernelExecuteCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksKernelExecuteCreateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksKernelExecuteCreateBodyVersionMin)
        .max(notebooksKernelExecuteCreateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksKernelExecuteCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelExecuteCreateBodyAppDraftOneTitleMax)
                    .default(notebooksKernelExecuteCreateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelExecuteCreateBodyAppDraftOneDescriptionMax)
                    .default(notebooksKernelExecuteCreateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelExecuteCreateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelExecuteCreateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelExecuteCreateBodyAppPublishedOneTitleMax)
                    .default(notebooksKernelExecuteCreateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelExecuteCreateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksKernelExecuteCreateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelExecuteCreateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax
                                        )
                                )
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelExecuteCreateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksKernelExecuteCreateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The signature and docstring of the name at the cursor in a Python cell, from the notebook's running kernel. Returns found=false when no kernel is running or the kernel is busy.
 */
export const notebooksKernelInspectCreateBodyCodeMax = 100000

export const notebooksKernelInspectCreateBodyCursorPosMin = 0

export const notebooksKernelInspectCreateBodyDetailLevelDefault = 0
export const notebooksKernelInspectCreateBodyDetailLevelMin = 0
export const notebooksKernelInspectCreateBodyDetailLevelMax = 1

export const NotebooksKernelInspectCreateBody = /* @__PURE__ */ zod.object({
    code: zod
        .string()
        .max(notebooksKernelInspectCreateBodyCodeMax)
        .describe('The full source of the cell being edited.'),
    cursor_pos: zod
        .number()
        .min(notebooksKernelInspectCreateBodyCursorPosMin)
        .describe('Character offset of the cursor in `code`, counting from 0.'),
    detail_level: zod
        .number()
        .min(notebooksKernelInspectCreateBodyDetailLevelMin)
        .max(notebooksKernelInspectCreateBodyDetailLevelMax)
        .default(notebooksKernelInspectCreateBodyDetailLevelDefault)
        .describe('0 for the signature and docstring, 1 to add the source when the kernel can find it.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksKernelRestartCreateBodyTitleMax = 256

export const notebooksKernelRestartCreateBodyVersionMin = -2147483648
export const notebooksKernelRestartCreateBodyVersionMax = 2147483647

export const notebooksKernelRestartCreateBodyVariablesItemNameMax = 200

export const notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksKernelRestartCreateBodyAppDraftOneTitleDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneTitleMax = 256

export const notebooksKernelRestartCreateBodyAppDraftOneDescriptionDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneDescriptionMax = 2000

export const notebooksKernelRestartCreateBodyAppDraftOneFullWidthDefault = false
export const notebooksKernelRestartCreateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksKernelRestartCreateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksKernelRestartCreateBodyAppPublishedOneTitleDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneTitleMax = 256

export const notebooksKernelRestartCreateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksKernelRestartCreateBodyAppPublishedOneFullWidthDefault = false
export const notebooksKernelRestartCreateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksKernelRestartCreateBodyAppRevisionMin = 0

export const NotebooksKernelRestartCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksKernelRestartCreateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksKernelRestartCreateBodyVersionMin)
        .max(notebooksKernelRestartCreateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksKernelRestartCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelRestartCreateBodyAppDraftOneTitleMax)
                    .default(notebooksKernelRestartCreateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelRestartCreateBodyAppDraftOneDescriptionMax)
                    .default(notebooksKernelRestartCreateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelRestartCreateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelRestartCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelRestartCreateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelRestartCreateBodyAppPublishedOneTitleMax)
                    .default(notebooksKernelRestartCreateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelRestartCreateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksKernelRestartCreateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelRestartCreateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax
                                        )
                                )
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelRestartCreateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksKernelRestartCreateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksKernelStartCreateBodyTitleMax = 256

export const notebooksKernelStartCreateBodyVersionMin = -2147483648
export const notebooksKernelStartCreateBodyVersionMax = 2147483647

export const notebooksKernelStartCreateBodyVariablesItemNameMax = 200

export const notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksKernelStartCreateBodyAppDraftOneTitleDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneTitleMax = 256

export const notebooksKernelStartCreateBodyAppDraftOneDescriptionDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneDescriptionMax = 2000

export const notebooksKernelStartCreateBodyAppDraftOneFullWidthDefault = false
export const notebooksKernelStartCreateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksKernelStartCreateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksKernelStartCreateBodyAppPublishedOneTitleDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneTitleMax = 256

export const notebooksKernelStartCreateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksKernelStartCreateBodyAppPublishedOneFullWidthDefault = false
export const notebooksKernelStartCreateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksKernelStartCreateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksKernelStartCreateBodyAppRevisionMin = 0

export const NotebooksKernelStartCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksKernelStartCreateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksKernelStartCreateBodyVersionMin)
        .max(notebooksKernelStartCreateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksKernelStartCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelStartCreateBodyAppDraftOneTitleMax)
                    .default(notebooksKernelStartCreateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelStartCreateBodyAppDraftOneDescriptionMax)
                    .default(notebooksKernelStartCreateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelStartCreateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelStartCreateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod.string().max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelStartCreateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelStartCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelStartCreateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelStartCreateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelStartCreateBodyAppPublishedOneTitleMax)
                    .default(notebooksKernelStartCreateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelStartCreateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksKernelStartCreateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelStartCreateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelStartCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelStartCreateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksKernelStartCreateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksKernelStopCreateBodyTitleMax = 256

export const notebooksKernelStopCreateBodyVersionMin = -2147483648
export const notebooksKernelStopCreateBodyVersionMax = 2147483647

export const notebooksKernelStopCreateBodyVariablesItemNameMax = 200

export const notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemIdMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemTitleMax = 256

export const notebooksKernelStopCreateBodyAppDraftOneTitleDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneTitleMax = 256

export const notebooksKernelStopCreateBodyAppDraftOneDescriptionDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneDescriptionMax = 2000

export const notebooksKernelStopCreateBodyAppDraftOneFullWidthDefault = false
export const notebooksKernelStopCreateBodyAppDraftOneTabsItemIdMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneTabsItemTitleMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemIdMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTabIdMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTitleDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTitleMax = 256

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemWidthDefault = 12
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemWidthMax = 12

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemHeightMin = 120
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemHeightMax = 1600

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemNodeIdDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemNodeIdMax = 160

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTextDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTextMax = 20000

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemVariableDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemVariableMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemEndVariableDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemEndVariableMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemTableColumnsMax = 9

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionColumnMax = 256

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionsMax = 100

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemMinDefault = 0
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemMaxDefault = 100
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemStepDefault = 1
export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemStepMin = 0.000001

export const notebooksKernelStopCreateBodyAppDraftOneBlocksItemDisplayDefault = `output`
export const notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemIdMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemIdRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemTitleMax = 256

export const notebooksKernelStopCreateBodyAppPublishedOneTitleDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneTitleMax = 256

export const notebooksKernelStopCreateBodyAppPublishedOneDescriptionDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneDescriptionMax = 2000

export const notebooksKernelStopCreateBodyAppPublishedOneFullWidthDefault = false
export const notebooksKernelStopCreateBodyAppPublishedOneTabsItemIdMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneTabsItemTitleMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemIdMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTabIdMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTitleDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTitleMax = 256

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemWidthDefault = 12
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemWidthMax = 12

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemHeightMin = 120
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemHeightMax = 1600

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemNodeIdDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemNodeIdMax = 160

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax = 128

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax = 160

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTextDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTextMax = 20000

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemVariableDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemVariableMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemEndVariableDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemEndVariableMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemInputKindDefault = `auto`
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTableColumnsMax = 9

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionColumnDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionColumnMax = 256

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionsItemMax = 1000

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionsMax = 100

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax = 256

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax = 80

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault = ``
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax = 1200

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemMinDefault = 0
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemMaxDefault = 100
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemStepDefault = 1
export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemStepMin = 0.000001

export const notebooksKernelStopCreateBodyAppPublishedOneBlocksItemDisplayDefault = `output`
export const notebooksKernelStopCreateBodyAppRevisionMin = 0

export const NotebooksKernelStopCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(notebooksKernelStopCreateBodyTitleMax).nullish().describe('Title of the notebook.'),
    content: zod
        .unknown()
        .optional()
        .describe(
            'Notebook content as a ProseMirror JSON document. On create, the server stores it as a markdown notebook: one ph-markdown-notebook node that holds the converted markdown.'
        ),
    text_content: zod.string().nullish().describe('Plain text representation of the notebook content for search.'),
    version: zod
        .number()
        .min(notebooksKernelStopCreateBodyVersionMin)
        .max(notebooksKernelStopCreateBodyVersionMax)
        .optional()
        .describe(
            'Version number for optimistic concurrency control. Must match the current version when updating content.'
        ),
    deleted: zod.boolean().optional().describe('Whether the notebook has been soft-deleted.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksKernelStopCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables, in display order. A SQL cell reads one as a `{name}` placeholder and a Python cell as a global. Names must be unique.'
        ),
    restore_previous_app_release: zod.boolean().optional(),
    app_draft: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemIdMax)
                                .regex(notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelStopCreateBodyAppDraftOneTitleMax)
                    .default(notebooksKernelStopCreateBodyAppDraftOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelStopCreateBodyAppDraftOneDescriptionMax)
                    .default(notebooksKernelStopCreateBodyAppDraftOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelStopCreateBodyAppDraftOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTitleMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemWidthMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelStopCreateBodyAppDraftOneBlocksItemHeightMin)
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemNodeIdMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTextMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemVariableMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemEndVariableMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod.string().max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneTabIdMax)
                                            .default(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelStopCreateBodyAppDraftOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelStopCreateBodyAppDraftOneBlocksItemStepMin)
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelStopCreateBodyAppDraftOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Editable app layout. Does not change the published layout.'),
    app_published: zod
        .union([
            zod.object({
                chart_settings: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemIdMax)
                                .regex(notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemIdRegExp)
                                .describe('Stable ID of a generated chart or metric wrapper.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneChartSettingsItemTitleMax)
                                .optional()
                                .describe('Title displayed above the chart or metric.'),
                            color: zod
                                .enum(['blue', 'purple', 'green', 'orange', 'red'])
                                .describe(
                                    '\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                )
                                .optional()
                                .describe(
                                    'Chart palette accent.\n\n\* `blue` - Blue\n\* `purple` - Purple\n\* `green` - Green\n\* `orange` - Orange\n\* `red` - Red'
                                ),
                            number_format: zod
                                .enum(['number', 'integer', 'compact', 'percent'])
                                .describe(
                                    '\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                )
                                .optional()
                                .describe(
                                    'Number formatting; percent expects a fraction between zero and one.\n\n\* `number` - Number\n\* `integer` - Whole number\n\* `compact` - Compact\n\* `percent` - Percent'
                                ),
                            show_legend: zod.boolean().optional().describe('Whether to display the chart legend.'),
                        })
                    )
                    .optional()
                    .describe(
                        'Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.'
                    ),
                presentation: zod
                    .enum(['canvas', 'grid'])
                    .describe('\* `canvas` - Canvas\n\* `grid` - Grid')
                    .optional()
                    .describe(
                        'A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.\n\n\* `canvas` - Canvas\n\* `grid` - Grid'
                    ),
                title: zod
                    .string()
                    .max(notebooksKernelStopCreateBodyAppPublishedOneTitleMax)
                    .default(notebooksKernelStopCreateBodyAppPublishedOneTitleDefault)
                    .describe('App title, falling back to the notebook title.'),
                description: zod
                    .string()
                    .max(notebooksKernelStopCreateBodyAppPublishedOneDescriptionMax)
                    .default(notebooksKernelStopCreateBodyAppPublishedOneDescriptionDefault)
                    .describe('Description displayed below the app title.'),
                full_width: zod
                    .boolean()
                    .default(notebooksKernelStopCreateBodyAppPublishedOneFullWidthDefault)
                    .describe('Use all available width instead of a centered page.'),
                tabs: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneTabsItemIdMax)
                                .describe('Stable tab identifier.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneTabsItemTitleMax)
                                .describe('Tab label.'),
                        })
                    )
                    .describe('Ordered app tabs.'),
                blocks: zod
                    .array(
                        zod.object({
                            id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemIdMax)
                                .describe('Stable component identifier within the app.'),
                            kind: zod
                                .enum(['cell', 'widget', 'text', 'input', 'divider'])
                                .describe(
                                    '\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                )
                                .describe(
                                    'Type of app component.\n\n\* `cell` - Notebook cell\n\* `widget` - App widget\n\* `text` - Text\n\* `input` - Input\n\* `divider` - Divider'
                                ),
                            tab_id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTabIdMax)
                                .describe('Tab containing this component.'),
                            title: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTitleMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTitleDefault)
                                .describe('Optional component title.'),
                            width: zod
                                .number()
                                .min(1)
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemWidthMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemWidthDefault)
                                .describe('Width in a twelve-column grid.'),
                            height: zod
                                .number()
                                .min(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemHeightMin)
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemHeightMax)
                                .optional()
                                .describe('Card height in pixels. Omit for automatic height.'),
                            node_id: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemNodeIdMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemNodeIdDefault)
                                .describe('Source notebook cell ID or app widget placement ID.'),
                            widget_version_id: zod
                                .uuid()
                                .optional()
                                .describe(
                                    'Generated version frozen in this app release. Assigned by the server on publication.'
                                ),
                            canvas_exports: zod
                                .array(
                                    zod.object({
                                        slot: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSlotMax
                                            )
                                            .describe('Dataframe slot read by the React canvas.'),
                                        source_node_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemCanvasExportsItemSourceNodeIdMax
                                            )
                                            .describe('Stable ID of the notebook SQL cell supplying this slot.'),
                                    })
                                )
                                .optional()
                                .describe(
                                    'Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.'
                                ),
                            text: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTextMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTextDefault)
                                .describe('Markdown for a text component.'),
                            variable: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemVariableMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemVariableDefault)
                                .describe('Notebook variable controlled by an input.'),
                            end_variable: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemEndVariableMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemEndVariableDefault)
                                .describe('End date variable for a date range.'),
                            input_kind: zod
                                .enum(['auto', 'select', 'query_select', 'date_range', 'slider', 'table'])
                                .describe(
                                    '\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                )
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemInputKindDefault)
                                .describe(
                                    'Control used for an input.\n\n\* `auto` - Automatic\n\* `select` - Dropdown\n\* `query_select` - Query dropdown\n\* `date_range` - Date range\n\* `slider` - Slider\n\* `table` - Editable table'
                                ),
                            table_columns: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTableColumnsItemMax)
                                )
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemTableColumnsMax)
                                .optional()
                                .describe(
                                    'Additional list variables displayed alongside the first column of a table input.'
                                ),
                            option_column: zod
                                .string()
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionColumnMax)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionColumnDefault)
                                .describe('Column supplying choices for a query dropdown.'),
                            options: zod
                                .array(
                                    zod
                                        .string()
                                        .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionsItemMax)
                                )
                                .max(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemOptionsMax)
                                .optional()
                                .describe('Allowed values for a dropdown.'),
                            selection: zod
                                .union([
                                    zod.object({
                                        column: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneColumnMax
                                            )
                                            .describe('Result column whose selected value sets the input.'),
                                        variable: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneVariableMax
                                            )
                                            .describe('Published input to update.'),
                                        tab_id: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdMax
                                            )
                                            .default(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneTabIdDefault
                                            )
                                            .describe('Tab to open after selection.'),
                                        condition: zod
                                            .string()
                                            .max(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneConditionMax
                                            )
                                            .default(
                                                notebooksKernelStopCreateBodyAppPublishedOneBlocksItemSelectionOneConditionDefault
                                            )
                                            .describe('Optional Hog condition over row, value, and inputs.'),
                                        condition_bytecode: zod
                                            .array(zod.unknown())
                                            .optional()
                                            .describe('Hog bytecode compiled by the server for this selection.'),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('Action when a viewer selects a result.'),
                            min: zod
                                .number()
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemMinDefault)
                                .describe('Slider minimum.'),
                            max: zod
                                .number()
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemMaxDefault)
                                .describe('Slider maximum.'),
                            step: zod
                                .number()
                                .min(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemStepMin)
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemStepDefault)
                                .describe('Slider increment.'),
                            display: zod
                                .enum(['output', 'source', 'both'])
                                .describe('\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output')
                                .default(notebooksKernelStopCreateBodyAppPublishedOneBlocksItemDisplayDefault)
                                .describe(
                                    'Whether to display cell source, output, or both.\n\n\* `output` - Output\n\* `source` - Source\n\* `both` - Source and output'
                                ),
                        })
                    )
                    .describe('Ordered components, arranged in rows within each tab.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Publish this layout with the saved notebook sources and input defaults. Null unpublishes the app.'),
    app_revision: zod
        .number()
        .min(notebooksKernelStopCreateBodyAppRevisionMin)
        .optional()
        .describe('Current app revision. Required when saving or publishing a layout; stale revisions return 409.'),
    _create_in_folder: zod.string().optional(),
})

/**
 * Run every SQL and Python cell of a markdown notebook, in document order, stopping at the first cell that does not finish. Returns as soon as the run starts; poll the run status endpoint until the status is terminal.
 */
export const notebooksRunsCreateBodyIncludePreparedInsightsDefault = false
export const notebooksRunsCreateBodyVariablesItemNameMax = 200

export const NotebooksRunsCreateBody = /* @__PURE__ */ zod.object({
    include_prepared_insights: zod
        .boolean()
        .default(notebooksRunsCreateBodyIncludePreparedInsightsDefault)
        .describe('Include prepared embedded insights when refreshing a dashboard widget.'),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksRunsCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            "Replace the notebook's variables with this list before the run starts, so the results match what the document declares. Omit it to run with the variables already saved."
        ),
})

/**
 * Dispatch an asynchronous run of a notebook SQL or Python cell. Returns a run_id immediately; poll the run result endpoint until the status is terminal. One run at a time per notebook. HogQL runs without a connection or kernel are always available.
 */
export const notebooksSqlV2RunCreateBodyReuseResultsDefault = false
export const notebooksSqlV2RunCreateBodyNodeTypeDefault = `hogql`
export const notebooksSqlV2RunCreateBodyOutputNameDefault = ``
export const notebooksSqlV2RunCreateBodyRefsKindDefault = `hogql`
export const notebooksSqlV2RunCreateBodyVariablesItemNameMax = 200

export const notebooksSqlV2RunCreateBodySendRawQueryDefault = false

export const NotebooksSqlV2RunCreateBody = /* @__PURE__ */ zod.object({
    reuse_results: zod
        .boolean()
        .default(notebooksSqlV2RunCreateBodyReuseResultsDefault)
        .describe(
            "Reuse the requesting user's running or completed HogQL run with the same cell and resolved query from the last hour. Does not apply to token-only callers, kernel runs, or connection runs."
        ),
    node_id: zod.string().describe('ProseMirror node id of the SQLV2 node being run.'),
    node_type: zod
        .enum(['hogql', 'python'])
        .describe('\* `hogql` - hogql\n\* `python` - python')
        .default(notebooksSqlV2RunCreateBodyNodeTypeDefault)
        .describe(
            "Execution kind. 'hogql' is a SQL node — pushed to ClickHouse, or rerouted to the sandbox's DuckDB when it references a local frame; 'python' runs the code in the sandbox kernel, materializing referenced upstream nodes as pandas frames first.\n\n\* `hogql` - hogql\n\* `python` - python"
        ),
    code: zod
        .string()
        .describe("The node's source — SQL for a hogql node, Python for a python node. Must not be blank."),
    output_name: zod
        .string()
        .default(notebooksSqlV2RunCreateBodyOutputNameDefault)
        .describe(
            'Kernel nodes only: the dataframe variable to bind the result to in the kernel namespace (a python node falls back to the last expression for its preview).'
        ),
    refs: zod
        .record(
            zod.string(),
            zod.object({
                node_id: zod.string().describe('ProseMirror node id of the upstream node this name points at.'),
                kind: zod
                    .enum(['hogql', 'local'])
                    .describe('\* `hogql` - hogql\n\* `local` - local')
                    .default(notebooksSqlV2RunCreateBodyRefsKindDefault)
                    .describe(
                        "What the name resolves to: 'hogql' is a SQL node's query definition (resolved to its last-run HogQL); 'local' is a dataframe a Python node bound in the kernel namespace.\n\n\* `hogql` - hogql\n\* `local` - local"
                    ),
            })
        )
        .optional()
        .describe(
            "Available upstream nodes, keyed by dataframe name. A SQL node inlines referenced hogql refs as CTEs — unless it references a local ref, which reroutes the run to the sandbox's DuckDB; a python node materializes the hogql refs its code reads as pandas frames."
        ),
    variables: zod
        .array(
            zod
                .object({
                    name: zod
                        .string()
                        .max(notebooksSqlV2RunCreateBodyVariablesItemNameMax)
                        .describe(
                            'Identifier the cell reads: `{name}` in a SQL cell, a plain global in a Python cell.'
                        ),
                    type: zod
                        .string()
                        .describe(
                            "Variable type: 'string', 'number', 'boolean', 'date', or 'list' (an array of strings). Unknown types read as 'string'."
                        ),
                    value: zod
                        .unknown()
                        .optional()
                        .describe(
                            "The variable's current value. A 'date' is an absolute date or datetime in ISO 8601 form ('2025-01-31', '2025-01-31T09:00:00Z'); relative expressions such as '-7d' are rejected."
                        ),
                })
                .describe("One notebook-level variable. Shared by the notebook's own `variables` field and a run body.")
        )
        .optional()
        .describe(
            'Notebook-level variables in scope for this run. A SQL node has each `{name}` bound to its value before dispatch; a Python node gets them as globals in the kernel namespace. A SQL node reading a `{name}` that is absent here fails the dispatch.'
        ),
    connection_id: zod
        .uuid()
        .nullish()
        .describe(
            "SQL nodes only: id of a direct-query-capable external data source to run against instead of PostHog's ClickHouse. Omit to query PostHog."
        ),
    send_raw_query: zod
        .boolean()
        .default(notebooksSqlV2RunCreateBodySendRawQueryDefault)
        .describe(
            'Send the code to the selected connection verbatim instead of compiling it from HogQL first. Ignored without connection_id, and incompatible with references to other cells.'
        ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksWidgetSnapshotCreateBodyNodeIdMax = 128

export const NotebooksWidgetSnapshotCreateBody = /* @__PURE__ */ zod.object({
    node_id: zod
        .string()
        .max(notebooksWidgetSnapshotCreateBodyNodeIdMax)
        .describe('Notebook widget node to add to a dashboard.'),
    version_id: zod.uuid().describe('Immutable widget version to keep on the dashboard.'),
    notebook_run_id: zod
        .uuid()
        .optional()
        .describe('Completed whole-notebook run supplying every input after refresh.'),
    previous_snapshot_id: zod
        .uuid()
        .optional()
        .describe('Snapshot being refreshed; its version and input mappings must match.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksWidgetSnapshotPublishBodyNodeIdMax = 128

export const notebooksWidgetSnapshotPublishBodyNameDefault = ``
export const notebooksWidgetSnapshotPublishBodyNameMax = 400

export const NotebooksWidgetSnapshotPublishBody = /* @__PURE__ */ zod.object({
    node_id: zod
        .string()
        .max(notebooksWidgetSnapshotPublishBodyNodeIdMax)
        .describe('Notebook widget node to add to a dashboard.'),
    version_id: zod.uuid().describe('Immutable widget version to keep on the dashboard.'),
    notebook_run_id: zod
        .uuid()
        .optional()
        .describe('Completed whole-notebook run supplying every input after refresh.'),
    previous_snapshot_id: zod
        .uuid()
        .optional()
        .describe('Snapshot being refreshed; its version and input mappings must match.'),
    dashboard_id: zod.number().min(1).optional().describe('Dashboard to add the widget to.'),
    tile_id: zod.number().min(1).optional().describe('Existing dashboard tile to refresh.'),
    name: zod
        .string()
        .max(notebooksWidgetSnapshotPublishBodyNameMax)
        .default(notebooksWidgetSnapshotPublishBodyNameDefault)
        .describe('Title for a new dashboard widget.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const NotebooksWidgetAttachBody = /* @__PURE__ */ zod.object({
    widget_id: zod.uuid().describe('Reusable widget to place in this notebook node.'),
    version_id: zod
        .uuid()
        .nullish()
        .describe("Version to pin, or null to follow the reusable widget's latest version."),
    input_bindings: zod
        .record(
            zod.string(),
            zod.object({
                source: zod.string(),
                hog: zod.string().optional(),
            })
        )
        .optional()
        .describe(
            'Notebook-local input mappings keyed by contract slot. Each value names a source dataframe and may include pure Hog source for reshaping its rows.'
        ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const NotebooksWidgetCancelBody = /* @__PURE__ */ zod.object({
    generation_id: zod.uuid().describe('Generation job to cancel.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const NotebooksWidgetForkBody = /* @__PURE__ */ zod.object({
    version_id: zod
        .uuid()
        .nullish()
        .describe("Immutable version to fork, or null to copy the placement's pinned or latest version."),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksWidgetGenerateBodyPromptMax = 50000

export const notebooksWidgetGenerateBodyModelDefault = `claude-sonnet-5-5`
export const notebooksWidgetGenerateBodyGenerationOperationDefault = `regenerate`
export const notebooksWidgetGenerateBodyDataframesItemMax = 128

export const notebooksWidgetGenerateBodyDataframesMax = 32

export const NotebooksWidgetGenerateBody = /* @__PURE__ */ zod.object({
    prompt: zod
        .string()
        .max(notebooksWidgetGenerateBodyPromptMax)
        .describe(
            'Instructions for the generated widget. Initial and improvement instructions accept up to 20,000 characters; regeneration accepts complete instructions up to 50,000 characters.'
        ),
    generation_id: zod.uuid().describe('Idempotency key for this generation job.'),
    model: zod
        .enum(['claude-haiku-5-5', 'claude-sonnet-5', 'claude-sonnet-5-5', 'claude-opus-5-5'])
        .describe(
            '\* `claude-haiku-5-5` - claude-haiku-5-5\n\* `claude-sonnet-5` - claude-sonnet-5\n\* `claude-sonnet-5-5` - claude-sonnet-5-5\n\* `claude-opus-5-5` - claude-opus-5-5'
        )
        .default(notebooksWidgetGenerateBodyModelDefault)
        .describe(
            'AI model used to generate the widget.\n\n\* `claude-haiku-5-5` - claude-haiku-5-5\n\* `claude-sonnet-5` - claude-sonnet-5\n\* `claude-sonnet-5-5` - claude-sonnet-5-5\n\* `claude-opus-5-5` - claude-opus-5-5'
        ),
    generation_operation: zod
        .enum(['initial', 'regenerate', 'improve'])
        .describe('\* `initial` - initial\n\* `regenerate` - regenerate\n\* `improve` - improve')
        .default(notebooksWidgetGenerateBodyGenerationOperationDefault)
        .describe(
            'Whether to generate from scratch or improve the current source.\n\n\* `initial` - initial\n\* `regenerate` - regenerate\n\* `improve` - improve'
        ),
    expected_current_version_id: zod
        .uuid()
        .optional()
        .describe('Current widget version the improvement is based on. Required for improve operations.'),
    dataframes: zod
        .array(zod.string().max(notebooksWidgetGenerateBodyDataframesItemMax))
        .max(notebooksWidgetGenerateBodyDataframesMax)
        .optional()
        .describe(
            'Exact source dataframe names to inspect for this generation. Use [] for a canvas without data. Omit to use completed notebook dataframes.'
        ),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const NotebooksWidgetPinBody = /* @__PURE__ */ zod.object({
    version_id: zod
        .uuid()
        .nullable()
        .describe("Immutable version to pin, or null to follow the reusable widget's latest version."),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const notebooksWidgetPublishBodyNameMax = 400

export const notebooksWidgetPublishBodyDescriptionMax = 2000

export const notebooksWidgetPublishBodyTagsItemMax = 50

export const notebooksWidgetPublishBodyTagsMax = 10

export const NotebooksWidgetPublishBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(notebooksWidgetPublishBodyNameMax).describe('Name shown in the reusable widget catalog.'),
    description: zod
        .string()
        .max(notebooksWidgetPublishBodyDescriptionMax)
        .optional()
        .describe('Short explanation of what the reusable widget shows and when to use it.'),
    tags: zod
        .array(zod.string().max(notebooksWidgetPublishBodyTagsItemMax))
        .max(notebooksWidgetPublishBodyTagsMax)
        .optional()
        .describe('Searchable labels attached to the reusable widget.'),
})

/**
 * The API for interacting with Notebooks. This feature is in early access and the API can have breaking changes without announcement.
 */
export const NotebooksWidgetRevertBody = /* @__PURE__ */ zod.object({
    version_id: zod.uuid().describe('Earlier version to restore as a new version.'),
    expected_current_version_id: zod.uuid().describe('Current version used for optimistic concurrency.'),
})
