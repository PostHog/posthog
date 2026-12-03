import '../Nodes/NotebookNodeCohort'
import '../Nodes/NotebookNodeDashboard'
import '../Nodes/NotebookNodeCustomerJourney/NotebookNodeCustomerJourney'
import '../Nodes/NotebookNodeSQLV2'
import '../Nodes/NotebookNodeEarlyAccessFeature'
import '../Nodes/NotebookNodeEmbed'
import '../Nodes/NotebookNodeExperiment'
import '../Nodes/NotebookNodeErrorTrackingIssue'
import '../Nodes/NotebookNodeFlag'
import '../Nodes/NotebookNodeFlagCodeExample'
import '../Nodes/NotebookNodeGroup'
import '../Nodes/NotebookNodeGroupProperties'
import '../Nodes/NotebookNodeImage'
import '../Nodes/NotebookNodeIssues'
import '../Nodes/NotebookNodeLatex'
import '../Nodes/NotebookNodeLLMTrace'
import '../Nodes/NotebookNodeMap'
import '../Nodes/NotebookNodePerson'
import '../Nodes/NotebookNodePersonFeed/NotebookNodePersonFeed'
import '../Nodes/NotebookNodePersonProperties'
import '../Nodes/NotebookNodePlaylist'
import '../Nodes/NotebookNodePythonV2'
import '../Nodes/NotebookNodeQuery'
import '../Nodes/NotebookNodeRecording'
import '../Nodes/NotebookNodeRelatedGroups'
import '../Nodes/NotebookNodeSupportTickets'
import '../Nodes/NotebookNodeSurvey'
import '../Nodes/NotebookNodeAction'
import '../Nodes/NotebookNodeTaskCreate'
import '../Nodes/NotebookNodeUsageMetrics'
import '../Nodes/NotebookNodeZendeskTickets'
import '../Nodes/NotebookNodeWorkflow'

import clsx from 'clsx'
import { BindLogic, useMountedLogic, useValues } from 'kea'
import posthog from 'posthog-js'
import {
    type CSSProperties,
    type PointerEvent as ReactPointerEvent,
    useCallback,
    useContext,
    useEffect,
    useMemo,
    useRef,
    useState,
} from 'react'
import { useInView } from 'react-intersection-observer'

import { IconComment, IconImage } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSelect, LemonTextArea, lemonToast } from '@posthog/lemon-ui'
import {
    Button,
    Field,
    FieldDescription,
    FieldLabel,
    Input,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
    Text,
    Textarea,
} from '@posthog/quill'

import {
    COMMON_INSERT_COMMAND_CATEGORY,
    QUERY_SQL_INSERT_COMMAND_KEY,
    createMarkdownNotebookRegistry,
} from 'lib/components/MarkdownNotebook'
import { NotebookComponentToolbarExtrasContext } from 'lib/components/MarkdownNotebook/componentToolbarExtras'
import { wasNotebookNodeJustInserted } from 'lib/components/MarkdownNotebook/freshlyInserted'
import { isDiscussionCommentProps } from 'lib/components/MarkdownNotebook/markdown'
import {
    NotebookComponentBlockNode,
    NotebookComponentDefinition,
    NotebookComponentProps,
    NotebookComponentRenderProps,
    NotebookComponentRegistry,
    NotebookPropValue,
} from 'lib/components/MarkdownNotebook/types'
import { getSerializableProps, isNotebookPropValue } from 'lib/components/MarkdownNotebook/utils'
import { useUploadFiles } from 'lib/hooks/useUploadFiles'
import { LemonFileInput } from 'lib/lemon-ui/LemonFileInput'
import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { uuid } from 'lib/utils/dom'

import 'products/notebooks/frontend/NotebookNodeGeneratedWidget/NotebookNodeGeneratedWidget'
import { notebookExportLogic } from 'products/notebooks/frontend/notebookExportLogic'
import { NotebookGeneratedWidgetRunButton } from 'products/notebooks/frontend/NotebookNodeGeneratedWidget/NotebookGeneratedWidgetRunButton'

import { NODE_ICONS } from '../nodeIcons'
import { NotebookCodeCellRunButton } from '../Nodes/components/NotebookCodeCellRunButton'
import { NotebookNodeContext } from '../Nodes/NotebookNodeContext'
import { notebookNodeLogic } from '../Nodes/notebookNodeLogic'
import { getNotebookWidgetViewMenuItem } from '../notebookWidgetMenu'
import { CreatePostHogWidgetNodeOptions, NotebookNodeAttributes, NotebookNodeType } from '../types'
import { KNOWN_NODES } from '../utils'
import { NotebookDiscussionComment, getNotebookDiscussionCommentTitle } from './MarkdownNotebookDiscussionComment'
import { MarkdownNotebookNodeAttributeInput } from './MarkdownNotebookNodeAttributeInput'
import { getSqlV2PropsFromQueryProp } from './markdownNotebookV2'
import { notebookLogic } from './notebookLogic'

const INTERNAL_MARKDOWN_NODE_ATTRIBUTE_KEYS = new Set([
    'height',
    'nodeId',
    '__init',
    'children',
    'tabId',
    'placement',
    'view',
])

const NUMERIC_MARKDOWN_NODE_ATTRIBUTE_KEYS: Partial<Record<NotebookNodeType, string[]>> = {
    [NotebookNodeType.Cohort]: ['id'],
    [NotebookNodeType.Experiment]: ['id'],
    [NotebookNodeType.Dashboard]: ['id'],
    [NotebookNodeType.Action]: ['id'],
    [NotebookNodeType.Group]: ['groupTypeIndex'],
}

const MARKDOWN_NODE_ATTRIBUTE_LABELS: Partial<Record<NotebookNodeType, Record<string, string>>> = {
    [NotebookNodeType.Cohort]: {
        id: 'Cohort ID',
    },
    [NotebookNodeType.Dashboard]: {
        id: 'Dashboard ID',
    },
    [NotebookNodeType.Action]: {
        id: 'Action ID',
    },
    [NotebookNodeType.EarlyAccessFeature]: {
        id: 'Early access feature ID',
    },
    [NotebookNodeType.Experiment]: {
        id: 'Experiment ID',
    },
    [NotebookNodeType.FeatureFlag]: {
        id: 'Feature flag ID or key',
    },
    [NotebookNodeType.FeatureFlagCodeExample]: {
        id: 'Feature flag ID or key',
    },
    [NotebookNodeType.Group]: {
        groupTypeIndex: 'Group type index',
        id: 'Group key',
    },
    [NotebookNodeType.Recording]: {
        id: 'Session recording ID',
    },
    [NotebookNodeType.RecordingPlaylist]: {
        id: 'Recording playlist ID',
    },
    [NotebookNodeType.ErrorTrackingIssue]: {
        id: 'Error tracking issue ID',
    },
    [NotebookNodeType.LLMTrace]: {
        id: 'LLM trace ID',
    },
    [NotebookNodeType.Workflow]: {
        id: 'Workflow ID',
    },
    [NotebookNodeType.Person]: {
        distinctId: 'Distinct ID',
        id: 'Person UUID',
    },
    [NotebookNodeType.Survey]: {
        id: 'Survey ID',
    },
    [NotebookNodeType.ZendeskTickets]: {
        groupKey: 'Group key',
        personId: 'Person UUID',
    },
}

export const MARKDOWN_TAG_TO_NOTEBOOK_NODE_TYPE: Partial<Record<string, NotebookNodeType>> = {
    Query: NotebookNodeType.Query,
    Insight: NotebookNodeType.Query,
    Dashboard: NotebookNodeType.Dashboard,
    Action: NotebookNodeType.Action,
    Workflow: NotebookNodeType.Workflow,
    PythonV2: NotebookNodeType.PythonV2,
    SQLV2: NotebookNodeType.SQLV2,
    Widget: NotebookNodeType.GeneratedWidget,
    Recording: NotebookNodeType.Recording,
    RecordingPlaylist: NotebookNodeType.RecordingPlaylist,
    FeatureFlag: NotebookNodeType.FeatureFlag,
    FeatureFlagCodeExample: NotebookNodeType.FeatureFlagCodeExample,
    Experiment: NotebookNodeType.Experiment,
    EarlyAccessFeature: NotebookNodeType.EarlyAccessFeature,
    Survey: NotebookNodeType.Survey,
    Person: NotebookNodeType.Person,
    Group: NotebookNodeType.Group,
    Cohort: NotebookNodeType.Cohort,
    Backlink: NotebookNodeType.Backlink,
    ReplayTimestamp: NotebookNodeType.ReplayTimestamp,
    Image: NotebookNodeType.Image,
    PersonFeed: NotebookNodeType.PersonFeed,
    PersonProperties: NotebookNodeType.PersonProperties,
    GroupProperties: NotebookNodeType.GroupProperties,
    Map: NotebookNodeType.Map,
    Embed: NotebookNodeType.Embed,
    Latex: NotebookNodeType.Latex,
    TaskCreate: NotebookNodeType.TaskCreate,
    LLMTrace: NotebookNodeType.LLMTrace,
    Issues: NotebookNodeType.Issues,
    ErrorTrackingIssue: NotebookNodeType.ErrorTrackingIssue,
    UsageMetrics: NotebookNodeType.UsageMetrics,
    ZendeskTickets: NotebookNodeType.ZendeskTickets,
    RelatedGroups: NotebookNodeType.RelatedGroups,
    CustomerJourney: NotebookNodeType.CustomerJourney,
    SupportTickets: NotebookNodeType.SupportTickets,
}

const INSIGHT_NOTEBOOK_NODE_OPTIONS: CreatePostHogWidgetNodeOptions<any> = {
    ...KNOWN_NODES[NotebookNodeType.Query],
    editableTitle: false,
}
const INLINE_QUERY_NOTEBOOK_NODE_OPTIONS: CreatePostHogWidgetNodeOptions<any> = {
    ...KNOWN_NODES[NotebookNodeType.Query],
    attributes: {
        query: KNOWN_NODES[NotebookNodeType.Query].attributes.query,
        isDefaultFilterApplied: KNOWN_NODES[NotebookNodeType.Query].attributes.isDefaultFilterApplied,
        showSettings: KNOWN_NODES[NotebookNodeType.Query].attributes.showSettings,
        outputTab: KNOWN_NODES[NotebookNodeType.Query].attributes.outputTab,
        returnVariable: KNOWN_NODES[NotebookNodeType.Query].attributes.returnVariable,
        dataframeSource: KNOWN_NODES[NotebookNodeType.Query].attributes.dataframeSource,
        dataframeQuery: KNOWN_NODES[NotebookNodeType.Query].attributes.dataframeQuery,
        runId: KNOWN_NODES[NotebookNodeType.Query].attributes.runId,
        result: KNOWN_NODES[NotebookNodeType.Query].attributes.result,
        runStatus: KNOWN_NODES[NotebookNodeType.Query].attributes.runStatus,
    },
    defaultView: undefined,
    views: undefined,
}

function getMarkdownNodeOptions(tagName: string): CreatePostHogWidgetNodeOptions<any> | null {
    const nodeType = MARKDOWN_TAG_TO_NOTEBOOK_NODE_TYPE[tagName]

    if (tagName === 'Insight') {
        return INSIGHT_NOTEBOOK_NODE_OPTIONS
    }
    if (tagName === 'Query') {
        return INLINE_QUERY_NOTEBOOK_NODE_OPTIONS
    }
    return nodeType ? KNOWN_NODES[nodeType] : null
}

// The notebook shell closes input panels unless the node carries `showFilters`. New programmable
// blocks need immediate input, so opening the panel avoids an empty block with no visible next step.
const INPUT_PANEL_OPEN_PROPS: NotebookComponentProps = { showFilters: true }

export const MARKDOWN_NODE_DEFINITIONS: {
    tagName: string
    category: string
    label?: string
    EditComponent?: NotebookComponentDefinition['EditComponent']
    ToolbarComponent?: NotebookComponentDefinition['ToolbarComponent']
    exclusiveEditPanel?: boolean
    insertCommand?: NotebookComponentDefinition['insertCommand']
}[] = [
    { tagName: 'Query', category: 'Insight' },
    { tagName: 'Insight', category: 'Insight', label: 'Insight' },
    { tagName: 'Dashboard', category: 'Insight' },
    { tagName: 'Action', category: 'Data' },
    { tagName: 'Workflow', category: 'PostHog' },
    {
        tagName: 'PythonV2',
        category: 'Code',
        label: 'Python',
        ToolbarComponent: NotebookCodeCellRunButton,
        insertCommand: {
            // Sits next to SQL in the menu's top group, because the two cells do the same job in
            // a notebook. A separate "Code" group sits below the fold, where a person who is not
            // already looking for Python does not find it. Only the menu grouping moves. The
            // definition's category still drives the node's styling in the editor.
            category: COMMON_INSERT_COMMAND_CATEGORY,
            badge: 'New',
            aliases: ['python', 'py'],
            defaultProps: () => {
                const nodeId = uuid()
                return {
                    ...getDefaultPropsForNodeType(NotebookNodeType.PythonV2),
                    ...INPUT_PANEL_OPEN_PROPS,
                    nodeId,
                    returnVariable: `df_${nodeId.slice(0, 8)}`,
                }
            },
        },
    },
    {
        tagName: 'SQLV2',
        category: 'SQL',
        label: 'SQL',
        ToolbarComponent: NotebookCodeCellRunButton,
        insertCommand: {
            // Sits in the menu's top group, where the built-in SQL command it replaces used to be,
            // so SQL stays where people already reach for it. Only the menu grouping moves; the
            // definition's category still drives the node's SQL styling in the editor.
            category: COMMON_INSERT_COMMAND_CATEGORY,
            aliases: ['data', 'sql'],
            // New cells get a durable nodeId up front: parsed markdown block ids are content
            // fingerprints, so without a persisted id every prop change (running the cell
            // writes runId/result) would orphan the cell's run history and cross-cell refs.
            defaultProps: () => {
                const nodeId = uuid()
                return {
                    ...getDefaultPropsForNodeType(NotebookNodeType.SQLV2),
                    ...INPUT_PANEL_OPEN_PROPS,
                    nodeId,
                    returnVariable: `sql_df_${nodeId.slice(0, 8)}`,
                }
            },
        },
    },
    {
        tagName: 'Widget',
        category: 'Code',
        label: 'Widget',
        ToolbarComponent: NotebookGeneratedWidgetRunButton,
        insertCommand: {
            category: COMMON_INSERT_COMMAND_CATEGORY,
            badge: 'BETA',
            aliases: ['visualization', 'widget', '3d'],
            defaultProps: () => ({
                ...getDefaultPropsForNodeType(NotebookNodeType.GeneratedWidget),
                ...INPUT_PANEL_OPEN_PROPS,
                nodeId: uuid(),
            }),
        },
    },
    { tagName: 'RecordingPlaylist', category: 'Data', label: 'Session recordings' },
    { tagName: 'Experiment', category: 'Experiment' },
    { tagName: 'Image', category: 'Media', EditComponent: ImageEdit },
    { tagName: 'Embed', category: 'Media', EditComponent: EmbedEdit },
    { tagName: 'Latex', category: 'Media', label: 'LaTeX', EditComponent: LatexEdit },
    { tagName: 'FeatureFlag', category: 'PostHog', label: 'Feature flag' },
    { tagName: 'Survey', category: 'PostHog' },
    { tagName: 'Person', category: 'Data' },
    { tagName: 'Group', category: 'Data' },
    { tagName: 'Cohort', category: 'Data' },
    { tagName: 'Map', category: 'Data' },
    { tagName: 'Recording', category: 'Data' },
    { tagName: 'Backlink', category: 'PostHog' },
    { tagName: 'ReplayTimestamp', category: 'PostHog' },
    { tagName: 'PersonFeed', category: 'Data' },
    { tagName: 'PersonProperties', category: 'Data' },
    { tagName: 'GroupProperties', category: 'Data' },
    { tagName: 'TaskCreate', category: 'PostHog' },
    { tagName: 'LLMTrace', category: 'PostHog' },
    { tagName: 'Issues', category: 'PostHog' },
    { tagName: 'ErrorTrackingIssue', category: 'PostHog', label: 'Error tracking issue' },
    { tagName: 'UsageMetrics', category: 'PostHog' },
    { tagName: 'ZendeskTickets', category: 'PostHog' },
    { tagName: 'RelatedGroups', category: 'PostHog' },
    { tagName: 'CustomerJourney', category: 'PostHog' },
    { tagName: 'SupportTickets', category: 'PostHog' },
    { tagName: 'EarlyAccessFeature', category: 'PostHog', label: 'Early access feature' },
    {
        tagName: 'FeatureFlagCodeExample',
        category: 'PostHog',
        label: 'Feature flag code example',
    },
]

export const NOTEBOOK_MARKDOWN_REGISTRY: NotebookComponentRegistry = createMarkdownNotebookRegistry([
    ...MARKDOWN_NODE_DEFINITIONS.map((definition) => {
        const nodeType = MARKDOWN_TAG_TO_NOTEBOOK_NODE_TYPE[definition.tagName]
        const options = getMarkdownNodeOptions(definition.tagName)
        const label = definition.label ?? options?.titlePlaceholder ?? splitTagName(definition.tagName)

        return {
            tagName: definition.tagName,
            label,
            category: definition.category,
            icon: nodeType ? NODE_ICONS[nodeType] : undefined,
            defaultProps: () => getDefaultPropsForNodeType(nodeType),
            ViewComponent: RealNotebookNodeView,
            EditComponent: definition.EditComponent ?? RealNotebookNodeEdit,
            ToolbarComponent: definition.ToolbarComponent,
            exclusiveEditPanel: definition.exclusiveEditPanel,
            editableTitle: options?.editableTitle,
            persistNodeId: ['Widget', 'SQLV2', 'PythonV2', 'Insight', 'Query'].includes(definition.tagName),
            // Nodes with a Settings panel keep their filters toggle on read-only canvases
            // (customer profiles), where the panel is the only way to configure them.
            viewModeFilters: !!options?.Settings,
            insertCommand: definition.insertCommand,
            getTitle: (node: NotebookComponentBlockNode) =>
                getMarkdownNotebookNodeTitle(node, nodeType, options, label),
            getHref: (node: NotebookComponentBlockNode) => getMarkdownNotebookNodeHref(node, nodeType, options),
        }
    }),
    {
        // Overrides the default registry's authorial-note definition: the note flavor
        // (`text`, stored as `<!-- … -->`) renders through CommentBlock before the registry
        // is consulted, so this ViewComponent only ever sees the discussion flavor
        // (`ref` + `replies`, Google Docs-style threads anchored to a highlight).
        tagName: 'Comment',
        label: 'Comment',
        category: 'Text',
        description: 'Inline note, stored as a markdown comment',
        aliases: ['note', 'annotation', 'todo'],
        icon: <IconComment />,
        defaultProps: { text: '' },
        ViewComponent: NotebookDiscussionComment,
        EditComponent: NotebookDiscussionComment,
        exclusiveEditPanel: true,
        hideModeActions: true,
        insertCommand: {},
        getTitle: (node: NotebookComponentBlockNode) =>
            isDiscussionCommentProps(node.props)
                ? getNotebookDiscussionCommentTitle(node)
                : (getUnknownStringProp(node.props.text) ?? 'Comment'),
    },
])

// The built-in SQL command inserts a legacy Query cell; SQLV2 supplies the notebook's SQL command.
export const NOTEBOOK_HIDDEN_INSERT_COMMAND_KEYS = [QUERY_SQL_INSERT_COMMAND_KEY]

export function getMarkdownNotebookNodeTitle(
    node: NotebookComponentBlockNode,
    nodeType: NotebookNodeType | undefined,
    options: CreatePostHogWidgetNodeOptions<any> | null,
    fallback: string
): string | null {
    const attributes = getNodeAttributes(node.props, node.id, options, nodeType, false)
    const explicitTitle = getUnknownStringProp(attributes.title)

    if (explicitTitle && options?.editableTitle !== false) {
        return explicitTitle
    }

    if (nodeType === NotebookNodeType.Query) {
        if (attributes.id) {
            return fallback
        }
        // No fallback label: an unnamed/SQL query stays empty so the title field reads as "Add a title"
        return getQueryTitle(attributes.query)
    }
    if (nodeType === NotebookNodeType.Embed) {
        return getUnknownStringProp(attributes.src) ?? fallback
    }
    if (nodeType === NotebookNodeType.Image) {
        return (
            getUnknownStringProp(attributes.alt) ??
            getUnknownStringProp((attributes.file as { name?: unknown } | undefined)?.name) ??
            getUnknownStringProp(attributes.src) ??
            fallback
        )
    }
    if (nodeType === NotebookNodeType.PythonV2 || nodeType === NotebookNodeType.SQLV2) {
        // Never suggest the code/SQL body itself as a title — fall back to the language label
        return fallback
    }

    return (
        summarizeTitle(options?.serializedText?.(attributes)) ??
        getUnknownStringProp(attributes.name) ??
        getUnknownStringProp(attributes.id) ??
        fallback
    )
}

export function getMarkdownNotebookNodeHref(
    node: NotebookComponentBlockNode,
    nodeType: NotebookNodeType | undefined,
    options: CreatePostHogWidgetNodeOptions<any> | null
): string | null {
    // Reuse the legacy node's `href` (e.g. Query → urls.insightView/urls.insightNew) so saved and
    // ad-hoc insights, recordings, persons, etc. all expose a link to the underlying resource.
    if (!options?.href) {
        return null
    }
    const attributes = getNodeAttributes(node.props, node.id, options, nodeType, false)
    const href = typeof options.href === 'function' ? options.href(attributes) : options.href
    return href ?? null
}

export function getNotebookStringProp(value: NotebookPropValue | undefined): string | null {
    return typeof value === 'string' ? value : null
}

export function getNotebookObjectProp(value: NotebookPropValue | undefined): Record<string, NotebookPropValue> | null {
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null
}

export function getUnknownStringProp(value: unknown): string | null {
    return typeof value === 'string' && value.trim() ? value.trim() : null
}

export function getQueryTitle(queryValue: unknown): string | null {
    if (!queryValue || typeof queryValue !== 'object' || Array.isArray(queryValue)) {
        return null
    }

    const query = queryValue as Record<string, NotebookPropValue>
    const source = getNotebookObjectProp(query.source)
    const queryKind = getNotebookStringProp(query.kind)
    const sourceKind = getNotebookStringProp(source?.kind)

    if (queryKind === 'SavedInsightNode') {
        return getNotebookStringProp(query.name) ?? getNotebookStringProp(query.shortId) ?? 'Saved insight'
    }
    if (sourceKind === 'HogQLQuery') {
        // Leave SQL queries untitled initially — never suggest the SQL body or a generic label
        return null
    }
    if (sourceKind === 'TrendsQuery') {
        return source ? (getSeriesTitle(source) ?? 'Trend') : 'Trend'
    }
    if (sourceKind === 'FunnelsQuery') {
        return 'Funnel'
    }
    if (sourceKind === 'EventsQuery') {
        return 'Events'
    }
    if (sourceKind === 'ActorsQuery') {
        return 'People'
    }

    // Don't suggest raw schema kinds (e.g. "DataTableNode") as a title
    return null
}

export function getSeriesTitle(query: Record<string, NotebookPropValue>): string | null {
    const series = query.series
    if (!Array.isArray(series)) {
        return null
    }

    const events = series
        .map((seriesItem) => {
            const seriesObject = getNotebookObjectProp(seriesItem)
            return getNotebookStringProp(seriesObject?.event)
        })
        .filter(Boolean)

    return events.length ? events.join(', ') : null
}

export function summarizeTitle(value: string | null | undefined): string | null {
    const oneLineValue = value?.replace(/\s+/g, ' ').trim()
    if (!oneLineValue) {
        return null
    }
    return oneLineValue.length > 120 ? `${oneLineValue.slice(0, 117)}...` : oneLineValue
}

export function RealNotebookNodeView(props: NotebookComponentRenderProps): JSX.Element {
    return <RealNotebookNodeComponent {...props} />
}

export function RealNotebookNodeEdit(props: NotebookComponentRenderProps): JSX.Element {
    const notebookNodeType = MARKDOWN_TAG_TO_NOTEBOOK_NODE_TYPE[props.node.tagName]
    const options = getMarkdownNodeOptions(props.node.tagName)

    if (!options || !notebookNodeType) {
        return <div className="MarkdownNotebook__component-preview">Unsupported notebook node.</div>
    }

    if (!options.Settings) {
        return <RealNotebookNodeAttributeEdit {...props} notebookNodeType={notebookNodeType} options={options} />
    }

    return (
        <>
            <RealNotebookNodeIdentityAndViewEdit {...props} notebookNodeType={notebookNodeType} options={options} />
            <RealNotebookNodeComponent {...props} forceEditing editOnly />
        </>
    )
}

export function RealNotebookNodeIdentityAndViewEdit({
    node,
    updateProps,
    notebookNodeType,
    options,
}: NotebookComponentRenderProps & {
    notebookNodeType: NotebookNodeType
    options: CreatePostHogWidgetNodeOptions<any>
}): JSX.Element | null {
    const hasId = notebookNodeType !== NotebookNodeType.GeneratedWidget && 'id' in options.attributes
    if (!hasId && !options.views) {
        return null
    }

    const attributes = getNodeAttributes(node.props, node.id, options, notebookNodeType, true)

    return (
        <div className="MarkdownNotebook__component-form">
            {hasId ? (
                <RealNotebookNodeAttributeField
                    node={node}
                    updateProps={updateProps}
                    notebookNodeType={notebookNodeType}
                    attributeKey="id"
                    value={attributes.id}
                    autoFocus={wasNotebookNodeJustInserted(node.id)}
                />
            ) : null}
            {options.views ? (
                <RealNotebookNodeViewSelect node={node} updateProps={updateProps} options={options} />
            ) : null}
        </div>
    )
}

function RealNotebookNodeViewSelect({
    node,
    updateProps,
    options,
}: Pick<NotebookComponentRenderProps, 'node' | 'updateProps'> & {
    options: CreatePostHogWidgetNodeOptions<any>
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const defaultViewKey = options.defaultView?.key ?? ''
    const widgetView =
        typeof node.props.view === 'string' && (node.props.view === defaultViewKey || options.views?.[node.props.view])
            ? node.props.view
            : defaultViewKey

    const viewOptions = [
        {
            value: defaultViewKey,
            label: options.defaultView?.label ?? 'Default',
            tooltip: options.defaultView?.description,
        },
        ...Object.entries(options.views ?? {}).map(([value, view]) => ({
            value,
            label: view.label,
            tooltip: view.description,
        })),
    ]
    const changeView = (view: string): void => updateProps({ view: view === defaultViewKey ? undefined : view })

    if (quillSurface) {
        const selectedDescription = viewOptions.find((option) => option.value === widgetView)?.tooltip
        return (
            <Field>
                <FieldLabel>View</FieldLabel>
                <Select<string>
                    items={viewOptions}
                    value={widgetView}
                    onValueChange={(view) => view !== null && changeView(view)}
                >
                    <SelectTrigger aria-label="View" className="w-full">
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        {viewOptions.map((option) => (
                            <SelectItem key={option.value} value={option.value}>
                                {option.label}
                            </SelectItem>
                        ))}
                    </SelectContent>
                </Select>
                {selectedDescription ? <FieldDescription>{selectedDescription}</FieldDescription> : null}
            </Field>
        )
    }

    return (
        <label className="flex flex-col gap-1">
            <span className="text-xs font-semibold text-secondary">View</span>
            <LemonSelect aria-label="View" fullWidth value={widgetView} onChange={changeView} options={viewOptions} />
        </label>
    )
}

function RealNotebookNodeAttributeField({
    node,
    updateProps,
    notebookNodeType,
    attributeKey,
    value,
    autoFocus,
}: Pick<NotebookComponentRenderProps, 'node' | 'updateProps'> & {
    notebookNodeType: NotebookNodeType
    attributeKey: string
    value: NotebookPropValue | undefined
    autoFocus: boolean
}): JSX.Element {
    const label = getMarkdownNodeAttributeLabel(notebookNodeType, attributeKey)
    const quillSurface = useQuillSurface()
    const input = (
        <MarkdownNotebookNodeAttributeInput
            attributeKey={attributeKey}
            label={label}
            tagName={node.tagName}
            value={getPrimitiveNotebookPropInputValue(value)}
            onTextChange={(nextValue) =>
                updateProps({
                    [attributeKey]: getSerializableAttributeInputValue(notebookNodeType, attributeKey, nextValue),
                })
            }
            onEntitySelect={(nextValue) => updateProps({ [attributeKey]: nextValue })}
            autoFocus={autoFocus}
        />
    )

    if (quillSurface) {
        return (
            <Field>
                <FieldLabel>{label}</FieldLabel>
                {input}
            </Field>
        )
    }

    return (
        <label className="flex flex-col gap-1">
            <span className="text-xs font-semibold text-secondary">{label}</span>
            {input}
        </label>
    )
}

export function RealNotebookNodeAttributeEdit({
    node,
    updateProps,
    notebookNodeType,
    options,
}: NotebookComponentRenderProps & {
    notebookNodeType: NotebookNodeType
    options: CreatePostHogWidgetNodeOptions<any>
}): JSX.Element {
    const attributes = getNodeAttributes(node.props, node.id, options, notebookNodeType, true)
    const attributeKeys = getEditableNodeAttributeKeys(options, attributes)
    const idAttributeKey = attributeKeys.find((key) => key === 'id')
    const remainingAttributeKeys = attributeKeys.filter((key) => key !== idAttributeKey)
    const shouldAutoFocus = wasNotebookNodeJustInserted(node.id)
    const quillSurface = useQuillSurface()

    if (!attributeKeys.length && !options.views) {
        return quillSurface ? (
            <Text size="xs" variant="muted" render={<p className="MarkdownNotebook__component-form m-0" />}>
                No editable filters for this block.
            </Text>
        ) : (
            <div className="MarkdownNotebook__component-form text-secondary text-sm">
                No editable filters for this block.
            </div>
        )
    }

    return (
        <div className="MarkdownNotebook__component-form">
            {idAttributeKey ? (
                <RealNotebookNodeAttributeField
                    node={node}
                    updateProps={updateProps}
                    notebookNodeType={notebookNodeType}
                    attributeKey={idAttributeKey}
                    value={attributes[idAttributeKey]}
                    autoFocus={shouldAutoFocus}
                />
            ) : null}
            {options.views ? (
                <RealNotebookNodeViewSelect node={node} updateProps={updateProps} options={options} />
            ) : null}
            {remainingAttributeKeys.map((key, index) => (
                <RealNotebookNodeAttributeField
                    key={key}
                    node={node}
                    updateProps={updateProps}
                    notebookNodeType={notebookNodeType}
                    attributeKey={key}
                    value={attributes[key]}
                    autoFocus={!idAttributeKey && index === 0 && shouldAutoFocus}
                />
            ))}
        </div>
    )
}

export function RealNotebookNodeComponent({
    node,
    mode,
    notebookMode,
    updateProps,
    deleteNode,
    forceEditing = false,
    editOnly = false,
}: NotebookComponentRenderProps & { forceEditing?: boolean; editOnly?: boolean }): JSX.Element {
    const notebookNodeType = MARKDOWN_TAG_TO_NOTEBOOK_NODE_TYPE[node.tagName]
    const options = getMarkdownNodeOptions(node.tagName)

    if (!options || !notebookNodeType) {
        return <div className="MarkdownNotebook__component-preview">Unsupported notebook node.</div>
    }

    return (
        <MountedRealNotebookNodeComponent
            node={node}
            mode={mode}
            notebookMode={notebookMode}
            updateProps={updateProps}
            deleteNode={deleteNode}
            editOnly={editOnly}
            forceEditing={forceEditing}
            notebookNodeType={notebookNodeType}
            options={options}
        />
    )
}

const scrollContainersByNotebook = new WeakMap<Element, Element | null>()

function findScrollContainer(element: Element): Element | null {
    const notebook = element.closest('.MarkdownNotebook')
    const cached = notebook ? scrollContainersByNotebook.get(notebook) : undefined
    if (cached !== undefined) {
        return cached
    }
    let container: Element | null = null
    for (let parent = element.parentElement; parent; parent = parent.parentElement) {
        if (/auto|scroll|overlay/.test(getComputedStyle(parent).overflowY)) {
            container = parent
            break
        }
    }
    if (notebook) {
        scrollContainersByNotebook.set(notebook, container)
    }
    return container
}

export function MountedRealNotebookNodeComponent({
    node,
    mode,
    notebookMode,
    updateProps,
    editOnly,
    forceEditing,
    notebookNodeType,
    options,
}: NotebookComponentRenderProps & {
    editOnly: boolean
    forceEditing: boolean
    notebookNodeType: NotebookNodeType
    options: CreatePostHogWidgetNodeOptions<any>
}): JSX.Element {
    const mountedNotebookLogic = useMountedLogic(notebookLogic)
    const { preparingPrint } = useValues(notebookExportLogic({ shortId: mountedNotebookLogic.props.shortId }))
    const quillSurface = useQuillSurface()
    const contentRef = useRef<HTMLDivElement | null>(null)
    const [scrollContainer, setScrollContainer] = useState<Element | null | undefined>(undefined)
    const { ref: inViewRef, inView } = useInView({
        triggerOnce: !options.unmountWhenOutOfView,
        fallbackInView: true,
        // The observer clips targets to every scrolling ancestor, so the margin only reaches beyond
        // the visible area when the notebook's own scroll container is the root.
        ...(options.deferUntilInView
            ? { root: scrollContainer, rootMargin: '100% 0px', skip: scrollContainer === undefined }
            : {}),
    })
    const setContentRefs = useCallback(
        (element: HTMLDivElement | null): void => {
            contentRef.current = element
            inViewRef(element)
            if (element && options.deferUntilInView) {
                setScrollContainer(findScrollContainer(element))
            }
        },
        [inViewRef, options.deferUntilInView]
    )
    const attributes = useMemo(
        () => getNodeAttributes(node.props, node.id, options, notebookNodeType, forceEditing),
        [forceEditing, node.id, node.props, notebookNodeType, options]
    )
    const updateAttributes = useCallback(
        (nextAttributes: Partial<NotebookNodeAttributes<any>>): void => {
            updateProps(getSerializableProps(nextAttributes))
        },
        [updateProps]
    )
    const logicProps = useMemo(
        () => ({
            nodeType: notebookNodeType,
            notebookLogic: mountedNotebookLogic,
            attributes,
            updateAttributes,
            resizeable: options.resizeable,
            Settings: options.Settings ?? null,
            messageListeners: options.messageListeners,
            startExpanded: options.startExpanded,
            titlePlaceholder: options.titlePlaceholder,
            editableTitle: options.editableTitle,
            settingsPlacement: options.settingsPlacement,
        }),
        [attributes, mountedNotebookLogic, notebookNodeType, options, updateAttributes]
    )

    const nodeLogic = useMountedLogic(notebookNodeLogic(logicProps))
    const {
        actions: nodeActions,
        customMenuItems: nodeMenuItems,
        settingsDisabledReason: nodeSettingsDisabledReason,
        title: nodeTitle,
        titleStatus: nodeTitleStatus,
    } = useValues(nodeLogic)
    const setToolbarExtras = useContext(NotebookComponentToolbarExtrasContext)
    const viewMenuItem = useMemo(
        () => getNotebookWidgetViewMenuItem(options, attributes, updateAttributes),
        [attributes, options, updateAttributes]
    )
    const toolbarExtras = useMemo(
        () => ({
            actions: nodeActions,
            menuItems: nodeMenuItems,
            editMenuItems: viewMenuItem ? [viewMenuItem] : null,
            filtersDisabledReason: nodeSettingsDisabledReason,
            title: nodeTitle,
            titleStatus: nodeTitleStatus,
        }),
        [nodeActions, nodeMenuItems, nodeSettingsDisabledReason, nodeTitle, nodeTitleStatus, viewMenuItem]
    )

    // The settings-panel instance (editOnly) shares the shell with the content instance;
    // only the latter publishes, so a hidden panel doesn't clear the other's extras.
    // No unmount cleanup on purpose: collapsing the node unmounts the component, and the
    // toolbar menu must survive the collapse. The shell drops the state when IT unmounts.
    useEffect(() => {
        if (editOnly || !setToolbarExtras) {
            return
        }
        setToolbarExtras(toolbarExtras)
    }, [editOnly, setToolbarExtras, toolbarExtras])

    const Component = options.Component
    const Settings = options.Settings
    const showSettings = forceEditing && Settings
    const showContent = !editOnly
    const isNotebookEditable = (notebookMode ?? mode) === 'edit'
    const isInsightEditorView = notebookNodeType === NotebookNodeType.Query && attributes.view === 'editor'
    const isResizeable =
        isNotebookEditable &&
        !isInsightEditorView &&
        (typeof options.resizeable === 'function' ? options.resizeable(attributes) : (options.resizeable ?? true))
    const contentStyle: CSSProperties | undefined = isInsightEditorView
        ? { height: 'auto' }
        : isResizeable || attributes.height
          ? { height: attributes.height ?? options.heightEstimate, minHeight: options.minHeight }
          : undefined
    // Nodes that declare their own minHeight (e.g. LaTeX) size to their content instead of the 8rem default
    const nodeStyle: CSSProperties | undefined =
        options.minHeight !== undefined
            ? ({
                  '--markdown-notebook-real-node-min-height':
                      typeof options.minHeight === 'number' ? `${options.minHeight}px` : options.minHeight,
              } as CSSProperties)
            : undefined

    // Native CSS resize writes to style.height; the new height is persisted on mouseup so the
    // table or visualization keeps its size after reloads.
    const handleResizeStart = useCallback((): void => {
        if (!isResizeable) {
            return
        }

        const initialHeight = contentRef.current?.style.height
        const handleResizeEnd = (): void => {
            window.removeEventListener('mouseup', handleResizeEnd)
            const nextHeight = contentRef.current?.style.height
            if (nextHeight && nextHeight !== initialHeight && contentRef.current) {
                updateAttributes({ height: contentRef.current.clientHeight })
            }
        }
        window.addEventListener('mouseup', handleResizeEnd)
    }, [isResizeable, updateAttributes])

    const handleResizeHandlePointerDown = useCallback(
        (event: ReactPointerEvent<HTMLDivElement>): void => {
            if (!isResizeable || !contentRef.current) {
                return
            }

            event.preventDefault()
            event.stopPropagation()

            const element = contentRef.current
            const startY = event.clientY
            const startHeight = element.getBoundingClientRect().height
            const parsedMinHeight = Number.parseFloat(window.getComputedStyle(element).minHeight)
            const minHeight = Number.isFinite(parsedMinHeight) ? parsedMinHeight : 0

            const handlePointerMove = (moveEvent: PointerEvent): void => {
                moveEvent.preventDefault()
                const nextHeight = Math.max(minHeight, startHeight + moveEvent.clientY - startY)
                element.style.height = `${Math.round(nextHeight)}px`
            }

            const handlePointerUp = (): void => {
                window.removeEventListener('pointermove', handlePointerMove)
                window.removeEventListener('pointerup', handlePointerUp)
                updateAttributes({ height: element.clientHeight })
            }

            window.addEventListener('pointermove', handlePointerMove)
            window.addEventListener('pointerup', handlePointerUp)
        },
        [isResizeable, updateAttributes]
    )

    return (
        <NotebookNodeContext.Provider value={nodeLogic}>
            <BindLogic logic={notebookNodeLogic} props={logicProps}>
                <div
                    className={clsx(
                        'MarkdownNotebook__real-node',
                        // The settings-only (filters panel) instance sizes to its content — the
                        // 8rem min-height is for node output, not a one-row filter bar.
                        editOnly && 'MarkdownNotebook__real-node--settings-only'
                    )}
                    style={nodeStyle}
                >
                    {showSettings ? (
                        <div className="MarkdownNotebook__real-node-settings">
                            <Settings attributes={attributes} updateAttributes={updateAttributes} />
                        </div>
                    ) : null}
                    {showContent ? (
                        <div
                            ref={setContentRefs}
                            className={clsx(
                                'MarkdownNotebook__real-node-content',
                                isResizeable && 'MarkdownNotebook__real-node-content--resizeable'
                            )}
                            style={contentStyle}
                            onMouseDown={handleResizeStart}
                        >
                            {preparingPrint || !(options.unmountWhenOutOfView || options.deferUntilInView) || inView ? (
                                <Component attributes={attributes} updateAttributes={updateAttributes} />
                            ) : quillSurface ? (
                                <Skeleton className="h-full w-full" />
                            ) : (
                                <LemonSkeleton className="h-full w-full" />
                            )}
                            {isResizeable ? (
                                <div
                                    className="MarkdownNotebook__real-node-resize-handle"
                                    aria-hidden="true"
                                    onPointerDown={handleResizeHandlePointerDown}
                                />
                            ) : null}
                        </div>
                    ) : null}
                </div>
            </BindLogic>
        </NotebookNodeContext.Provider>
    )
}

function useImageEditUpload(
    updateProps: NotebookComponentRenderProps['updateProps'],
    alt: string
): Pick<ReturnType<typeof useUploadFiles>, 'setFilesToUpload' | 'filesToUpload' | 'uploading'> & {
    uploadDisabledReason: string | undefined
    uploadTooltip: string | null
} {
    const { objectStorageAvailable } = useValues(preflightLogic)
    const { setFilesToUpload, filesToUpload, uploading } = useUploadFiles({
        onUpload: (url, fileName) => {
            updateProps({ src: url, ...(alt ? {} : { alt: fileName }) })
            posthog.capture('notebook image uploaded', { name: fileName })
        },
        onError: (detail) => {
            posthog.capture('notebook image upload failed', { error: detail })
            lemonToast.error(`Error uploading image: ${detail}`)
        },
    })

    return {
        setFilesToUpload,
        filesToUpload,
        uploading,
        uploadDisabledReason: objectStorageAvailable ? undefined : 'Enable object storage to upload images',
        uploadTooltip: objectStorageAvailable ? 'Click here or drag and drop to upload an image' : null,
    }
}

export function ImageEdit({ node, updateProps }: NotebookComponentRenderProps): JSX.Element {
    const src = typeof node.props.src === 'string' ? node.props.src : ''
    const alt = typeof node.props.alt === 'string' ? node.props.alt : ''
    const formRef = useRef<HTMLDivElement | null>(null)
    const { setFilesToUpload, filesToUpload, uploading, uploadDisabledReason, uploadTooltip } = useImageEditUpload(
        updateProps,
        alt
    )
    const quillSurface = useQuillSurface()
    const autoFocus = wasNotebookNodeJustInserted(node.id)
    const changeSrc = (value: string): void => updateProps({ src: value })
    const changeAlt = (value: string): void => updateProps({ alt: value })

    return (
        <div className="MarkdownNotebook__component-form" ref={formRef}>
            <LemonFileInput
                accept="image/*"
                multiple={false}
                value={filesToUpload}
                onChange={setFilesToUpload}
                loading={uploading}
                showUploadedFiles={false}
                alternativeDropTargetRef={formRef}
                callToAction={
                    quillSurface ? (
                        <Button
                            variant="outline"
                            loading={uploading}
                            disabledReason={uploadDisabledReason}
                            tooltip={uploadTooltip ?? undefined}
                        >
                            <IconImage />
                            Upload image
                        </Button>
                    ) : (
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={uploading ? <Spinner className="text-lg" textColored /> : <IconImage />}
                            disabledReason={uploadDisabledReason}
                            tooltip={uploadTooltip}
                        >
                            Upload image
                        </LemonButton>
                    )
                }
            />
            {quillSurface ? (
                <>
                    <Input
                        aria-label="Image URL"
                        value={src}
                        onChange={(event) => changeSrc(event.target.value)}
                        placeholder="Image URL"
                        autoFocus={autoFocus}
                    />
                    <Input
                        aria-label="Alt text"
                        value={alt}
                        onChange={(event) => changeAlt(event.target.value)}
                        placeholder="Alt text"
                    />
                </>
            ) : (
                <>
                    <LemonInput value={src} onChange={changeSrc} placeholder="Image URL" autoFocus={autoFocus} />
                    <LemonInput value={alt} onChange={changeAlt} placeholder="Alt text" />
                </>
            )}
        </div>
    )
}

export function EmbedEdit({ node, updateProps }: NotebookComponentRenderProps): JSX.Element {
    const src = typeof node.props.src === 'string' ? node.props.src : ''
    const title = typeof node.props.title === 'string' ? node.props.title : ''
    const quillSurface = useQuillSurface()
    const autoFocus = wasNotebookNodeJustInserted(node.id)
    const changeTitle = (value: string): void => updateProps({ title: value })
    const changeSrc = (value: string): void => updateProps({ src: value })

    return (
        <div className="MarkdownNotebook__component-form">
            {quillSurface ? (
                <>
                    <Input
                        aria-label="Title"
                        value={title}
                        onChange={(event) => changeTitle(event.target.value)}
                        placeholder="Title"
                        autoFocus={autoFocus}
                    />
                    <Input
                        aria-label="URL"
                        value={src}
                        onChange={(event) => changeSrc(event.target.value)}
                        placeholder="Enter URL or iframe URL"
                    />
                </>
            ) : (
                <>
                    <LemonInput value={title} onChange={changeTitle} placeholder="Title" autoFocus={autoFocus} />
                    <LemonInput value={src} onChange={changeSrc} placeholder="Enter URL or iframe URL" />
                </>
            )}
        </div>
    )
}

export function LatexEdit({ node, updateProps }: NotebookComponentRenderProps): JSX.Element {
    const content = typeof node.props.content === 'string' ? node.props.content : ''
    const quillSurface = useQuillSurface()
    const autoFocus = wasNotebookNodeJustInserted(node.id)
    const changeContent = (value: string): void => updateProps({ content: value })

    return (
        <div className="MarkdownNotebook__component-form">
            {quillSurface ? (
                <Textarea
                    aria-label="LaTeX"
                    className="field-sizing-content min-h-20 font-mono"
                    value={content}
                    onChange={(event) => changeContent(event.target.value)}
                    placeholder="E = mc^2"
                    autoFocus={autoFocus}
                />
            ) : (
                <LemonTextArea
                    value={content}
                    onChange={changeContent}
                    placeholder="E = mc^2"
                    minRows={3}
                    autoFocus={autoFocus}
                />
            )}
        </div>
    )
}

export function getNodeAttributes(
    props: NotebookComponentProps,
    fallbackNodeId: string,
    options: CreatePostHogWidgetNodeOptions<any> | null,
    nodeType: NotebookNodeType | undefined,
    forceEditing: boolean
): NotebookNodeAttributes<any> {
    const attributeProps = getNodeAttributeProps(props)
    const attributes = {
        ...getDefaultProps(options),
        ...attributeProps,
        ...(nodeType === NotebookNodeType.SQLV2 ? getSqlV2PropsFromQueryProp(props) : null),
        nodeId: typeof props.nodeId === 'string' ? props.nodeId : fallbackNodeId,
    } as NotebookNodeAttributes<any>

    if (nodeType === NotebookNodeType.Latex && !forceEditing) {
        attributes.editing = false
    }

    return attributes
}

export function getNodeAttributeProps(props: NotebookComponentProps): NotebookComponentProps {
    return Object.entries(props).reduce<NotebookComponentProps>((attributeProps, [key, value]) => {
        if (
            (key !== 'view' || typeof value !== 'boolean') &&
            key !== 'edit' &&
            key !== 'hideFilters' &&
            key !== 'hideResults' &&
            key !== 'showFilters' &&
            key !== 'showResults'
        ) {
            attributeProps[key] = value
        }
        return attributeProps
    }, {})
}

export function getDefaultProps(options: CreatePostHogWidgetNodeOptions<any> | null): NotebookComponentProps {
    return (
        Object.entries(options?.attributes ?? {}) as [string, { default?: unknown }][]
    ).reduce<NotebookComponentProps>((props, [key, config]) => {
        const defaultValue = config.default
        if (isNotebookPropValue(defaultValue)) {
            props[key] = defaultValue
        }
        return props
    }, {})
}

export function getDefaultPropsForNodeType(nodeType: NotebookNodeType | undefined): NotebookComponentProps {
    return getDefaultProps(nodeType ? KNOWN_NODES[nodeType] : null)
}

export function getEditableNodeAttributeKeys(
    options: CreatePostHogWidgetNodeOptions<any>,
    attributes: Partial<NotebookNodeAttributes<any>>
): string[] {
    return Object.keys(options.attributes).filter((key) => {
        if (INTERNAL_MARKDOWN_NODE_ATTRIBUTE_KEYS.has(key)) {
            return false
        }

        const value = attributes[key]
        return value === undefined || value === null || ['boolean', 'number', 'string'].includes(typeof value)
    })
}

export function getMarkdownNodeAttributeLabel(notebookNodeType: NotebookNodeType, key: string): string {
    return MARKDOWN_NODE_ATTRIBUTE_LABELS[notebookNodeType]?.[key] ?? splitTagName(key)
}

export function getPrimitiveNotebookPropInputValue(value: NotebookPropValue | undefined): string {
    if (value === undefined || value === null) {
        return ''
    }
    return typeof value === 'boolean' || typeof value === 'number' || typeof value === 'string' ? String(value) : ''
}

export function getSerializableAttributeInputValue(
    notebookNodeType: NotebookNodeType,
    key: string,
    value: string
): NotebookPropValue | undefined {
    const trimmedValue = value.trim()
    if (!trimmedValue) {
        return undefined
    }

    if (NUMERIC_MARKDOWN_NODE_ATTRIBUTE_KEYS[notebookNodeType]?.includes(key)) {
        const numericValue = Number(trimmedValue)
        return Number.isFinite(numericValue) ? numericValue : trimmedValue
    }

    return trimmedValue
}

export function splitTagName(tagName: string): string {
    return tagName.replace(/([a-z])([A-Z])/g, '$1 $2')
}
