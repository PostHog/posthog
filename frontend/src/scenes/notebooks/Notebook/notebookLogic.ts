import { EventSourceMessage } from '@microsoft/fetch-event-source'
import {
    MakeLogicType,
    BuiltLogic,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
} from 'kea'
import { loaders } from 'kea-loaders'
import { beforeUnload, router, urlToAction } from 'kea-router'
import { CombinedLocation } from 'kea-router/lib/utils'
import { subscriptions } from 'kea-subscriptions'
import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import api, { ApiConfig } from 'lib/api'
import { streamEvents } from 'lib/api-stream'
import { getSeriesColor } from 'lib/colors'
import { activityLogLogic } from 'lib/components/ActivityLog/activityLogLogic'
import { commentsLogic } from 'lib/components/Comments/commentsLogic'
import {
    markdownCrc,
    mergeNotebookMarkdownChanges,
    tryApplyTextChanges,
} from 'lib/components/MarkdownNotebook/collaboration'
import type { TextChange } from 'lib/components/MarkdownNotebook/collaboration'
import type { MarkdownNotebookCaretPosition, RemoteNotebookCaret } from 'lib/components/MarkdownNotebook/remoteCarets'
import type { NotebookCollaborationConflict } from 'lib/components/MarkdownNotebook/types'
import { JSONContent } from 'lib/components/RichContentEditor/types'
import { accessLevelSatisfied } from 'lib/utils/accessControlUtils'
import { base64Decode, base64Encode } from 'lib/utils/base64'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { objectsEqual } from 'lib/utils/objects'
import { RetainedValues } from 'lib/utils/retainedValues'
import { retryImport } from 'lib/utils/retryImport'
import { slugify } from 'lib/utils/strings'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { refreshTreeItem } from '~/layout/panel-layout/ProjectTree/projectTreeLogic'
import {
    SCRATCHPAD_NOTEBOOK,
    drainPendingNotebookOperations,
    notebooksModel,
    openNotebook,
} from '~/models/notebooksModel'
import { RESPONSE_CACHE_TTL } from '~/queries/nodes/DataNode/responseCache'
import { isHogQLQuery } from '~/queries/schema/node-guards'
import type { NotebookArtifactContent } from '~/queries/schema/schema-assistant-messages'
import { AnyResponseType } from '~/queries/schema/schema-general'
import {
    AccessControlLevel,
    InsightModel,
    AccessControlResourceType,
    ActivityScope,
    AnyPropertyFilter,
    SidePanelTab,
} from '~/types'

import {
    getNotebooksCollabStreamRetrieveUrl,
    notebooksCollabPresenceCreate,
    notebooksPartialUpdate,
} from 'products/notebooks/frontend/generated/api'
import type { NotebookApi, NotebookCollabCursorApi } from 'products/notebooks/frontend/generated/api.schemas'

import type { Node } from '../../../queries/schema/schema-general'
import type { CommentType, UserType } from '../../../types'
import {
    buildNotebookDependencyGraph,
    collectNodeIndices,
    collectNotebookFrameNodes,
    collectRunnableCellNodeIds,
    collectSqlV2Nodes,
} from '../Nodes/notebookNodeContent'
import type { NotebookDependencyGraph, NotebookFrameNodeSummary, SqlV2NodeSummary } from '../Nodes/notebookNodeContent'
import type { notebookNodeLogicType } from '../Nodes/notebookNodeLogic'
import { NotebookNodeType, NotebookSyncStatus, NotebookTarget, NotebookType } from '../types'
import type { NotebookListItemType, NotebookVariableApi } from '../types'
import { updateContentHeading } from '../utils'
import { NotebookArtifactApplyMode } from './markdownNotebookRuntime'
import {
    appendMarkdownNotebookBlock,
    buildMarkdownNotebookContent,
    convertNotebookContentToMarkdown,
    getMarkdownNotebookMarkdown,
    getMarkdownNotebookNodeId,
    getMarkdownNotebookTextContent,
    getMarkdownNotebookTitle,
    isMarkdownNotebookContent,
    notebookArtifactContentToMarkdown,
} from './markdownNotebookV2'
import { NOTEBOOKS_VERSION } from './migrations/notebooksVersion'
import { buildNotebookOpenedEvent } from './notebookAnalytics'
import { shouldWarnBeforeLeavingNotebook } from './notebookBeforeUnload'
import { notebookKernelInfoLogic } from './notebookKernelInfoLogic'
import type { NotebookKernelInfo } from './notebookKernelInfoLogic'
import { notebookNodeStalenessLogic, NotebookNodeRunTerminalStatus } from './notebookNodeStalenessLogic'
import {
    NOTEBOOK_AI_PRESENCE_CLIENT_ID,
    NOTEBOOK_AI_PRESENCE_NAME,
    NOTEBOOK_AI_PRESENCE_USER_ID,
    getNotebookMarkdownClientId,
    getNotebookPresenceParticipants,
    getNotebookRemoteParticipants,
    type NotebookPresenceParticipant,
    type NotebookPresenceState,
    type NotebookRemoteParticipant,
    pruneNotebookRemotePresence,
} from './notebookPresence'
import { notebookSettingsLogic } from './notebookSettingsLogic'
import {
    NotebookVariable,
    getNotebookVariableConflictNames,
    getNotebookVariableErrors,
    droppedSavedNotebookVariables,
    getRunnableNotebookVariables,
    changedNotebookVariableNames,
    getSavableNotebookVariables,
    isNotebookVariableDraft,
    parseNotebookVariables,
    sameNotebookVariables,
} from './notebookVariables'

/** Save debounce for local-only notebooks (scratchpad, canvas), which don't sync to the server. */
export const SYNC_DELAY = 1000
/** Markdown notebooks save on a tighter cadence so same-block co-editing feels near-realtime. */
export const MARKDOWN_SYNC_DELAY = 400
/** During continuous typing, force a save at least this often instead of debouncing forever. */
export const MARKDOWN_SYNC_MAX_DELAY = 1500
const NOTEBOOK_REFRESH_MS = window.location.origin === 'http://localhost:8000' ? 5000 : 30000

function getNotebookTextContent(content: JSONContent | null | undefined): string {
    return getMarkdownNotebookTextContent(content) ?? ''
}

function keepNewestNotebookResponse(current: NotebookType | null, incoming: NotebookType | null): NotebookType | null {
    if (!current || !incoming || current.short_id !== incoming.short_id) {
        return incoming
    }

    return incoming.version < current.version ? current : incoming
}

/**
 * On-load migration: legacy TipTap notebooks still stored in the database are converted
 * to markdown at render time, and the conversion is persisted on the first edit.
 */
function convertNotebookContentForRender(content: JSONContent | null | undefined): JSONContent {
    if (content && isMarkdownNotebookContent(content)) {
        return content
    }

    // Content-less notebooks (a fresh scratchpad or canvas) start as empty markdown notebooks.
    if (!content) {
        return buildMarkdownNotebookContent('')
    }

    return buildMarkdownNotebookContent(convertNotebookContentToMarkdown(content))
}

/**
 * Markdown notebooks never mount the TipTap editor, so the generic insertion actions append
 * serialized markdown blocks to the markdown source instead. Returns null when the notebook
 * isn't a markdown notebook, so callers fall through to the TipTap editor path.
 */
function appendContentToMarkdownNotebook(
    notebookContent: JSONContent,
    insertedContent: JSONContent | JSONContent[] | string
): JSONContent | null {
    if (!isMarkdownNotebookContent(notebookContent)) {
        return null
    }
    // The converter serializes the children of a doc, so a single leaf node (e.g. a dropped
    // resource) must be wrapped in an array to be serialized itself.
    const normalizedContent =
        typeof insertedContent === 'string' || Array.isArray(insertedContent) || insertedContent.type === 'doc'
            ? insertedContent
            : [insertedContent]
    return appendMarkdownNotebookBlock(notebookContent, convertNotebookContentToMarkdown(normalizedContent))
}

export type NotebookLogicMode = 'notebook' | 'canvas'

/** A markdown notebook update from the collab SSE stream or a 409 conflict body. */
export type MarkdownStreamEvent = {
    /** Notebook version this event produces. */
    version: number
    /** UTF-16 span changes transforming version-1 → version; absent means "reload". */
    diff?: TextChange[] | null
    /** CRC-32 of the base markdown; mismatch means our base diverged — reload. */
    baseCrc?: number | null
    /** Saving client's id, used to skip self-echo. */
    clientId?: string | null
}

/** Latest known caret of another client, from presence pings or update events. */
export type NotebookRemotePresenceState = NotebookPresenceState & {
    version: number
    cursor: NotebookCollabCursorApi
}

/** Remote carets older than this stop rendering; senders heartbeat well within it. */
const PRESENCE_TTL_MS = 30_000
const PRESENCE_PRUNE_INTERVAL_MS = 5_000
const PRESENCE_HEARTBEAT_MS = 10_000
/** Client-side debounce for caret pings, the floor for caret latency. */
const PRESENCE_PUBLISH_DEBOUNCE_MS = 250

function apiCursorToCaretPosition(cursor: NotebookCollabCursorApi): MarkdownNotebookCaretPosition | null {
    if (typeof cursor.node_index !== 'number') {
        return null
    }
    return { nodeIndex: cursor.node_index, offset: cursor.offset, listItemIndex: cursor.list_item_index }
}

function caretPositionToApiCursor(position: MarkdownNotebookCaretPosition): NotebookCollabCursorApi {
    return { node_index: position.nodeIndex, offset: position.offset, list_item_index: position.listItemIndex }
}

function parseRemotePresencePayload(payload: unknown): Omit<NotebookRemotePresenceState, 'lastSeenAt'> | null {
    if (typeof payload !== 'object' || payload === null) {
        return null
    }
    const candidate = payload as Record<string, unknown>
    if (
        typeof candidate.client_id !== 'string' ||
        typeof candidate.user_id !== 'number' ||
        typeof candidate.user_name !== 'string' ||
        typeof candidate.cursor !== 'object' ||
        candidate.cursor === null
    ) {
        return null
    }
    return {
        clientId: candidate.client_id,
        userId: candidate.user_id,
        userName: candidate.user_name,
        version: typeof candidate.version === 'number' ? candidate.version : 0,
        cursor: candidate.cursor as NotebookCollabCursorApi,
    }
}

export type NotebookLogicProps = {
    shortId: string
    mode?: NotebookLogicMode
    target?: NotebookTarget
    canvasFiltersOverride?: AnyPropertyFilter[]
    /**
     * Pre-loaded notebook payload for shared/exported views. When set, `loadNotebook`
     * short-circuits and uses this value instead of calling the API — anonymous shared
     * viewers can't reach `/api/projects/.../notebooks/<short_id>/`.
     */
    cachedNotebook?: NotebookType
    /**
     * Pre-serialized saved insights referenced by a shared notebook, keyed by `short_id`.
     * Each entry has computed results inlined so `NotebookNodeQuery` can seed `cachedInsight`
     * and skip the `/query/` POST that sharing tokens cannot reach.
     */
    cachedInsightsByShortId?: Record<string, InsightModel>
    /**
     * Pre-computed results for inline (non-saved-insight) ph-query nodes in a shared notebook,
     * keyed by `nodeId`. Lets `NotebookNodeQuery` seed `cachedResults` for ad-hoc queries too.
     */
    cachedInlineQueryResultsByNodeId?: Record<string, AnyResponseType>
}

const retainedNotebooks = new RetainedValues<NotebookType>({
    maxEntries: 50,
    ttlMs: RESPONSE_CACHE_TTL,
    maxTotalSize: 30_000_000,
    maxEntrySize: 10_000_000,
    sizeOf: (notebook) => JSON.stringify(notebook.content ?? null).length,
})

function canRetainNotebook(props: NotebookLogicProps): boolean {
    return (
        (props.mode ?? 'notebook') === 'notebook' &&
        !props.cachedNotebook &&
        props.shortId !== SCRATCHPAD_NOTEBOOK.short_id &&
        !props.shortId.startsWith('template-')
    )
}

async function runWhenNotebookIsReady(waitForNotebook: () => boolean, fn: () => any): Promise<any | null> {
    const maxWaitMs = 5000
    const startTime = Date.now()

    while (!waitForNotebook()) {
        if (Date.now() - startTime > maxWaitMs) {
            console.warn('Notebook not ready after timeout')
            return null
        }
        await new Promise((resolve) => setTimeout(resolve, 10))
    }

    return fn()
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookLogicValues {
    comments: CommentType[] | null // commentsLogic
    selectedCommentId: string | null // commentsLogic
    kernelInfo: NotebookKernelInfo | null // notebookKernelInfoLogic
    showKernelInfo: boolean // notebookSettingsLogic
    showVariablesOverride: boolean | null // notebookSettingsLogic
    notebookTemplates: NotebookType[] // notebooksModel
    scratchpadNotebook: NotebookListItemType // notebooksModel
    user: UserType | null // userLogic
    accessDeniedToNotebook: boolean
    activeCommentMarkId: string | null
    autosavePaused: boolean
    cachedInlineQueryResultsByNodeId: Record<string, AnyResponseType>
    cachedInsightsByShortId: Record<string, InsightModel>
    canEditNotebook: boolean
    canvasFiltersOverride: any
    containerSize: 'medium' | 'small'
    content: JSONContent
    contentAtLastRun: JSONContent | null
    dependencyGraph: NotebookDependencyGraph
    editingNodeIds: Record<string, true>
    editingNodeLogics: BuiltLogic<notebookNodeLogicType>[]
    findNodeLogic: (type: NotebookNodeType, attributes: Record<string, any>) => notebookNodeLogicType | null
    findNodeLogicById: (id: string) => BuiltLogic<notebookNodeLogicType> | null
    frameNodeSummaries: NotebookFrameNodeSummary[]
    getSharedCachedInlineQueryResults: (nodeId: string | null | undefined) => AnyResponseType | null
    getSharedCachedInsight: (shortId: string | null | undefined) => InsightModel | null
    hasUnsavedVariables: boolean
    isEditable: boolean
    isLocalOnly: boolean
    isShareModalOpen: boolean
    isShared: boolean
    isShowingLeftColumn: boolean
    isTemplate: boolean
    localContent: JSONContent | null
    localVariables: NotebookVariable[] | null
    markdownAIPresenceActive: boolean
    markdownEditorBuffer: string | null
    markdownEditorDraft: string | null
    markdownEditorInteractionActive: boolean
    markdownEditorMarkdown: string
    markdownEditorNodeId: string
    markdownEditorValue: string
    markdownMergeConflictDetails: NotebookCollaborationConflict[] | null
    markdownRealtimeEnabled: boolean
    markdownRemoteCarets: RemoteNotebookCaret[]
    markdownRemoteParticipants: NotebookRemoteParticipant[]
    markdownRemotePresence: Record<string, NotebookRemotePresenceState>
    mode: NotebookLogicMode
    mountedEditorCount: number
    newNotebook: NotebookType | null
    newNotebookLoading: boolean
    nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>
    nodeLogicsWithChildren: BuiltLogic<notebookNodeLogicType>[]
    notebook: NotebookType | null
    notebookLoading: boolean
    notebookMissing: boolean
    notebookPresenceParticipants: NotebookPresenceParticipant[]
    personUUIDFromCanvasOverride: string | null
    previewContent: JSONContent | null
    runnableCellNodeIds: string[]
    runnableVariables: NotebookVariable[]
    shortId: string
    shouldBeEditable: boolean
    showHistory: boolean
    showVariables: boolean
    sqlNodeIndices: Map<string, number>
    sqlV2NodeSummaries: SqlV2NodeSummary[]
    syncStatus: NotebookSyncStatus
    title: string
    variableErrors: (string | null)[]
    variables: NotebookVariable[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookLogicActions {
    maybeLoadComments: () => {
        value: true
    } // commentsLogic
    setItemContext: (
        context: Record<string, any> | null,
        callback?: ((event: { sent: boolean }) => void) | undefined
    ) => {
        callback: ((event: { sent: boolean }) => void) | undefined
        context: Record<string, any> | null
    } // commentsLogic
    nodeRunFinished: (
        nodeId: string,
        status: NotebookNodeRunTerminalStatus,
        content: JSONContent | null
    ) => {
        content: JSONContent | null
        nodeId: string
        status: NotebookNodeRunTerminalStatus
    } // notebookNodeStalenessLogic
    setShowVariables: (showVariables: boolean | null) => {
        showVariables: boolean | null
    } // notebookSettingsLogic
    receiveNotebookUpdate: (notebook: NotebookListItemType) => {
        notebook: NotebookListItemType
    } // notebooksModel
    openSidePanel: (
        tab: SidePanelTab,
        options?: string | undefined
    ) => {
        options: string | undefined
        tab: SidePanelTab
    } // sidePanelStateLogic
    applyNotebookArtifactMarkdown: (
        content: NotebookArtifactContent,
        conversationId?: string,
        mode?: NotebookArtifactApplyMode
    ) => {
        content: NotebookArtifactContent
        conversationId: string | undefined
        mode: NotebookArtifactApplyMode
    }
    applyRemoteNotebookContent: (
        content: JSONContent,
        version: number
    ) => {
        content: JSONContent
        version: number
    }
    clearLocalContent: () => {
        value: true
    }
    clearLocalVariables: () => {
        value: true
    }
    clearPreviewContent: () => {
        value: true
    }
    closeShareModal: () => {
        value: true
    }
    connectMarkdownUpdateStream: () => {
        value: true
    }
    copyMarkdown: () => {
        value: true
    }
    disconnectMarkdownUpdateStream: () => {
        value: true
    }
    dismissMarkdownMergeConflictDetails: () => {
        value: true
    }
    downloadMarkdown: () => {
        value: true
    }
    duplicateNotebook: () => any
    duplicateNotebookFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    duplicateNotebookSuccess: (
        newNotebook: NotebookType | null,
        payload?: any
    ) => {
        newNotebook: NotebookType | null
        payload?: any
    }
    exportJSON: () => {
        value: true
    }
    handleMarkdownEditorChange: (markdown: string) => {
        markdown: string
    }
    handleMarkdownStreamEvent: (event: MarkdownStreamEvent) => {
        event: MarkdownStreamEvent
    }
    handleRemotePresence: (presence: Omit<NotebookRemotePresenceState, 'lastSeenAt'>) => {
        presence: Omit<NotebookRemotePresenceState, 'lastSeenAt'>
        receivedAt: number
    }
    insertAfterLastNode: (content: JSONContent) => {
        content: JSONContent
    }
    insertComment: (context: Record<string, any>) => {
        context: Record<string, any>
    }
    loadNotebook: () => {
        value: true
    }
    loadNotebookFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadNotebookSuccess: (
        notebook: NotebookType | null,
        payload?: {
            value: true
        }
    ) => {
        notebook: NotebookType | null
        payload?: {
            value: true
        }
    }
    notebookEditorMounted: () => {
        value: true
    }
    notebookEditorUnmounted: () => {
        value: true
    }
    notebookVariablesSaved: (variables: NotebookVariableApi[]) => {
        variables: NotebookVariableApi[]
    }
    openShareModal: () => {
        value: true
    }
    pasteAfterLastNode: (content: string) => {
        content: string
    }
    processPendingMarkdownStreamEvents: () => {
        value: true
    }
    pruneRemotePresence: () => {
        now: number
    }
    publishMarkdownCaret: (position: MarkdownNotebookCaretPosition | null) => {
        position: MarkdownNotebookCaretPosition | null
    }
    registerNodeLogic: (
        nodeId: string,
        nodeLogic: BuiltLogic<notebookNodeLogicType>
    ) => {
        nodeId: string
        nodeLogic: BuiltLogic<notebookNodeLogicType>
    }
    renameNotebook: (title: string) => {
        title: string
    }
    renameNotebookFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    renameNotebookSuccess: (
        notebook: NotebookType | null,
        payload?: {
            title: string
        }
    ) => {
        notebook: NotebookType | null
        payload?: {
            title: string
        }
    }
    reportMarkdownMergeConflicts: (conflicts: NotebookCollaborationConflict[]) => {
        conflicts: NotebookCollaborationConflict[]
    }
    revertToPreviewContent: () => {
        value: true
    }
    saveNotebook: (notebook: Pick<NotebookType, 'content' | 'title'>) => {
        notebook: Pick<NotebookType, 'content' | 'title'>
    }
    saveNotebookFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    saveNotebookNow: () => {
        value: true
    }
    saveNotebookSuccess: (
        notebook: NotebookType | null,
        payload?: {
            notebook: Pick<NotebookType, 'content' | 'title'>
        }
    ) => {
        notebook: NotebookType | null
        payload?: {
            notebook: Pick<NotebookType, 'content' | 'title'>
        }
    }
    scheduleNotebookRefresh: () => {
        value: true
    }
    selectComment: (itemContextId: string) => {
        itemContextId: string
    }
    setAccessDeniedToNotebook: () => {
        value: true
    }
    setAutosavePaused: (paused: boolean) => {
        paused: boolean
    }
    setContainerSize: (containerSize: 'medium' | 'small') => {
        containerSize: 'medium' | 'small'
    }
    setContentAtLastRun: (content: JSONContent | null) => {
        content: JSONContent | null
    }
    setEditable: (editable: boolean) => {
        editable: boolean
    }
    setEditingNodeEditing: (
        nodeId: string,
        editing: boolean
    ) => {
        editing: boolean
        nodeId: string
    }
    setLocalContent: (
        jsonContent: JSONContent,
        skipCapture?: any
    ) => {
        jsonContent: JSONContent
        skipCapture: any
    }
    setMarkdownAIPresenceActive: (active: boolean) => {
        active: boolean
    }
    setMarkdownEditorBuffer: (buffered: string | null) => {
        buffered: string | null
    }
    setMarkdownEditorDraft: (draft: string | null) => {
        draft: string | null
    }
    setMarkdownEditorInteractionActive: (active: boolean) => {
        active: boolean
    }
    setPreviewContent: (jsonContent: JSONContent) => {
        jsonContent: JSONContent
    }
    setShowHistory: (showHistory: boolean) => {
        showHistory: boolean
    }
    setVariables: (
        variables: NotebookVariable[],
        widgetInput?: string
    ) => {
        variables: NotebookVariable[]
        widgetInput: string | undefined
    }
    showMarkdownMergeConflictDetails: (conflicts: NotebookCollaborationConflict[]) => {
        conflicts: NotebookCollaborationConflict[]
    }
    unregisterNodeLogic: (nodeId: string) => {
        nodeId: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        canvasFiltersOverride: (arg: any) => any
        shortId: (shortId: string) => string
        mode: (arg: any) => NotebookLogicMode
        isTemplate: (shortId: string) => boolean
        isLocalOnly: (arg: any, isTemplate: boolean) => boolean
        markdownRealtimeEnabled: (
            arg: any,
            mode: NotebookLogicMode,
            isLocalOnly: boolean,
            notebook: NotebookType | null
        ) => boolean
        notebookMissing: (notebook: NotebookType | null, notebookLoading: boolean, mode: NotebookLogicMode) => boolean
        markdownRemoteCarets: (
            markdownRemotePresence: Record<string, NotebookRemotePresenceState>
        ) => RemoteNotebookCaret[]
        markdownRemoteParticipants: (
            markdownRemotePresence: Record<string, NotebookRemotePresenceState>
        ) => NotebookRemoteParticipant[]
        notebookPresenceParticipants: (
            user: UserType | null,
            markdownRemoteParticipants: NotebookPresenceState[],
            markdownAIPresenceActive: boolean
        ) => NotebookPresenceParticipant[]
        content: (
            notebook: NotebookType | null,
            localContent: JSONContent | null,
            previewContent: JSONContent | null
        ) => JSONContent
        markdownEditorMarkdown: (content: JSONContent) => string
        markdownEditorNodeId: (content: JSONContent) => string
        markdownEditorValue: (markdownEditorDraft: string | null, markdownEditorMarkdown: string) => string
        title: (notebook: NotebookType | null, content: JSONContent) => string
        hasUnsavedVariables: (localVariables: NotebookVariable[] | null, notebook: NotebookType | null) => boolean
        syncStatus: (
            notebook: NotebookType | null,
            notebookLoading: boolean,
            localContent: JSONContent | null,
            isLocalOnly: boolean,
            previewContent: JSONContent | null,
            hasUnsavedVariables: boolean
        ) => NotebookSyncStatus
        editingNodeLogics: (
            editingNodeIds: Record<string, true>,
            nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>,
            isShared: boolean
        ) => BuiltLogic<notebookNodeLogicType>[]
        findNodeLogic: (
            nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>
        ) => (type: NotebookNodeType, attributes: Record<string, any>) => notebookNodeLogicType | null
        findNodeLogicById: (
            nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>
        ) => (id: string) => BuiltLogic<notebookNodeLogicType> | null
        nodeLogicsWithChildren: (
            nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>,
            content: JSONContent
        ) => BuiltLogic<notebookNodeLogicType>[]
        sqlV2NodeSummaries: (content: JSONContent) => SqlV2NodeSummary[]
        runnableCellNodeIds: (content: JSONContent) => string[]
        frameNodeSummaries: (content: JSONContent) => NotebookFrameNodeSummary[]
        dependencyGraph: (contentAtLastRun: JSONContent | null) => NotebookDependencyGraph
        sqlNodeIndices: (content: JSONContent) => Map<string, number>
        isShowingLeftColumn: (showHistory: boolean) => boolean
        variables: (localVariables: NotebookVariable[] | null, notebook: NotebookType | null) => NotebookVariable[]
        variableErrors: (variables: NotebookVariable[], content: JSONContent) => (string | null)[]
        runnableVariables: (variables: NotebookVariable[], content: JSONContent) => NotebookVariable[]
        showVariables: (showVariablesOverride: boolean | null, variables: NotebookVariable[]) => boolean
        canEditNotebook: (
            previewContent: JSONContent | null,
            notebook: NotebookType | null,
            mode: NotebookLogicMode
        ) => boolean
        isEditable: (shouldBeEditable: boolean, canEditNotebook: boolean) => boolean
        isShared: (arg: any) => boolean
        cachedInsightsByShortId: (arg: any) => Record<string, InsightModel>
        cachedInlineQueryResultsByNodeId: (arg: any) => Record<string, AnyResponseType>
        getSharedCachedInsight: (
            isShared: boolean,
            cachedInsightsByShortId: Record<string, InsightModel<Node<Record<string, any>>>>
        ) => (shortId: string | null | undefined) => InsightModel | null
        getSharedCachedInlineQueryResults: (
            isShared: boolean,
            cachedInlineQueryResultsByNodeId: Record<string, AnyResponseType>
        ) => (nodeId: string | null | undefined) => AnyResponseType | null
        personUUIDFromCanvasOverride: (arg: any) => string | null
        activeCommentMarkId: (selectedCommentId: string | null, comments: CommentType[] | null) => string | null
    }
}

export type notebookLogicType = MakeLogicType<
    notebookLogicValues,
    notebookLogicActions,
    NotebookLogicProps,
    notebookLogicMeta
>

export const notebookLogic = kea<notebookLogicType>([
    props({} as NotebookLogicProps),
    path((key) => ['scenes', 'notebooks', 'Notebook', 'notebookLogic', key]),
    // Keep the legacy suffix because scratchpad content is persisted under this key.
    key(({ shortId, mode }) => `${shortId}-${mode === 'canvas' ? mode : undefined}`),

    connect((props: NotebookLogicProps) => ({
        values: [
            notebooksModel,
            ['scratchpadNotebook', 'notebookTemplates'],
            commentsLogic({
                scope: ActivityScope.NOTEBOOK,
                item_id: props.shortId,
            }),
            ['comments', 'selectedCommentId'],
            notebookKernelInfoLogic({
                shortId: props.shortId,
                mode: props.mode,
                // A shared view is exactly the one that renders from cachedNotebook, and both kernel
                // endpoints are team-scoped. This is the mount that matters: the panel is not the
                // only thing that brings the logic up.
                isShared: !!props.cachedNotebook,
            }),
            ['kernelInfo'],
            notebookSettingsLogic,
            ['showKernelInfo', 'showVariablesOverride'],
            userLogic,
            ['user'],
        ],
        actions: [
            notebookSettingsLogic,
            ['setShowVariables'],
            notebooksModel,
            ['receiveNotebookUpdate'],
            sidePanelStateLogic,
            ['openSidePanel'],
            commentsLogic({
                scope: ActivityScope.NOTEBOOK,
                item_id: props.shortId,
            }),
            ['setItemContext', 'maybeLoadComments'],
            // Connected so the dependency-graph snapshot can refresh when a cell run finishes.
            notebookNodeStalenessLogic({ shortId: props.shortId }),
            ['nodeRunFinished'],
        ],
    })),
    actions({
        notebookEditorMounted: true,
        notebookEditorUnmounted: true,
        setAutosavePaused: (paused: boolean) => ({ paused }),
        setMarkdownEditorInteractionActive: (active: boolean) => ({ active }),
        setMarkdownAIPresenceActive: (active: boolean) => ({ active }),
        handleMarkdownEditorChange: (markdown: string) => ({ markdown }),
        setMarkdownEditorDraft: (draft: string | null) => ({ draft }),
        setMarkdownEditorBuffer: (buffered: string | null) => ({ buffered }),
        applyNotebookArtifactMarkdown: (
            content: NotebookArtifactContent,
            conversationId?: string,
            mode: NotebookArtifactApplyMode = 'replace'
        ) => ({ content, conversationId, mode }),
        setLocalContent: (jsonContent: JSONContent, skipCapture = false) => ({
            jsonContent,
            skipCapture,
        }),
        clearLocalContent: true,
        setVariables: (variables: NotebookVariable[], widgetInput?: string) => ({ variables, widgetInput }),
        clearLocalVariables: true,
        notebookVariablesSaved: (variables: NotebookVariableApi[]) => ({ variables }),
        setPreviewContent: (jsonContent: JSONContent) => ({ jsonContent }),
        clearPreviewContent: true,
        /** Make the previewed history version the local content and close the history panel. */
        revertToPreviewContent: true,
        loadNotebook: true,
        scheduleNotebookRefresh: true,
        connectMarkdownUpdateStream: true,
        disconnectMarkdownUpdateStream: true,
        /** Apply a canonical remote state (streamed diff or 409 replay) without refetching. */
        applyRemoteNotebookContent: (content: JSONContent, version: number) => ({ content, version }),
        handleMarkdownStreamEvent: (event: MarkdownStreamEvent) => ({ event }),
        processPendingMarkdownStreamEvents: true,
        handleRemotePresence: (presence: Omit<NotebookRemotePresenceState, 'lastSeenAt'>) => ({
            presence,
            receivedAt: Date.now(),
        }),
        pruneRemotePresence: () => ({ now: Date.now() }),
        /** Broadcast the local caret; null means the selection left the notebook. */
        publishMarkdownCaret: (position: MarkdownNotebookCaretPosition | null) => ({ position }),
        reportMarkdownMergeConflicts: (conflicts: NotebookCollaborationConflict[]) => ({ conflicts }),
        showMarkdownMergeConflictDetails: (conflicts: NotebookCollaborationConflict[]) => ({ conflicts }),
        dismissMarkdownMergeConflictDetails: true,
        saveNotebook: (notebook: Pick<NotebookType, 'content' | 'title'>) => ({ notebook }),
        saveNotebookNow: true,
        renameNotebook: (title: string) => ({ title }),
        setEditingNodeEditing: (nodeId: string, editing: boolean) => ({ nodeId, editing }),
        exportJSON: true,
        downloadMarkdown: true,
        copyMarkdown: true,
        registerNodeLogic: (nodeId: string, nodeLogic: BuiltLogic<notebookNodeLogicType>) => ({ nodeId, nodeLogic }),
        unregisterNodeLogic: (nodeId: string) => ({ nodeId }),
        setEditable: (editable: boolean) => ({ editable }),
        pasteAfterLastNode: (content: string) => ({
            content,
        }),
        insertAfterLastNode: (content: JSONContent) => ({
            content,
        }),
        setShowHistory: (showHistory: boolean) => ({ showHistory }),
        setContainerSize: (containerSize: 'small' | 'medium') => ({ containerSize }),
        setContentAtLastRun: (content: JSONContent | null) => ({ content }),
        insertComment: (context: Record<string, any>) => ({ context }),
        selectComment: (itemContextId: string) => ({ itemContextId }),
        openShareModal: true,
        closeShareModal: true,
        setAccessDeniedToNotebook: true,
    }),
    reducers(({ props }) => ({
        mountedEditorCount: [
            0,
            {
                notebookEditorMounted: (count) => count + 1,
                notebookEditorUnmounted: (count) => Math.max(0, count - 1),
            },
        ],
        isShareModalOpen: [
            false,
            {
                openShareModal: () => true,
                closeShareModal: () => false,
            },
        ],
        accessDeniedToNotebook: [false, { setAccessDeniedToNotebook: () => true }],
        localContent: [
            null as JSONContent | null,
            { persist: props.mode !== 'canvas', prefix: NOTEBOOKS_VERSION },
            {
                setLocalContent: (_, { jsonContent }) => jsonContent,
                clearLocalContent: () => null,
            },
        ],
        // The document as of the last run: a cell output exists only after its cell has run.
        contentAtLastRun: [
            null as JSONContent | null,
            {
                setContentAtLastRun: (_, { content }) => content,
            },
        ],
        // Local edits ahead of the saved notebook; null means "nothing edited yet, use the server's".
        localVariables: [
            null as NotebookVariable[] | null,
            {
                setVariables: (_, { variables }) => variables,
                // Dropped once the save round-trips, so `variables` falls back to the server's
                // copy and the bar stops reporting an unsaved edit that already landed.
                clearLocalVariables: () => null,
            },
        ],
        previewContent: [
            null as JSONContent | null,
            {
                setPreviewContent: (_, { jsonContent }) => jsonContent,
                clearPreviewContent: () => null,
            },
        ],
        autosavePaused: [
            false,
            {
                setAutosavePaused: (_, { paused }) => paused,
            },
        ],
        markdownEditorInteractionActive: [
            false,
            {
                setMarkdownEditorInteractionActive: (_, { active }) => active,
            },
        ],
        // The markdown the editor renders while an interaction (insert menu, toolbar) is active —
        // it freezes the editor value so logic-side content changes don't disturb the interaction.
        markdownEditorDraft: [
            null as string | null,
            {
                setMarkdownEditorDraft: (_, { draft }) => draft,
            },
        ],
        // Edits made while an interaction is active, flushed to localContent when it ends.
        markdownEditorBuffer: [
            null as string | null,
            {
                setMarkdownEditorBuffer: (_, { buffered }) => buffered,
            },
        ],
        markdownMergeConflictDetails: [
            null as NotebookCollaborationConflict[] | null,
            {
                showMarkdownMergeConflictDetails: (_, { conflicts }) => conflicts,
                dismissMarkdownMergeConflictDetails: () => null,
            },
        ],
        markdownRemotePresence: [
            {} as Record<string, NotebookRemotePresenceState>,
            {
                handleRemotePresence: (state, { presence, receivedAt }) => ({
                    ...state,
                    [presence.clientId]: { ...presence, lastSeenAt: receivedAt },
                }),
                pruneRemotePresence: (state, { now }) => pruneNotebookRemotePresence(state, now, PRESENCE_TTL_MS),
                disconnectMarkdownUpdateStream: () => ({}),
            },
        ],
        markdownAIPresenceActive: [
            false,
            {
                setMarkdownAIPresenceActive: (_, { active }) => active,
                disconnectMarkdownUpdateStream: () => false,
            },
        ],
        editingNodeIds: [
            {} as Record<string, true>,
            {
                setEditingNodeEditing: (state, { nodeId, editing }) => {
                    if (editing) {
                        return {
                            ...state,
                            [nodeId]: true,
                        }
                    }
                    if (!state[nodeId]) {
                        return state
                    }
                    const { [nodeId]: _, ...rest } = state
                    return rest
                },
                unregisterNodeLogic: (state, { nodeId }) => {
                    if (!state[nodeId]) {
                        return state
                    }
                    const { [nodeId]: _, ...rest } = state
                    return rest
                },
            },
        ],
        nodeLogics: [
            {} as Record<string, BuiltLogic<notebookNodeLogicType>>,
            {
                registerNodeLogic: (state, { nodeId, nodeLogic }) => {
                    if (nodeId === null) {
                        return state
                    }
                    return {
                        ...state,
                        [nodeId]: nodeLogic,
                    }
                },
                unregisterNodeLogic: (state, { nodeId }) => {
                    const newState = { ...state }
                    if (nodeId !== null) {
                        delete newState[nodeId]
                    }
                    return newState
                },
            },
        ],
        shouldBeEditable: [
            false,
            {
                setEditable: (_, { editable }) => editable,
            },
        ],
        showHistory: [
            false,
            {
                setShowHistory: (_, { showHistory }) => showHistory,
            },
        ],
        containerSize: [
            'small' as 'small' | 'medium',
            {
                setContainerSize: (_, { containerSize }) => containerSize,
            },
        ],
    })),
    loaders(({ values, props, actions, cache }) => ({
        notebook: [
            (canRetainNotebook(props) ? retainedNotebooks.get(props.shortId) : null) as NotebookType | null,
            {
                loadNotebook: async () => {
                    let response: NotebookType | null = null

                    if (values.mode !== 'notebook') {
                        return null
                    }

                    if (props.cachedNotebook) {
                        response = props.cachedNotebook
                    } else if (props.shortId === SCRATCHPAD_NOTEBOOK.short_id) {
                        response = {
                            ...values.scratchpadNotebook,
                            content: null,
                            text_content: null,
                            version: 0,
                            user_access_level: AccessControlLevel.Editor,
                        }
                    } else if (props.shortId.startsWith('template-')) {
                        response =
                            values.notebookTemplates.find((template) => template.short_id === props.shortId) || null
                        if (!response) {
                            return null
                        }
                    } else {
                        try {
                            response = await api.notebooks.get(props.shortId, undefined, {
                                'If-None-Match': values.notebook?.version,
                            })
                        } catch (e: any) {
                            if (e.status === 403 && e.code === 'permission_denied') {
                                retainedNotebooks.delete(props.shortId)
                                actions.setAccessDeniedToNotebook()
                            } else if (e.status === 304) {
                                // Indicates nothing has changed
                                return values.notebook
                            } else if (e.status === 404) {
                                retainedNotebooks.delete(props.shortId)
                                return null
                            }
                            throw e
                        }
                    }

                    const { migrate } = await retryImport(() => import('./migrations/migrate'))
                    return await migrate(response, { skipApiUpgrade: !!values.isShared })
                },

                saveNotebook: async ({ notebook }) => {
                    if (!values.notebook) {
                        return values.notebook
                    }

                    const notebookContent = notebook.content
                    const baselineVersion = values.notebook.version
                    const baseMarkdown = getMarkdownNotebookMarkdown(values.notebook.content)
                    const nextMarkdown = getMarkdownNotebookMarkdown(notebookContent)
                    const nodeId = getMarkdownNotebookNodeId(values.notebook.content)

                    if (nextMarkdown === baseMarkdown) {
                        if ((notebook.title ?? '') !== (values.notebook.title ?? '')) {
                            const response = await api.notebooks.update(values.notebook.short_id, {
                                title: notebook.title,
                            })
                            refreshTreeItem('notebook', String(values.notebook.short_id))
                            return response
                        }
                        return values.notebook
                    }

                    cache.markdownClientId = cache.markdownClientId || getNotebookMarkdownClientId()
                    try {
                        const response = await api.notebooks.markdownSave(values.notebook.short_id, {
                            client_id: cache.markdownClientId,
                            version: baselineVersion,
                            content: notebookContent,
                            text_content: getNotebookTextContent(notebookContent),
                            title: notebook.title,
                            cursor: cache.lastMarkdownCaret
                                ? caretPositionToApiCursor(cache.lastMarkdownCaret)
                                : undefined,
                        })
                        refreshTreeItem('notebook', String(values.notebook.short_id))
                        posthog.capture('notebook saved', {
                            short_id: values.notebook.short_id,
                            save_path: 'markdown_realtime',
                            is_markdown: true,
                        })
                        return response
                    } catch (error: any) {
                        if (error.status === 409 && error.data?.updates) {
                            // Fold the missed diffs into our baseline to reconstruct the server
                            // state, merge our edits over it, and retry against the new version —
                            // all without refetching the notebook.
                            const updates = error.data.updates as {
                                version: number
                                diff: TextChange[]
                                base_crc?: number | null
                            }[]
                            posthog.capture('notebook markdown save conflict retried', {
                                short_id: values.notebook.short_id,
                                missed_updates: updates.length,
                            })
                            let serverMarkdown: string | null = baseMarkdown
                            for (const update of updates) {
                                if (
                                    typeof update.base_crc === 'number' &&
                                    markdownCrc(serverMarkdown) !== update.base_crc
                                ) {
                                    serverMarkdown = null
                                    break
                                }
                                serverMarkdown = tryApplyTextChanges(serverMarkdown, update.diff)
                                if (serverMarkdown === null) {
                                    break
                                }
                            }
                            if (serverMarkdown === null) {
                                // Replay didn't fit our baseline — reload; the editor merges
                                // local edits over the fresh server state via remoteValue.
                                posthog.capture('notebook markdown full reload', {
                                    short_id: values.notebook.short_id,
                                    reason: 'save_replay_failed',
                                })
                                actions.loadNotebook()
                                return values.notebook
                            }
                            const serverVersion = error.data.version as number
                            const merge = mergeNotebookMarkdownChanges({
                                baseMarkdown,
                                localMarkdown: nextMarkdown,
                                remoteMarkdown: serverMarkdown,
                            })
                            actions.applyRemoteNotebookContent(
                                buildMarkdownNotebookContent(serverMarkdown, nodeId),
                                serverVersion
                            )
                            if (merge.mergedMarkdown !== serverMarkdown) {
                                actions.saveNotebook({
                                    content: buildMarkdownNotebookContent(merge.mergedMarkdown, nodeId),
                                    title: notebook.title,
                                })
                            }
                            return values.notebook
                        }
                        if (error.status === 410) {
                            // Missed range not replayable (trimmed / mixed writers): full reload,
                            // the editor merges local edits over the fresh server state.
                            posthog.capture('notebook markdown full reload', {
                                short_id: values.notebook.short_id,
                                reason: 'stream_trimmed',
                            })
                            actions.loadNotebook()
                            return values.notebook
                        }
                        posthog.capture('notebook save failed', {
                            short_id: values.notebook.short_id,
                            save_path: 'markdown_realtime',
                            is_markdown: true,
                            status: error.status,
                        })
                        throw error
                    }
                },
                renameNotebook: async ({ title }) => {
                    if (!values.notebook) {
                        return values.notebook
                    }
                    const response = await api.notebooks.update(values.notebook.short_id, { title })
                    refreshTreeItem('notebook', String(values.notebook.short_id))
                    return response
                },
            },
        ],

        newNotebook: [
            null as NotebookType | null,
            {
                duplicateNotebook: async () => {
                    if (!values.content) {
                        return null
                    }

                    const duplicationSource =
                        values.mode === 'canvas'
                            ? 'Canvas'
                            : values.notebook?.short_id === 'scratchpad'
                              ? 'Scratchpad'
                              : values.isTemplate
                                ? 'Template'
                                : null
                    const isRegularNotebookDuplication = duplicationSource === null

                    const title = isRegularNotebookDuplication ? `${values.title} (duplicate)` : values.title

                    const content = isRegularNotebookDuplication
                        ? updateContentHeading(values.content, title)
                        : values.content

                    let textContent = getNotebookTextContent(content)
                    if (isRegularNotebookDuplication && textContent.startsWith(values.title)) {
                        textContent = title + textContent.slice(values.title.length)
                    }

                    const response = await api.notebooks.create({
                        content,
                        text_content: textContent,
                        title,
                        // The copied cells keep their `{name}` references, so a duplicate without
                        // the variables fails every SQL cell that reads one.
                        ...(values.variables.length ? { variables: values.variables } : {}),
                    })

                    posthog.capture(`notebook duplicated`, {
                        short_id: response.short_id,
                    })

                    lemonToast.success(
                        duplicationSource ? `Notebook created from ${duplicationSource}!` : 'Notebook duplicated!'
                    )

                    if (values.notebook?.short_id === 'scratchpad') {
                        // If duplicating the scratchpad, we assume they don't want the scratchpad content anymore
                        actions.clearLocalContent()
                    }

                    await openNotebook(response.short_id, props.target ?? NotebookTarget.Scene)

                    return response
                },
            },
        ],
    })),
    reducers({
        // Extends the loader reducer: canonical remote states (streamed diffs, 409 replays)
        // land in `notebook` without a refetch.
        notebook: {
            // A retained copy can render before the server denies access, so it must not stay on screen.
            setAccessDeniedToNotebook: () => null,
            loadNotebookSuccess: (state, { notebook }) => keepNewestNotebookResponse(state, notebook),
            saveNotebookSuccess: (state, { notebook }) => keepNewestNotebookResponse(state, notebook),
            applyRemoteNotebookContent: (state, { content, version }) =>
                state && version > state.version ? { ...state, content, version } : state,
            // A variables-only PATCH leaves `version` alone server-side, so only this field is
            // newer. Merging it lets the local copy be dropped without the bar snapping back to
            // the list the notebook was loaded with.
            notebookVariablesSaved: (state, { variables }) => (state ? { ...state, variables } : state),
        },
    }),
    selectors({
        canvasFiltersOverride: [() => [(_, props) => props], (props) => props.canvasFiltersOverride || []],
        shortId: [(_, p) => [p.shortId], (shortId: string) => shortId],
        mode: [() => [(_, props) => props], (props): NotebookLogicMode => props.mode ?? 'notebook'],
        isTemplate: [(s) => [s.shortId], (shortId: string): boolean => shortId.startsWith('template-')],
        isLocalOnly: [
            (s) => [(_, props) => props, s.isTemplate],
            (props, isTemplate: boolean): boolean => {
                return props.shortId === 'scratchpad' || props.mode === 'canvas' || isTemplate
            },
        ],
        markdownRealtimeEnabled: [
            (s) => [(_, props) => props, s.mode, s.isLocalOnly, s.notebook],
            (
                props: NotebookLogicProps,
                mode: NotebookLogicMode,
                isLocalOnly: boolean,
                notebook: NotebookType | null
            ): boolean => mode === 'notebook' && !props.cachedNotebook && !isLocalOnly && !!notebook,
        ],
        notebookMissing: [
            (s) => [s.notebook, s.notebookLoading, s.mode],
            (notebook: NotebookType | null, notebookLoading: boolean, mode: NotebookLogicMode): boolean => {
                return (['notebook', 'template'].includes(mode) && !notebook && !notebookLoading) ?? false
            },
        ],
        markdownRemoteCarets: [
            (s) => [s.markdownRemotePresence],
            (markdownRemotePresence: Record<string, NotebookRemotePresenceState>): RemoteNotebookCaret[] => {
                const carets: RemoteNotebookCaret[] = []
                for (const presence of Object.values(markdownRemotePresence)) {
                    const position = apiCursorToCaretPosition(presence.cursor)
                    if (position) {
                        carets.push({
                            clientId: presence.clientId,
                            userName: presence.userName,
                            color: getSeriesColor(presence.userId),
                            position,
                            version: presence.version,
                        })
                    }
                }
                return carets
            },
        ],
        markdownRemoteParticipants: [
            (s) => [s.markdownRemotePresence],
            (markdownRemotePresence: Record<string, NotebookRemotePresenceState>): NotebookRemoteParticipant[] =>
                getNotebookRemoteParticipants(markdownRemotePresence),
        ],
        notebookPresenceParticipants: [
            (s) => [s.user, s.markdownRemoteParticipants, s.markdownAIPresenceActive],
            (
                user: null | import('~/types').UserType,
                markdownRemoteParticipants: NotebookRemoteParticipant[],
                markdownAIPresenceActive: boolean
            ): NotebookPresenceParticipant[] => {
                const participants = getNotebookPresenceParticipants(user, markdownRemoteParticipants)
                if (!markdownAIPresenceActive) {
                    return participants
                }
                const aiParticipant: NotebookPresenceParticipant = {
                    clientId: NOTEBOOK_AI_PRESENCE_CLIENT_ID,
                    userId: NOTEBOOK_AI_PRESENCE_USER_ID,
                    userName: NOTEBOOK_AI_PRESENCE_NAME,
                    lastSeenAt: 0,
                    isAI: true,
                }
                const [firstParticipant, ...remainingParticipants] = participants
                return firstParticipant ? [firstParticipant, aiParticipant, ...remainingParticipants] : [aiParticipant]
            },
        ],
        content: [
            (s) => [s.notebook, s.localContent, s.previewContent],
            (
                notebook: NotebookType | null,
                localContent: JSONContent | null,
                previewContent: JSONContent | null
            ): JSONContent => {
                return convertNotebookContentForRender(previewContent || localContent || notebook?.content)
            },
        ],
        markdownEditorMarkdown: [
            (s) => [s.content],
            (content: JSONContent): string => getMarkdownNotebookMarkdown(content),
        ],
        markdownEditorNodeId: [
            (s) => [s.content],
            (content: JSONContent): string => getMarkdownNotebookNodeId(content),
        ],
        markdownEditorValue: [
            (s) => [s.markdownEditorDraft, s.markdownEditorMarkdown],
            (markdownEditorDraft: string | null, markdownEditorMarkdown: string): string =>
                markdownEditorDraft ?? markdownEditorMarkdown,
        ],
        title: [
            (s) => [s.notebook, s.content],
            (notebook: NotebookType | null, content: JSONContent): string => {
                return getMarkdownNotebookTitle(content) || notebook?.title || 'Untitled'
            },
        ],
        /**
         * Whether the bar holds an edit the server does not have yet. Compared on the savable
         * declarations only, so a draft row the person has not named cannot leave the notebook
         * reporting unsaved work forever.
         */
        hasUnsavedVariables: [
            (s) => [s.localVariables, s.notebook],
            (localVariables: NotebookVariable[] | null, notebook: NotebookType | null): boolean =>
                localVariables !== null &&
                !sameNotebookVariables(
                    getSavableNotebookVariables(localVariables),
                    parseNotebookVariables(notebook?.variables)
                ),
        ],
        syncStatus: [
            (s) => [
                s.notebook,
                s.notebookLoading,
                s.localContent,
                s.isLocalOnly,
                s.previewContent,
                s.hasUnsavedVariables,
            ],
            (
                notebook: NotebookType | null,
                notebookLoading: boolean,
                localContent: JSONContent | null,
                isLocalOnly: boolean,
                previewContent: JSONContent | null,
                hasUnsavedVariables: boolean
            ): NotebookSyncStatus => {
                if (previewContent || notebook?.is_template) {
                    return 'synced'
                }

                if (isLocalOnly) {
                    return 'local'
                }
                // Variables save on their own PATCH, so an edit to them is unsaved work even
                // when the document itself is clean.
                if (!notebook || (!localContent && !hasUnsavedVariables)) {
                    return 'synced'
                }

                if (notebookLoading) {
                    return 'saving'
                }

                return 'unsaved'
            },
        ],
        editingNodeLogics: [
            (s) => [s.editingNodeIds, s.nodeLogics, s.isShared],
            (
                editingNodeIds: Record<string, true>,
                nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>,
                isShared: boolean
            ) => {
                // Editing UI is meaningless for anonymous shared viewers and `editingNodeIds` can
                // arrive pre-populated from persisted local state — zero it out at the source so
                // the Settings panel never renders for them.
                if (isShared) {
                    return []
                }
                return Object.values(nodeLogics).filter((nodeLogic) => editingNodeIds[nodeLogic.values.nodeId])
            },
        ],
        findNodeLogic: [
            (s) => [s.nodeLogics],
            (nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>) => {
                return (type: NotebookNodeType, attributes: Record<string, any>): notebookNodeLogicType | null => {
                    const attrEntries = Object.entries(attributes || {})
                    return (
                        Object.values(nodeLogics).find((nodeLogic) => {
                            return (
                                nodeLogic.props.nodeType === type &&
                                attrEntries.every(
                                    ([attr, value]: [string, any]) => nodeLogic.props.attributes?.[attr] === value
                                )
                            )
                        }) ?? null
                    )
                }
            },
        ],
        findNodeLogicById: [
            (s) => [s.nodeLogics],
            (nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>) => {
                return (id: string) => {
                    return Object.values(nodeLogics).find((nodeLogic) => nodeLogic.values.nodeId === id) ?? null
                }
            },
        ],

        nodeLogicsWithChildren: [
            (s) => [s.nodeLogics, s.content],
            // oxlint-disable-next-line @typescript-eslint/no-unused-vars
            (nodeLogics: Record<string, BuiltLogic<notebookNodeLogicType>>, _content: JSONContent) => {
                // NOTE: _content is not but is needed to retrigger as it could mean the children have changed
                return Object.values(nodeLogics).filter((nodeLogic) =>
                    Array.isArray(nodeLogic.props.attributes?.children)
                )
            },
        ],

        sqlV2NodeSummaries: [(s) => [s.content], (content: JSONContent) => collectSqlV2Nodes(content)],
        runnableCellNodeIds: [(s) => [s.content], (content: JSONContent) => collectRunnableCellNodeIds(content)],
        frameNodeSummaries: [(s) => [s.content], (content: JSONContent) => collectNotebookFrameNodes(content)],
        dependencyGraph: [
            // Keyed on the last-run snapshot, not live content, so typing does not rebuild it.
            (s) => [s.contentAtLastRun],
            (contentAtLastRun: JSONContent | null) => buildNotebookDependencyGraph(contentAtLastRun),
        ],

        sqlNodeIndices: [
            (s) => [s.content],
            (content: JSONContent) =>
                collectNodeIndices(
                    content,
                    (node) =>
                        node.type === NotebookNodeType.Query &&
                        (isHogQLQuery(node.attrs?.query) ||
                            (node.attrs?.query?.source && isHogQLQuery(node.attrs.query.source)))
                ),
        ],

        isShowingLeftColumn: [(s) => [s.showHistory], (showHistory: boolean) => showHistory],

        // Local edits win while they exist; otherwise the saved notebook is the source.
        variables: [
            (s) => [s.localVariables, s.notebook],
            (localVariables: NotebookVariable[] | null, notebook: NotebookType | null): NotebookVariable[] =>
                localVariables ?? parseNotebookVariables(notebook?.variables),
        ],
        variableErrors: [
            (s) => [s.variables, s.content],
            (variables: NotebookVariable[], content: JSONContent): (string | null)[] => {
                const errors = getNotebookVariableErrors(variables, getNotebookVariableConflictNames(content))
                // A row that was just added has no name yet. Reporting that back before the
                // person can type is noise, not feedback.
                return errors.map((error, index) => (isNotebookVariableDraft(variables[index]) ? null : error))
            },
        ],
        // Only valid, unique declarations are safe to bind into a run.
        runnableVariables: [
            (s) => [s.variables, s.content],
            (variables: NotebookVariable[], content: JSONContent): NotebookVariable[] =>
                getRunnableNotebookVariables(variables, getNotebookVariableConflictNames(content)),
        ],
        // Open by default only once the notebook has variables — an empty bar is noise on a
        // notebook that does not use them. The toggle overrides in both directions.
        showVariables: [
            (s) => [s.showVariablesOverride, s.variables],
            (showVariablesOverride: boolean | null, variables: NotebookVariable[]): boolean =>
                showVariablesOverride ?? variables.length > 0,
        ],

        // Whether this reader may change the notebook at all, independent of the view/edit toggle.
        // A canvas is local to the reader, so it always qualifies. A history preview never does,
        // because it shows a version the reader is not editing. Gate a control that has to work in
        // view mode on this rather than on `isEditable`, which is false whenever the editors are
        // off screen.
        canEditNotebook: [
            (s) => [s.previewContent, s.notebook, s.mode],
            (previewContent: JSONContent | null, notebook: NotebookType | null, mode: NotebookLogicMode) =>
                mode === 'canvas' ||
                (!previewContent &&
                    !!notebook?.user_access_level &&
                    accessLevelSatisfied(
                        AccessControlResourceType.Notebook,
                        notebook.user_access_level,
                        AccessControlLevel.Editor
                    )),
        ],

        isEditable: [
            (s) => [s.shouldBeEditable, s.canEditNotebook],
            (shouldBeEditable: boolean, canEditNotebook: boolean) => shouldBeEditable && canEditNotebook,
        ],

        isShared: [() => [(_, props) => props.cachedNotebook], (cachedNotebook): boolean => !!cachedNotebook],

        cachedInsightsByShortId: [
            () => [(_, props) => props.cachedInsightsByShortId],
            (cachedInsightsByShortId): Record<string, InsightModel> => cachedInsightsByShortId ?? {},
        ],

        cachedInlineQueryResultsByNodeId: [
            () => [(_, props) => props.cachedInlineQueryResultsByNodeId],
            (cachedInlineQueryResultsByNodeId): Record<string, AnyResponseType> =>
                cachedInlineQueryResultsByNodeId ?? {},
        ],

        getSharedCachedInsight: [
            (s) => [s.isShared, s.cachedInsightsByShortId],
            (isShared: boolean, cachedInsightsByShortId: Record<string, InsightModel>) =>
                (shortId: string | null | undefined): InsightModel | null => {
                    if (!isShared || !shortId) {
                        return null
                    }
                    return cachedInsightsByShortId[shortId] ?? null
                },
        ],
        getSharedCachedInlineQueryResults: [
            (s) => [s.isShared, s.cachedInlineQueryResultsByNodeId],
            (isShared: boolean, cachedInlineQueryResultsByNodeId: Record<string, AnyResponseType>) =>
                (nodeId: string | null | undefined): AnyResponseType | null => {
                    if (!isShared || !nodeId) {
                        return null
                    }
                    return cachedInlineQueryResultsByNodeId[nodeId] ?? null
                },
        ],

        personUUIDFromCanvasOverride: [
            () => [(_, props) => props],
            (props: NotebookLogicProps): string | null => {
                if (!props.canvasFiltersOverride || props.canvasFiltersOverride.length === 0) {
                    return null
                }
                return props.canvasFiltersOverride.find((filter: AnyPropertyFilter) => filter.key === 'person_id')
                    ?.value as string
            },
        ],

        activeCommentMarkId: [
            (s) => [s.selectedCommentId, s.comments],
            (selectedCommentId: string | null, comments: import('~/types').CommentType[] | null): string | null => {
                if (!selectedCommentId) {
                    return null
                }
                const comment = comments?.find((c) => c.id === selectedCommentId)
                return comment?.item_context?.type === 'mark' ? (comment.item_context.id ?? null) : null
            },
        ],
    }),
    listeners(({ values, actions, cache, props, selectors }) => ({
        // Variables save on their own PATCH rather than through the markdown save path: they are
        // a notebook property, not document content. Debounced so typing a name is one request.
        setVariables: async ({ variables, widgetInput }, breakpoint, _action, previousState) => {
            if (widgetInput) {
                const pending: Set<string> = (cache.pendingWidgetInputs ??= new Set<string>())
                pending.add(widgetInput)
            }
            // Every cell that reads a changed variable now shows a result computed from the old
            // value, so mark it (and its downstream) stale — the same contract as an upstream
            // cell's run landing. Diffed against the pre-reducer state so a rename counts as
            // both halves: the old name disappeared and the new one appeared.
            const affected = changedNotebookVariableNames(selectors.variables(previousState), variables)
            notebookNodeStalenessLogic
                .findMounted({ shortId: props.shortId })
                ?.actions.variablesChanged(affected, values.content)

            if (values.isLocalOnly || !values.notebook) {
                return
            }
            const runSavedWidgetInputs = (): void => {
                const changed: Set<string> | undefined = cache.savedWidgetInputsToRun
                cache.pendingWidgetInputs?.clear()
                if (changed?.size) {
                    const names = [...changed]
                    changed.clear()
                    notebookNodeStalenessLogic
                        .findMounted({ shortId: props.shortId })
                        ?.actions.runForWidgetVariables(names, values.content)
                }
            }
            await breakpoint(500)

            // A slider can return to its original value while the first PATCH is in flight.
            // Compare against the value that reached the server before skipping the second save.
            if (cache.pendingWidgetInputs?.size && cache.variableWrite) {
                const earlier: NotebookApi | null = await cache.variableWrite.catch(() => null)
                breakpoint()
                if (earlier?.variables) {
                    actions.notebookVariablesSaved(earlier.variables)
                }
            }

            // Adding a row, or typing a name the API would reject, changes nothing the server can
            // store. Saving anyway returned a 400 and an error toast for a row the person had not
            // finished filling in.
            if (!values.hasUnsavedVariables) {
                runSavedWidgetInputs()
                return
            }

            // Send only what the API accepts. One unnamed row would fail the whole PATCH and take
            // the valid declarations with it.
            const savable = getSavableNotebookVariables(values.variables)
            const saved = parseNotebookVariables(values.notebook?.variables)
            const heldBack = savable.length !== values.variables.length

            // A row that is still on screen but too invalid to send is withheld from the payload,
            // and a PATCH replaces the whole list. Sending it would delete the saved variable
            // behind that row, so a typo in a name would drop the value it holds. Hold the whole
            // save instead: the bar keeps the edit and goes on reporting unsaved work. A row the
            // person actually removed leaves nothing behind, so a real deletion still saves.
            if (heldBack && droppedSavedNotebookVariables(savable, saved).length > 0) {
                return
            }

            let response: NotebookApi
            try {
                cache.variableWrite = notebooksPartialUpdate(String(ApiConfig.getCurrentTeamId()), props.shortId, {
                    variables: savable,
                })
                response = await cache.variableWrite
                const pending: Set<string> | undefined = cache.pendingWidgetInputs
                if (pending?.size) {
                    const changed: Set<string> = (cache.savedWidgetInputsToRun ??= new Set<string>())
                    for (const name of changedNotebookVariableNames(
                        saved,
                        parseNotebookVariables(response.variables ?? savable)
                    )) {
                        if (pending.has(name)) {
                            changed.add(name)
                        }
                    }
                }
            } catch (error) {
                // The bar keeps the edit, so the next change retries it. Losing a value silently
                // would be worse than an error the user can act on.
                if (cache.pendingWidgetInputs?.size) {
                    posthog.capture('notebook widget input update', { phase: 'save_failed' })
                }
                lemonToast.error('Could not save notebook variables')
                posthog.captureException(error)
                return
            }

            // The debounce holds the next request but does not cancel one already in flight, so
            // two saves can overlap. Applying this older response would revert the bar to the list
            // the newer save replaced. Outside the catch above: this throws to abort, not to fail.
            breakpoint()

            delete cache.variableWrite
            const editor = response.last_modified_by
            actions.receiveNotebookUpdate({
                ...values.notebook,
                title: response.title ?? undefined,
                last_modified_at: response.last_modified_at,
                last_modified_by: editor
                    ? {
                          id: editor.id,
                          uuid: editor.uuid,
                          distinct_id: editor.distinct_id ?? '',
                          email: editor.email,
                          first_name: editor.first_name ?? '',
                          last_name: editor.last_name,
                          is_email_verified: editor.is_email_verified,
                          role_at_organization: editor.role_at_organization,
                          hedgehog_config:
                              values.notebook.last_modified_by?.id === editor.id
                                  ? values.notebook.last_modified_by.hedgehog_config
                                  : undefined,
                      }
                    : null,
            })
            // notebooksModel only holds list rows, so the notebook this logic renders from needs
            // the saved list too. Without it the bar drops back to the copy the page loaded with
            // and the row the person just named disappears. An absent field falls back to what we
            // sent, which the server accepted, rather than to "no variables".
            actions.notebookVariablesSaved(response.variables ?? savable)
            runSavedWidgetInputs()
            // Only drop the local copy when it still matches what we just saved — a keystroke that
            // landed during the request is newer and must survive to its own save. A draft that
            // was held back lives only in the local copy, so that copy has to stay.
            if (values.localVariables === variables && !heldBack) {
                actions.clearLocalVariables()
            }
        },
        connectMarkdownUpdateStream: () => {
            if (!values.markdownRealtimeEnabled) {
                return
            }
            cache.markdownClientId = cache.markdownClientId || getNotebookMarkdownClientId()

            cache.disposables.add(
                () => {
                    const controller = new AbortController()
                    let retryAttempt = 0

                    const onMessage = (msg: EventSourceMessage): void => {
                        if (msg.id) {
                            cache.markdownUpdateStreamLastEventId = msg.id
                        }

                        if (msg.event === 'presence' && msg.data) {
                            try {
                                const presence = parseRemotePresencePayload(JSON.parse(msg.data))
                                if (presence && presence.clientId !== cache.markdownClientId) {
                                    actions.handleRemotePresence(presence)
                                }
                            } catch (e) {
                                posthog.captureException(e as Error, { action: 'notebook presence stream parse' })
                            }
                            return
                        }

                        if (msg.event !== 'update' && msg.event !== 'step') {
                            return
                        }

                        let version = msg.id ? parseInt(msg.id.split('-', 1)[0], 10) : null
                        let diff: TextChange[] | null = null
                        let baseCrc: number | null = null
                        let clientId: string | null = null
                        if (msg.event === 'update' && msg.data) {
                            try {
                                const payload = JSON.parse(msg.data) as {
                                    version?: unknown
                                    diff?: unknown
                                    base_crc?: unknown
                                    client_id?: unknown
                                }
                                if (typeof payload.version === 'number') {
                                    version = payload.version
                                }
                                diff = Array.isArray(payload.diff) ? (payload.diff as TextChange[]) : null
                                baseCrc = typeof payload.base_crc === 'number' ? payload.base_crc : null
                                clientId = typeof payload.client_id === 'string' ? payload.client_id : null

                                // Saves piggyback the author's caret so it moves in the same
                                // paint as the text change lands. CAS entries carry no version
                                // field — the stream id (already folded into `version`) is it.
                                const presence = parseRemotePresencePayload(payload)
                                if (presence && presence.clientId !== cache.markdownClientId) {
                                    actions.handleRemotePresence({ ...presence, version: version ?? presence.version })
                                }
                            } catch (e) {
                                posthog.captureException(e as Error, { action: 'notebook markdown stream parse' })
                            }
                        }

                        if (!version || !Number.isFinite(version)) {
                            return
                        }

                        actions.handleMarkdownStreamEvent({ version, diff, baseCrc, clientId })
                    }

                    const onError = (error: any): number | void => {
                        if (controller.signal.aborted) {
                            return
                        }
                        if (retryAttempt === 0) {
                            const message = error instanceof Error ? error.message : String(error)
                            posthog.captureException(error instanceof Error ? error : new Error(message), {
                                action: 'notebook markdown stream',
                            })
                        }
                        const retryDelay = Math.min(1000 * 2 ** retryAttempt, 30_000)
                        retryAttempt = Math.min(retryAttempt + 1, 5)
                        return retryDelay
                    }

                    const onClose = (): void => {
                        if (controller.signal.aborted) {
                            return
                        }
                        actions.connectMarkdownUpdateStream()
                    }

                    void streamEvents(
                        getNotebooksCollabStreamRetrieveUrl(String(ApiConfig.getCurrentProjectId()), values.shortId),
                        {
                            onMessage,
                            onError,
                            onOpen: () => {
                                retryAttempt = 0
                            },
                            onClose,
                            signal: controller.signal,
                            headers: {
                                'Last-Event-ID':
                                    cache.markdownUpdateStreamLastEventId ?? `${values.notebook?.version ?? 0}-1`,
                            },
                        }
                    ).catch((error) => {
                        if (controller.signal.aborted) {
                            return
                        }
                        onError(error)
                        actions.connectMarkdownUpdateStream()
                    })

                    return () => controller.abort()
                },
                'markdownUpdateStream',
                { pauseOnPageHidden: true }
            )

            cache.disposables.add(() => {
                const intervalId = window.setInterval(() => actions.pruneRemotePresence(), PRESENCE_PRUNE_INTERVAL_MS)
                return () => window.clearInterval(intervalId)
            }, 'markdownPresencePrune')

            // Re-announce the caret while idle so it outlives the receivers' TTL. Pausing on
            // hidden tabs is deliberate: backgrounded editors' carets fade out remotely.
            cache.disposables.add(() => {
                const intervalId = window.setInterval(() => {
                    if (cache.lastMarkdownCaret) {
                        actions.publishMarkdownCaret(cache.lastMarkdownCaret)
                    }
                }, PRESENCE_HEARTBEAT_MS)
                return () => window.clearInterval(intervalId)
            }, 'markdownPresenceHeartbeat')
        },
        disconnectMarkdownUpdateStream: () => {
            cache.disposables.dispose('markdownUpdateStream')
            cache.disposables.dispose('markdownPresencePrune')
            cache.disposables.dispose('markdownPresenceHeartbeat')
            cache.markdownUpdateStreamLastEventId = undefined
            cache.pendingMarkdownStreamEvents = []
        },
        publishMarkdownCaret: async ({ position }, breakpoint) => {
            cache.lastMarkdownCaret = position
            if (!position || !values.markdownRealtimeEnabled || !values.isEditable || !values.notebook) {
                return
            }
            await breakpoint(PRESENCE_PUBLISH_DEBOUNCE_MS)

            // Skip unchanged positions between heartbeats: selectionchange fires on scroll
            // and re-renders without the caret actually moving.
            const serialized = JSON.stringify(position)
            if (
                cache.lastSentMarkdownCaret === serialized &&
                Date.now() - (cache.lastSentMarkdownCaretAt ?? 0) < PRESENCE_HEARTBEAT_MS
            ) {
                return
            }

            cache.markdownClientId = cache.markdownClientId || getNotebookMarkdownClientId()
            try {
                await notebooksCollabPresenceCreate(String(getCurrentTeamId()), values.notebook.short_id, {
                    client_id: cache.markdownClientId,
                    version: values.notebook.version,
                    cursor: caretPositionToApiCursor(position),
                })
                cache.lastSentMarkdownCaret = serialized
                cache.lastSentMarkdownCaretAt = Date.now()
            } catch {
                // Presence is lossy by design; the next ping self-heals.
            }
        },
        handleMarkdownStreamEvent: ({ event }) => {
            if (event.clientId && event.clientId === cache.markdownClientId) {
                // Our own save echoing back; the save response already advanced our state.
                return
            }
            const notebook = values.notebook
            if (!notebook || event.version <= notebook.version) {
                return
            }
            if (values.notebookLoading) {
                // A load or save is mid-flight and lastEventId has already advanced past this
                // event, so dropping it would leave us permanently stale. Queue and replay
                // once the loader settles.
                cache.pendingMarkdownStreamEvents = [...(cache.pendingMarkdownStreamEvents ?? []), event]
                return
            }
            if (event.diff && event.version === notebook.version + 1 && isMarkdownNotebookContent(notebook.content)) {
                const baseMarkdown = getMarkdownNotebookMarkdown(notebook.content)
                const baseMatches = typeof event.baseCrc !== 'number' || markdownCrc(baseMarkdown) === event.baseCrc
                const nextMarkdown = baseMatches ? tryApplyTextChanges(baseMarkdown, event.diff) : null
                if (nextMarkdown !== null) {
                    // Diffs are exact version transitions, so the result is canonical server
                    // state — no GET needed. The editor merges any local edits over it.
                    actions.applyRemoteNotebookContent(
                        buildMarkdownNotebookContent(nextMarkdown, getMarkdownNotebookNodeId(notebook.content)),
                        event.version
                    )
                    return
                }
            }
            // Version gap, diff-less ping, or a diff that doesn't fit our base: full reload.
            if (isMarkdownNotebookContent(notebook.content)) {
                posthog.capture('notebook markdown full reload', {
                    short_id: notebook.short_id,
                    reason: !event.diff
                        ? 'missing_diff'
                        : event.version !== notebook.version + 1
                          ? 'version_gap'
                          : 'diff_mismatch',
                })
            }
            actions.loadNotebook()
        },
        processPendingMarkdownStreamEvents: () => {
            const pending: MarkdownStreamEvent[] = cache.pendingMarkdownStreamEvents ?? []
            if (!pending.length) {
                return
            }
            cache.pendingMarkdownStreamEvents = []
            pending.sort((a, b) => a.version - b.version).forEach((event) => actions.handleMarkdownStreamEvent(event))
        },
        reportMarkdownMergeConflicts: ({ conflicts }) => {
            if (!conflicts.length) {
                return
            }
            posthog.capture('notebook markdown merge conflict', {
                short_id: values.notebook?.short_id,
                conflict_count: conflicts.length,
            })
            lemonToast.warning(
                conflicts.length === 1
                    ? "Your edit and a collaborator's edit to the same block couldn't be merged — your version is showing."
                    : `Your edits and a collaborator's edits to ${conflicts.length} blocks couldn't be merged — your versions are showing.`,
                {
                    toastId: `notebook-merge-conflict-${values.shortId}`,
                    button: {
                        label: 'Review',
                        action: () => {
                            posthog.capture('notebook markdown merge conflict reviewed', {
                                short_id: values.notebook?.short_id,
                                conflict_count: conflicts.length,
                            })
                            actions.showMarkdownMergeConflictDetails(conflicts)
                        },
                    },
                }
            )
        },
        insertAfterLastNode: async ({ content }) => {
            await runWhenNotebookIsReady(
                () => values.isLocalOnly || !!values.notebook,
                () => {
                    const markdownContent = appendContentToMarkdownNotebook(values.content, content)
                    if (markdownContent) {
                        actions.setLocalContent(markdownContent)
                    }
                }
            )
        },
        pasteAfterLastNode: async ({ content }) => {
            await runWhenNotebookIsReady(
                () => values.isLocalOnly || !!values.notebook,
                () => {
                    const markdownContent = appendContentToMarkdownNotebook(values.content, content)
                    if (markdownContent) {
                        actions.setLocalContent(markdownContent)
                    }
                }
            )
        },
        handleMarkdownEditorChange: ({ markdown }) => {
            if (values.markdownEditorInteractionActive) {
                actions.setMarkdownEditorBuffer(markdown)
                actions.setMarkdownEditorDraft(markdown)
                return
            }

            if (markdown === values.markdownEditorMarkdown) {
                return
            }

            actions.setLocalContent(buildMarkdownNotebookContent(markdown, values.markdownEditorNodeId))
        },

        setMarkdownEditorInteractionActive: ({ active }) => {
            if (active) {
                if (values.markdownEditorDraft === null) {
                    actions.setMarkdownEditorDraft(values.markdownEditorMarkdown)
                }
                actions.setAutosavePaused(true)
                return
            }

            const bufferedMarkdown = values.markdownEditorBuffer
            actions.setMarkdownEditorBuffer(null)
            if (bufferedMarkdown !== null && bufferedMarkdown !== values.markdownEditorMarkdown) {
                actions.setLocalContent(buildMarkdownNotebookContent(bufferedMarkdown, values.markdownEditorNodeId))
            }
            actions.setMarkdownEditorDraft(null)
            actions.setAutosavePaused(false)
        },

        applyNotebookArtifactMarkdown: ({ content, mode }) => {
            const artifactMarkdown = notebookArtifactContentToMarkdown(content)
            if (!artifactMarkdown.trim()) {
                return
            }

            const currentMarkdown = values.markdownEditorValue
            const nextMarkdown =
                mode === 'insert-after-response'
                    ? [currentMarkdown, artifactMarkdown].filter((block) => block.trim()).join('\n\n')
                    : artifactMarkdown
            if (nextMarkdown === currentMarkdown) {
                return
            }

            actions.setMarkdownEditorBuffer(null)
            actions.setMarkdownEditorDraft(null)
            actions.setAutosavePaused(false)
            actions.setLocalContent(buildMarkdownNotebookContent(nextMarkdown, values.markdownEditorNodeId))
        },

        saveNotebookNow: () => {
            // Autosave already saves every edit, so this only skips its debounce and repeats the
            // gates that path applies. No local content means the notebook is already saved.
            if (values.previewContent || values.autosavePaused || values.isLocalOnly) {
                return
            }

            if (!values.localContent || !values.content || values.notebookLoading) {
                return
            }

            actions.saveNotebook({ content: values.content, title: values.title })
        },

        setLocalContent: async ({ jsonContent, skipCapture }, breakpoint) => {
            if (
                values.mode !== 'canvas' &&
                !!values.notebook?.user_access_level &&
                !accessLevelSatisfied(
                    AccessControlResourceType.Notebook,
                    values.notebook.user_access_level,
                    AccessControlLevel.Editor
                )
            ) {
                actions.clearLocalContent()
                return
            }

            if (values.previewContent) {
                // We don't want to modify the content if we are viewing a preview
                return
            }

            if (values.markdownRealtimeEnabled) {
                // Debounce between keystrokes, but never let continuous typing starve the save:
                // past MARKDOWN_SYNC_MAX_DELAY of pending edits, save immediately so collaborators
                // typing in the same block converge at near-realtime cadence.
                cache.firstPendingSyncAt = cache.firstPendingSyncAt ?? Date.now()
                if (Date.now() - cache.firstPendingSyncAt >= MARKDOWN_SYNC_MAX_DELAY) {
                    await breakpoint(1)
                } else {
                    await breakpoint(MARKDOWN_SYNC_DELAY)
                }
                cache.firstPendingSyncAt = null
            } else {
                await breakpoint(SYNC_DELAY)
            }

            if (values.autosavePaused) {
                return
            }

            if (values.mode === 'canvas') {
                // TODO: We probably want this to be configurable
                cache.lastState = base64Encode(JSON.stringify(jsonContent))
                router.actions.replace(
                    router.values.currentLocation.pathname,
                    router.values.currentLocation.searchParams,
                    {
                        ...router.values.currentLocation.hashParams,
                        '🦔': cache.lastState,
                    }
                )
            }

            if (!skipCapture) {
                posthog.capture('notebook content changed', {
                    short_id: values.notebook?.short_id,
                    is_markdown: isMarkdownNotebookContent(values.content),
                })
            }

            if (!values.isLocalOnly && values.localContent && values.content && !values.notebookLoading) {
                actions.saveNotebook({
                    content: values.content,
                    title: values.title,
                })
            }
        },

        setShowHistory: async ({ showHistory }) => {
            if (!showHistory) {
                actions.clearPreviewContent()
            }
        },

        revertToPreviewContent: () => {
            // Read before clearing, since `content` falls back to the local draft once the preview is gone.
            // The historical doc is then saved through the normal markdown flow, same as any other edit.
            const content = values.content
            actions.clearPreviewContent()
            actions.setLocalContent(content)
            actions.setShowHistory(false)
        },

        saveNotebookSuccess: ({ payload }) => {
            // Clear only the saved object; newer edits get a new object. For markdown notebooks a
            // conflict resolution reload also lands here, but then the loaded server content differs
            // from the attempted content — the local draft must survive so the editor can merge and retry.
            const attemptedContent = payload?.notebook.content
            if (
                attemptedContent === values.localContent &&
                (!isMarkdownNotebookContent(attemptedContent) ||
                    objectsEqual(values.notebook?.content, attemptedContent))
            ) {
                actions.clearLocalContent()
            }
            actions.scheduleNotebookRefresh()
            if (values.showHistory) {
                activityLogLogic({ scope: ActivityScope.NOTEBOOK, id: values.shortId }).actions.fetchActivity()
            }
            actions.processPendingMarkdownStreamEvents()
        },
        saveNotebookFailure: ({ error }) => {
            // Surface hard rejections (e.g. adding a query the editor can't run to a publicly shared notebook)
            // Otherwise autosave fails silently and edits look saved when they aren't.
            // Transient/network failures keep the quiet retry behavior.
            const detail = (error as { status?: number; detail?: unknown } | null)?.detail
            if ((error as { status?: number } | null)?.status === 400 && typeof detail === 'string') {
                lemonToast.error(detail)
            }
            actions.processPendingMarkdownStreamEvents()
        },
        loadNotebookSuccess: ({ notebook }) => {
            if (
                notebook &&
                isMarkdownNotebookContent(notebook.content) &&
                values.localContent &&
                !isMarkdownNotebookContent(values.localContent)
            ) {
                actions.clearLocalContent()
            }
            actions.scheduleNotebookRefresh()
            actions.maybeLoadComments()
            actions.processPendingMarkdownStreamEvents()

            // Seed the snapshot so an opened notebook shows its links before any rerun.
            actions.setContentAtLastRun(values.content)

            // `notebook opened` is a human/browser open — capture once per mount. This listener
            // also runs on every polling refresh (scheduleNotebookRefresh above), so gate on a
            // per-instance flag; the flag resets on remount, so revisiting counts as a new open.
            if (!cache.hasCapturedOpen) {
                const openedEvent = buildNotebookOpenedEvent(values.notebook, values.user, values.isShared)
                if (openedEvent) {
                    cache.hasCapturedOpen = true
                    posthog.capture('notebook opened', openedEvent)
                }
            }
        },
        loadNotebookFailure: () => {
            actions.processPendingMarkdownStreamEvents()
        },

        // Only a successful run carries the executed document; failed and interrupted runs pass
        // null and leave the snapshot, so the links keep matching what the kernel last ran. This is
        // the document the staleness logic records too, so the two stay consistent.
        nodeRunFinished: ({ content }) => {
            if (content) {
                actions.setContentAtLastRun(content)
            }
        },

        exportJSON: () => {
            const file = new File(
                [JSON.stringify(values.content, null, 2)],
                `${slugify(values.title ?? 'untitled')}.ph-notebook.json`,
                { type: 'application/json' }
            )

            downloadFile(file)
        },
        downloadMarkdown: () => {
            const markdown = getMarkdownNotebookMarkdown(values.content)
            const file = new File([markdown], `${slugify(values.title ?? 'untitled')}.md`, { type: 'text/markdown' })

            downloadFile(file)
        },
        copyMarkdown: async () => {
            await copyToClipboard(getMarkdownNotebookMarkdown(values.content), 'markdown')
        },

        setEditingNodeEditing: ({ nodeId, editing }) => {
            if (!editing) {
                return
            }
            values.findNodeLogicById(nodeId)?.actions.selectNode(false)
        },

        scheduleNotebookRefresh: () => {
            if (values.mode !== 'notebook') {
                return
            }

            // Remove any existing refresh timeout
            cache.disposables.dispose('refreshTimeout')

            // When markdown realtime is enabled, SSE handles sync.
            if (values.markdownRealtimeEnabled) {
                return
            }

            // Add new refresh timeout
            cache.disposables.add(() => {
                const refreshTimeout = setTimeout(() => {
                    actions.loadNotebook()
                }, NOTEBOOK_REFRESH_MS)
                return () => clearTimeout(refreshTimeout)
            }, 'refreshTimeout')
        },

        // Comments
        insertComment: ({ context }) => {
            actions.openSidePanel(SidePanelTab.Discussion)

            actions.setItemContext(context, () => {})
            if (router.values.currentLocation.pathname !== urls.notebook(values.shortId)) {
                router.actions.push(urls.notebook(values.shortId))
            }
        },
        selectComment: ({ itemContextId }) => {
            const commentId = values.comments?.find((x) => x.item_context?.id === itemContextId)?.id

            actions.openSidePanel(SidePanelTab.Discussion, commentId)

            if (router.values.currentLocation.pathname !== urls.notebook(values.shortId)) {
                router.actions.push(urls.notebook(values.shortId))
            }
        },
    })),

    subscriptions(({ actions, props }) => ({
        notebook: (notebook?: NotebookType) => {
            if (notebook && canRetainNotebook(props)) {
                retainedNotebooks.set(props.shortId, notebook)
            }
            // Keep the list logic up to date with any changes
            if (notebook && notebook.short_id !== SCRATCHPAD_NOTEBOOK.short_id) {
                actions.receiveNotebookUpdate(notebook)
            }
            // If the notebook ever changes, we want to reset the scheduled refresh
            actions.scheduleNotebookRefresh()
        },
        markdownRealtimeEnabled: (enabled: boolean) => {
            if (enabled) {
                actions.connectMarkdownUpdateStream()
            } else {
                actions.disconnectMarkdownUpdateStream()
            }
            actions.scheduleNotebookRefresh()
        },
    })),

    urlToAction(({ values, actions, cache }) => ({
        '*': (_, _search, hashParams) => {
            if (values.mode === 'canvas' && hashParams?.['🦔']) {
                if (cache.lastState === hashParams['🦔']) {
                    return
                }

                actions.setLocalContent(JSON.parse(base64Decode(hashParams['🦔'])))
            }
        },
    })),

    beforeUnload((logic) => ({
        enabled: (newLocation?: CombinedLocation) =>
            shouldWarnBeforeLeavingNotebook({
                isLocalOnly: logic.values.isLocalOnly,
                isEditable: logic.values.isEditable,
                syncStatus: logic.values.syncStatus,
                hasMountedEditor: logic.values.mountedEditorCount > 0,
                currentPathname: router.values.location.pathname,
                newPathname: newLocation?.pathname,
            }),
        message: 'Leave notebook?\nChanges you made may not be saved.',
    })),

    afterMount(({ props, values, actions }) => {
        drainPendingNotebookOperations(props.shortId, notebookLogic(props))
        // A retained copy renders at once, so check it against the server straight away.
        if (values.notebook && canRetainNotebook(props)) {
            actions.loadNotebook()
        }
    }),

    beforeUnmount(() => {
        const hashParams = router.values.currentLocation.hashParams
        delete hashParams['🦔']
        router.actions.replace(
            router.values.currentLocation.pathname,
            router.values.currentLocation.searchParams,
            hashParams
        )
    }),
])
