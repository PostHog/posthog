import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { router, urlToAction } from 'kea-router'

import { IconBook } from '@posthog/icons'

import api from 'lib/api'
import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { trackedActionToUrl } from 'lib/logic/scenes/trackedActionToUrl'
import { tabUiStateLogic } from 'lib/logic/tabUiStateLogic'
import { inStorybook, uuid } from 'lib/utils/dom'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { objectsEqual } from 'lib/utils/objects'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { REPORT_AI_PANEL, SCOUT_AI_PANEL, SIDE_PANEL_PANEL_ID, type PhaiViewMode } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { isCurrentAiPromptRequest } from '~/layout/ai/aiPromptRequest'
import { runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { productUrls } from '~/products'
import { AgentMode, RootAssistantMessage } from '~/queries/schema/schema-assistant-messages'
import {
    Breadcrumb,
    Conversation,
    ConversationDetail,
    ConversationStatus,
    RecordingUniversalFilters,
    SidePanelTab,
} from '~/types'

import { type ComposerSeed, composerSeedLogic, taskLogic } from 'products/posthog_ai/frontend/api/logics'

import type { AiPromptRequest, AiPromptTarget } from '../../layout/ai/aiPromptRequest'
import { normalizeLinkPrompt } from './linkPrompt'
import type { ToolRegistration } from './max-constants'
import { PENDING_AI_PROMPT_KEY } from './max-storage-keys'
import { maxContextLogic } from './maxContextLogic'
import { maxGlobalLogic } from './maxGlobalLogic'
import { MaxUIContext } from './maxTypes'
import type { TopicSuggestion } from './suggestionTopics'
import { nextTypingDelayMs } from './utils/typing'

/** Maximum age for restored prompts (5 minutes) */
const PENDING_PROMPT_MAX_AGE_MS = 5 * 60 * 1000

/** A panel that mounts within this time of the last history load reuses that result (30 seconds) */
const FRESH_CONVERSATION_HISTORY_MS = 30 * 1000

/**
 * `/ai` query param carrying a sandbox Task to bind a fresh chat to (set by inbox "Open task").
 * A URL param (rather than sessionStorage) so the binding survives opening the chat in a new tab or
 * window. The side panel — which doesn't sync the URL — receives the same binding via a direct
 * `setPendingBindTaskId` (see `maxGlobalLogic.openSidePanelMaxWithTaskBind`).
 */
export const SANDBOX_BIND_TASK_PARAM = 'bind_task'

export type MessageStatus = 'loading' | 'completed' | 'error'

export type ThreadMessage = RootAssistantMessage & {
    status: MessageStatus
}

export interface SuggestionItem {
    content: string
    requiresUserInput?: boolean
}

export interface SuggestionGroup {
    label: string
    icon: JSX.Element
    suggestions: SuggestionItem[]
    url?: string
    tooltip?: string
}

const HEADLINES = [
    'How can I help you build?',
    'What are you curious about?',
    'How can I help you understand users?',
    'What do you want to know today?',
]

interface ParsedCommand {
    mode?: AgentMode | null
    autoRun: boolean
    question: string
}

export function parseCommandString(options: string): ParsedCommand {
    let remaining = options

    // Check for mode parameter (format: mode=<value>:rest), remove it if present
    if (remaining.startsWith('mode=')) {
        const colonIndex = remaining.indexOf(':', 5) // After "mode="
        remaining = colonIndex === -1 ? '' : remaining.slice(colonIndex + 1)
    }

    // Handle auto-run prefix
    const autoRun = remaining.startsWith('!')
    if (autoRun) {
        remaining = remaining.slice(1)
    }

    return {
        autoRun,
        question: normalizeLinkPrompt(remaining),
    }
}

function handleCommandString(options: string, actions: maxLogicType['actions']): void {
    if (options === REPORT_AI_PANEL || options === SCOUT_AI_PANEL) {
        return
    }
    const parsed = parseCommandString(options)

    // Note: The mode parameter is handled directly by maxThreadLogic in its afterMount
    // to ensure the correct logic instance sets its own mode

    actions.setAutoRun(false)

    if (parsed.question !== '') {
        actions.setQuestion(parsed.question)
    }
}

const CHAT_TITLE_NEW = 'New chat'
const CHAT_TITLE_HISTORY = 'Chat history'

// Fallback panelId for the bare /ai scene, which has no tab id and no side panel chrome.
export const SCENE_PANEL_ID = 'scene'

export interface MaxLogicProps {
    panelId?: string
    initialFrontendConversationId?: string
    syncUrl?: boolean
    onAcceptSessionFilters?: (filters: RecordingUniversalFilters) => void
}

function shouldSyncMaxUrl(props: MaxLogicProps): boolean {
    return props.syncUrl !== false && props.panelId !== SIDE_PANEL_PANEL_ID
}

// Only real scene tabs carry per-tab drafts and tab badges. Embedded panels, the side panel, and bare scene don't.
function sceneTabId(panelId?: string, syncUrl?: boolean): string | null {
    return syncUrl !== false && panelId && panelId !== SIDE_PANEL_PANEL_ID ? panelId : null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface maxLogicValues {
    pendingPrompts: Record<AiPromptTarget, AiPromptRequest | null> // aiPromptLogic
    conversationHistory: ConversationDetail[] // maxGlobalLogic
    conversationHistoryLoadedAt: number | null // maxGlobalLogic
    conversationHistoryLoading: boolean // maxGlobalLogic
    dataProcessingAccepted: boolean // maxGlobalLogic
    dataProcessingApprovalDisabledReason: string | null // maxGlobalLogic
    effectivePhaiView: PhaiViewMode // maxGlobalLogic
    toolSuggestions: string[] // maxGlobalLogic
    tools: ToolRegistration[] // maxGlobalLogic
    searchParams: Record<string, any> // router
    chatDraftFor: (tabId: string | undefined) => string // tabUiStateLogic
    activeStreamingThreads: number
    activeSuggestionGroup: SuggestionGroup | null
    autoRun: boolean
    backButtonDisabled: boolean
    backToScreen: 'history' | null
    breadcrumbs: Breadcrumb[]
    chatTitle: string | null
    conversation: ConversationDetail | null
    conversationHistoryVisible: boolean
    conversationId: string | null
    conversationLoading: boolean
    fillInHint: string | null
    focusCounter: number
    frontendConversationId: string
    headline: string | undefined
    inAppPromptMode: {
        mode: AgentMode | null
    } | null
    linkPromptMode: string | null
    messagesLoading: boolean
    onAcceptSessionFilters: ((filters: RecordingUniversalFilters) => void) | null
    panelId: any
    pendingBindTaskId: string | null
    question: string
    threadLogicKey: string
    threadLogicProps: {
        conversation: ConversationDetail | null
        conversationId: string
        panelId: any
    }
    threadVisible: boolean
    toolDescriptions: (string | undefined)[]
    toolHeadlines: (string | undefined)[]
    typingSuggestion: string | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface maxLogicActions {
    consumePrompt: (
        target: AiPromptTarget,
        id: string
    ) => {
        id: string
        target: AiPromptTarget
    } // aiPromptLogic
    seedNewChat: (seed: ComposerSeed) => {
        seed: ComposerSeed
    } // composerSeedLogic
    resetContext: () => {
        value: true
    } // maxContextLogic
    restoreContext: (context: Partial<MaxUIContext>) => {
        context: Partial<MaxUIContext>
    } // maxContextLogic
    deleteConversation: (id: string) => {
        id: string
    } // maxGlobalLogic
    loadConversationHistory: (
        _?:
            | {
                  doNotUpdateCurrentThread?: boolean
              }
            | undefined
    ) => {
        doNotUpdateCurrentThread?: boolean
    } // maxGlobalLogic
    loadConversationHistorySuccess: (
        conversationHistory: ConversationDetail[],
        payload?:
            | {
                  doNotUpdateCurrentThread?: boolean
              }
            | undefined
    ) => {
        conversationHistory: ConversationDetail[]
        payload?: {
            doNotUpdateCurrentThread?: boolean
        }
    } // maxGlobalLogic
    prependOrReplaceConversation: (conversation: Conversation | ConversationDetail) => {
        conversation: Conversation | ConversationDetail
    } // maxGlobalLogic
    setChatDraftForTab: (
        tabId: string | undefined,
        draft: string
    ) => {
        draft: string
        tabId: string
    } // tabUiStateLogic
    applyInAppPrompt: () => {
        value: true
    }
    askMax: (
        prompt: string | null,
        addToThread?: boolean,
        uiContext?: Partial<MaxUIContext>,
        agentMode?: AgentMode | null
    ) => {
        addToThread: boolean
        agentMode: AgentMode | null | undefined
        prompt: string | null
        uiContext: Partial<MaxUIContext> | undefined
    }
    attachFilesToNewChat: (
        files: File[],
        prompt: string
    ) => {
        files: File[]
        prompt: string
    }
    cancelSuggestionTyping: () => {
        value: true
    }
    decrActiveStreamingThreads: () => {
        value: true
    }
    focusInput: () => {
        value: true
    }
    goBack: () => {
        value: true
    }
    incrActiveStreamingThreads: () => {
        value: true
    }
    loadThread: (conversation: ConversationDetail) => {
        conversation: ConversationDetail
    }
    openConversation: (conversationId: string) => {
        conversationId: string
    }
    pollConversation: (
        conversationId: string,
        currentRecursionDepth?: number,
        leadingTimeout?: number
    ) => {
        conversationId: string
        currentRecursionDepth: number
        leadingTimeout: number
    }
    runSuggestion: (suggestion: TopicSuggestion) => {
        suggestion: TopicSuggestion
    }
    scrollThreadToBottom: (behavior?: 'instant' | 'smooth') => {
        behavior: 'instant' | 'smooth' | undefined
    }
    setActiveGroup: (group: SuggestionGroup | null) => {
        group: SuggestionGroup | null
    }
    setAutoRun: (autoRun: boolean) => {
        autoRun: boolean
    }
    setBackScreen: (screen: 'history') => {
        screen: 'history'
    }
    setConversationId: (conversationId: string) => {
        conversationId: string
    }
    setFillInHint: (hint: string | null) => {
        hint: string | null
    }
    setInAppPromptMode: (mode: AgentMode | null | undefined) => {
        mode: AgentMode | null | undefined
    }
    setLinkPromptMode: (mode: string | null) => {
        mode: string | null
    }
    setPendingBindTaskId: (taskId: string | null) => {
        taskId: string | null
    }
    setQuestion: (question: string) => {
        question: string
    }
    setTypingSuggestion: (content: string | null) => {
        content: string | null
    }
    startNewConversation: () => {
        value: true
    }
    toggleConversationHistory: (visible?: boolean) => {
        visible: boolean | undefined
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface maxLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        panelId: (arg: any) => any
        onAcceptSessionFilters: (
            arg: ((filters: RecordingUniversalFilters) => void) | null
        ) => ((filters: RecordingUniversalFilters) => void) | null
        conversation: (
            conversationHistory: ConversationDetail[],
            conversationId: string | null
        ) => ConversationDetail | null
        toolHeadlines: (tools: ToolRegistration[]) => (string | undefined)[]
        toolDescriptions: (tools: ToolRegistration[]) => (string | undefined)[]
        headline: (
            conversation: ConversationDetail | null,
            toolHeadlines: (string | undefined)[],
            frontendConversationId: string
        ) => string | undefined
        conversationLoading: (
            conversationHistory: ConversationDetail[],
            conversationHistoryLoading: boolean,
            conversationId: string | null,
            conversation: ConversationDetail | null
        ) => boolean
        messagesLoading: (conversation: ConversationDetail | null, conversationId: string | null) => boolean
        threadVisible: (conversationId: string | null) => boolean
        backButtonDisabled: (threadVisible: boolean, conversationHistoryVisible: boolean) => boolean
        chatTitle: (
            conversationId: string | null,
            conversation: ConversationDetail | null,
            conversationHistoryVisible: boolean
        ) => string | null
        threadLogicKey: (conversationId: string | null, frontendConversationId: string) => string
        threadLogicProps: (
            panelId: any,
            conversation: ConversationDetail | null,
            threadLogicKey: string
        ) => {
            conversation: ConversationDetail | null
            conversationId: string
            panelId: any
        }
        breadcrumbs: (
            conversationId: string | null,
            chatTitle: string | null,
            conversationHistoryVisible: boolean,
            searchParams: Record<string, any>,
            activeStreamingThreads: number,
            arg: string | null
        ) => Breadcrumb[]
    }
}

export type maxLogicType = MakeLogicType<maxLogicValues, maxLogicActions, MaxLogicProps, maxLogicMeta>

export const maxLogic = kea<maxLogicType>([
    props({} as MaxLogicProps),
    key((props) => props.panelId || SCENE_PANEL_ID),
    path((key) => ['scenes', 'max', 'maxLogic', key]),

    connect((props: MaxLogicProps) => ({
        values: [
            aiPromptLogic,
            ['pendingPrompts'],
            router,
            ['searchParams'],
            maxGlobalLogic,
            [
                'dataProcessingAccepted',
                'dataProcessingApprovalDisabledReason',
                'tools',
                'toolSuggestions',
                'conversationHistory',
                'conversationHistoryLoading',
                'conversationHistoryLoadedAt',
                'effectivePhaiView',
            ],
            tabUiStateLogic,
            ['chatDraftFor'],
        ],
        actions: [
            aiPromptLogic,
            ['consumePrompt'],
            composerSeedLogic({ panelId: props.panelId === SIDE_PANEL_PANEL_ID ? 'max-side-panel' : undefined }),
            ['setSeed as seedNewChat'],
            maxContextLogic,
            ['resetContext', 'restoreContext'],
            maxGlobalLogic,
            [
                'loadConversationHistory',
                'prependOrReplaceConversation',
                'loadConversationHistorySuccess',
                'deleteConversation',
            ],
            tabUiStateLogic,
            ['setChatDraftForTab'],
        ],
    })),

    actions({
        applyInAppPrompt: true,
        setInAppPromptMode: (mode: AgentMode | null | undefined) => ({ mode }),
        attachFilesToNewChat: (files: File[], prompt: string) => ({ files, prompt }),
        setQuestion: (question: string) => ({ question }), // update the form input
        runSuggestion: (suggestion: TopicSuggestion) => ({ suggestion }),
        cancelSuggestionTyping: true,
        setTypingSuggestion: (content: string | null) => ({ content }),
        askMax: (
            prompt: string | null,
            addToThread: boolean = true,
            uiContext?: Partial<MaxUIContext>,
            agentMode?: AgentMode | null
        ): {
            prompt: string | null
            addToThread: boolean
            uiContext: Partial<MaxUIContext> | undefined
            agentMode: AgentMode | null | undefined
        } => ({
            prompt,
            addToThread,
            uiContext,
            agentMode,
        }), // used by maxThreadLogic to start a conversation
        scrollThreadToBottom: (behavior?: 'instant' | 'smooth') => ({ behavior }),
        openConversation: (conversationId: string) => ({ conversationId }),
        setConversationId: (conversationId: string) => ({ conversationId }),
        startNewConversation: true,
        toggleConversationHistory: (visible?: boolean) => ({ visible }),
        loadThread: (conversation: ConversationDetail) => ({ conversation }),
        pollConversation: (
            conversationId: string,
            currentRecursionDepth: number = 0,
            leadingTimeout: number = 2500
        ) => ({
            conversationId,
            currentRecursionDepth,
            leadingTimeout,
        }),
        goBack: true,
        setBackScreen: (screen: 'history') => ({ screen }),
        focusInput: true,
        setActiveGroup: (group: SuggestionGroup | null) => ({ group }),
        // Postfix hint shown after a fill-in capability suggestion's typed-in prefix.
        setFillInHint: (hint: string | null) => ({ hint }),
        incrActiveStreamingThreads: true,
        decrActiveStreamingThreads: true,
        setAutoRun: (autoRun: boolean) => ({ autoRun }),
        setPendingBindTaskId: (taskId: string | null) => ({ taskId }),
        setLinkPromptMode: (mode: string | null) => ({ mode }),
    }),

    reducers(({ props }) => ({
        inAppPromptMode: [
            null as { mode: AgentMode | null } | null,
            {
                setInAppPromptMode: (_, { mode }) => (mode === undefined ? null : { mode }),
                startNewConversation: () => null,
                openConversation: () => null,
            },
        ],
        linkPromptMode: [
            null as string | null,
            {
                setLinkPromptMode: (_, { mode }) => mode,
                startNewConversation: () => null,
                openConversation: () => null,
            },
        ],
        activeStreamingThreads: [
            0,
            {
                incrActiveStreamingThreads: (state) => state + 1,
                decrActiveStreamingThreads: (state) => Math.max(state - 1, 0),
            },
        ],

        question: [
            '',
            {
                setQuestion: (_, { question }) => question,
                startNewConversation: () => '',
            },
        ],

        conversationId: [
            null as string | null,
            {
                setConversationId: (_, { conversationId }) => conversationId,
                startNewConversation: () => null,
                toggleConversationHistory: (state, { visible }) => (visible ? null : state),
            },
        ],

        // A pending Task to bind a new sandbox conversation to (set by inbox "Open task"). Consumed by
        // maxThreadLogic on the first message, which sends it as `task_id` so the open resumes that
        // Task's run. Cleared once consumed, or when an explicit new chat starts without a bind.
        pendingBindTaskId: [
            null as string | null,
            {
                setPendingBindTaskId: (_, { taskId }) => taskId,
                startNewConversation: () => null,
            },
        ],

        // The frontend-generated UUID for new conversations
        frontendConversationId: [
            (props.initialFrontendConversationId ?? uuid()) as string,
            {
                startNewConversation: () => uuid(),
            },
        ],

        conversationHistoryVisible: [
            false,
            {
                toggleConversationHistory: (state, { visible }) => visible ?? !state,
                startNewConversation: () => false,
                setConversationId: () => false,
            },
        ],

        backToScreen: [
            null as 'history' | null,
            {
                setBackScreen: (_, { screen }) => screen,
                startNewConversation: () => null,
            },
        ],

        /**
         * When the focus counter updates, the input component will rerender and refocus the input.
         */
        focusCounter: [0, { focusInput: (state) => state + 1 }],

        activeSuggestionGroup: [
            null as SuggestionGroup | null,
            {
                setActiveGroup: (_, { group }) => group,
                setQuestion: (state, { question }) => (question === '' ? null : state),
            },
        ],

        fillInHint: [
            null as string | null,
            {
                setFillInHint: (_, { hint }) => hint,
                startNewConversation: () => null,
            },
        ],

        /**
         * Whole text of the suggestion the typewriter is writing in, so a send that lands mid-animation
         * carries all of it instead of the prefix on screen. Null for a fill-in suggestion, which is a
         * prefix the user is meant to complete themselves.
         */
        typingSuggestion: [
            null as string | null,
            {
                setTypingSuggestion: (_, { content }) => content,
                startNewConversation: () => null,
            },
        ],

        autoRun: [false as boolean, { setAutoRun: (_, { autoRun }) => autoRun, startNewConversation: () => false }],
    })),

    selectors({
        panelId: [() => [(_, props) => props?.panelId || ''], (panelId) => panelId],
        onAcceptSessionFilters: [
            () => [
                (_, props) =>
                    (props?.onAcceptSessionFilters ?? null) as ((filters: RecordingUniversalFilters) => void) | null,
            ],
            (cb: ((filters: RecordingUniversalFilters) => void) | null) => cb,
        ],
        conversation: [
            (s) => [s.conversationHistory, s.conversationId],
            (conversationHistory: ConversationDetail[], conversationId: string | null) => {
                if (conversationId) {
                    return conversationHistory.find((c) => c.id === conversationId) ?? null
                }
                return null
            },
        ],

        toolHeadlines: [
            (s) => [s.tools],
            (tools: import('./max-constants').ToolRegistration[]) =>
                tools.map((tool) => tool.introOverride?.headline).filter(Boolean),
        ],

        toolDescriptions: [
            (s) => [s.tools],
            (tools: import('./max-constants').ToolRegistration[]) =>
                tools.map((tool) => tool.introOverride?.description).filter(Boolean),
        ],

        headline: [
            (s) => [s.conversation, s.toolHeadlines, s.frontendConversationId],
            (
                conversation: ConversationDetail | null,
                toolHeadlines: (string | undefined)[],
                frontendConversationId: string
            ) => {
                if (inStorybook()) {
                    return HEADLINES[0] // Preventing UI snapshots from being different every time
                }

                return toolHeadlines.length > 0
                    ? toolHeadlines[0]
                    : HEADLINES[
                          parseInt((conversation?.id || frontendConversationId).split('-').at(-1) as string, 16) %
                              HEADLINES.length
                      ]
            },
            // It's important we use a deep equality check for outputs, because we want to avoid needless re-renders
            { resultEqualityCheck: objectsEqual },
        ],

        conversationLoading: [
            (s) => [s.conversationHistory, s.conversationHistoryLoading, s.conversationId, s.conversation],
            (
                conversationHistory: ConversationDetail[],
                conversationHistoryLoading: boolean,
                conversationId: string | null,
                conversation: ConversationDetail | null
            ) => {
                return !conversationHistory.length && conversationHistoryLoading && !!conversationId && !conversation
            },
        ],

        messagesLoading: [
            (s) => [s.conversation, s.conversationId],
            (conversation: ConversationDetail | null, conversationId: string | null) => {
                return !!conversationId && !!conversation && conversation.messages === undefined
            },
        ],

        threadVisible: [(s) => [s.conversationId], (conversationId: string | null) => !!conversationId],

        backButtonDisabled: [
            (s) => [s.threadVisible, s.conversationHistoryVisible],
            (threadVisible: boolean, conversationHistoryVisible: boolean) => {
                return !threadVisible && !conversationHistoryVisible
            },
        ],

        chatTitle: [
            (s) => [s.conversationId, s.conversation, s.conversationHistoryVisible],
            (
                conversationId: string | null,
                conversation: ConversationDetail | null,
                conversationHistoryVisible: boolean
            ) => {
                if (conversationHistoryVisible) {
                    return CHAT_TITLE_HISTORY
                }

                // Existing conversation or the first generation is in progress
                if (conversationId || conversation) {
                    return conversation?.title ?? CHAT_TITLE_NEW
                }

                return null
            },
        ],

        threadLogicKey: [
            (s) => [s.conversationId, s.frontendConversationId],
            (conversationId: string | null, frontendConversationId: string) => {
                if (conversationId) {
                    return conversationId
                }
                return frontendConversationId
            },
        ],

        threadLogicProps: [
            (s) => [s.panelId, s.conversation, s.threadLogicKey],
            (panelId, conversation: ConversationDetail | null, threadLogicKey: string) => ({
                panelId,
                conversationId: threadLogicKey,
                conversation,
            }),
        ],

        breadcrumbs: [
            (s) => [
                s.conversationId,
                s.chatTitle,
                s.conversationHistoryVisible,
                s.searchParams,
                s.activeStreamingThreads,
                (state): string | null => {
                    const taskId = s.searchParams(state).task
                    return typeof taskId === 'string'
                        ? taskLogic.findMounted({ taskId })?.selectors.task(state)?.title || null
                        : null
                },
            ],
            (
                conversationId: string | null,
                chatTitle: string | null,
                conversationHistoryVisible: boolean,
                searchParams: Record<string, any>,
                activeStreamingThreads: number,
                taskTitle: string | null
            ): Breadcrumb[] => {
                const isStreaming = activeStreamingThreads > 0
                const historyVisible = conversationHistoryVisible && !taskTitle
                const hasConversationBreadcrumb = !historyVisible && (conversationId || taskTitle)
                return [
                    {
                        key: Scene.Max,
                        name: hasConversationBreadcrumb ? 'AI' : CHAT_TITLE_NEW,
                        path: urls.ai(),
                        iconType: 'chat',
                    },
                    ...(historyVisible || searchParams.from === 'history'
                        ? [
                              {
                                  key: Scene.Max,
                                  name: CHAT_TITLE_HISTORY,
                                  path: urls.aiHistory(),
                                  iconType: 'chat' as const,
                              },
                          ]
                        : []),
                    ...(hasConversationBreadcrumb
                        ? [
                              {
                                  key: Scene.Max,
                                  name: taskTitle || chatTitle || 'Chat',
                                  path: taskTitle
                                      ? urls.aiTask(searchParams.task)
                                      : urls.ai(conversationId ?? undefined),
                                  iconType: isStreaming ? ('loading' as const) : ('chat' as const),
                              },
                          ]
                        : []),
                ]
            },
        ],
    }),

    listeners(({ actions, values, props, cache }) => ({
        [aiPromptLogic.actionTypes.requestPrompt]: () => {
            if (props.panelId === SIDE_PANEL_PANEL_ID) {
                actions.applyInAppPrompt()
            }
        },
        applyInAppPrompt: () => {
            const target = props.panelId === SIDE_PANEL_PANEL_ID ? 'sidepanel' : 'scene'
            const request = values.pendingPrompts[target]
            if (!request || values.effectivePhaiView === 'new') {
                return
            }
            if (target === 'scene' && removeProjectIdIfPresent(router.values.location.pathname) !== urls.ai()) {
                return
            }
            actions.consumePrompt(target, request.id)
            if (!isCurrentAiPromptRequest(request)) {
                return
            }
            actions.startNewConversation()
            if (request.uiContext) {
                actions.restoreContext(request.uiContext)
            }
            actions.setInAppPromptMode(request.mode)
            actions.setQuestion(request.prompt)
            actions.setAutoRun(request.autoSubmit && values.dataProcessingAccepted)
            aiPromptLogic.actions.acknowledgePrompt(request.id)
        },
        attachFilesToNewChat: ({ files, prompt }) => {
            if (!files.length || values.threadVisible || !maxGlobalLogic.values.isPhaiSandboxFlagOn) {
                return
            }
            const panelId = props.panelId === SIDE_PANEL_PANEL_ID ? 'max-side-panel' : undefined
            const panel = runnerPanelLogic.findMounted({ panelId })
            panel?.actions.clearActiveCreation()
            panel?.actions.setHistoryExpanded(false)
            const context = maxContextLogic.values.compiledContext
            actions.seedNewChat({
                prompt,
                files,
                autoSubmit: false,
                contextItems: context
                    ? [{ type: 'text', label: 'Chat context', value: JSON.stringify(context) }]
                    : undefined,
            })
            maxGlobalLogic.actions.setPhaiViewMode('new')
            if (!panelId) {
                router.actions.push(urls.ai())
            }
        },
        setQuestion: ({ question }) => {
            // A question that isn't what the typewriter just wrote means the user typed over the
            // suggestion or sent it: their input wins, so stop the animation and its pending send.
            if (cache.suggestionTypingText != null && question !== cache.suggestionTypingText) {
                actions.cancelSuggestionTyping()
            }
            // Side panel Max stays mounted across the whole app, so its question reducer
            // already survives navigation — and there's no removeTab cleanup for it,
            // which would turn the persisted draft into a memory leak.
            const tabId = sceneTabId(props.panelId, props.syncUrl)
            if (tabId) {
                actions.setChatDraftForTab(tabId, question)
            }
        },
        runSuggestion: ({ suggestion }) => {
            const { content, requiresUserInput, hint } = suggestion
            // A fill-in suggestion types in a prefix for the user to complete, so it never becomes a
            // pending send. Anything else does, and holding the whole text here is what lets a send
            // mid-animation carry the full suggestion rather than the prefix on screen.
            actions.setTypingSuggestion(requiresUserInput ? null : content)
            // Re-adding under the same key cancels a still-running animation when the user clicks
            // another suggestion.
            cache.disposables.add(() => {
                let timer: ReturnType<typeof setTimeout> | undefined
                const type = (text: string): void => {
                    // Record what the animation wrote before dispatching, so the setQuestion
                    // listener can tell an animation tick from the user typing over it
                    cache.suggestionTypingText = text
                    actions.setQuestion(text)
                }
                const finish = (): void => {
                    if (requiresUserInput) {
                        type(`${content} `)
                        actions.setFillInHint(hint ?? 'the details')
                        actions.focusInput()
                    } else {
                        actions.askMax(content)
                    }
                    actions.cancelSuggestionTyping()
                }
                const typeTo = (i: number): void => {
                    type(content.slice(0, i))
                    timer =
                        i >= content.length
                            ? setTimeout(finish, 250)
                            : setTimeout(() => typeTo(i + 1), nextTypingDelayMs(content[i - 1] ?? '', content[i]))
                }
                typeTo(1)
                return () => {
                    cache.suggestionTypingText = null
                    if (timer) {
                        clearTimeout(timer)
                    }
                }
            }, 'suggestionTyping')
        },
        cancelSuggestionTyping: () => {
            cache.disposables.dispose('suggestionTyping')
            if (values.typingSuggestion !== null) {
                actions.setTypingSuggestion(null)
            }
        },
        // Listen for when the side panel state changes and check for initial prompt
        [sidePanelStateLogic.actionTypes.openSidePanel]: ({ tab, options }) => {
            if (tab === SidePanelTab.Max && options && typeof options === 'string') {
                handleCommandString(options, actions)
            }
        },
        scrollThreadToBottom: ({ behavior }) => {
            requestAnimationFrame(() => {
                // On next frame so that the message has been rendered
                const threadEl = document.getElementsByClassName('@container/thread')[0]
                const scrollableEl = getScrollableContainer(threadEl)
                if (scrollableEl) {
                    scrollableEl.scrollTo({
                        top: threadEl.scrollHeight,
                        behavior: (behavior ?? 'smooth') as ScrollBehavior,
                    })
                }
            })
        },

        loadConversationHistorySuccess: ({ payload }) => {
            // Don't update the thread if:
            // - the current chat is not a chat with ID
            // - the current chat is a temp chat
            // - we have explicitly marked we're in an autorun conversation
            if (!values.conversationId || values.autoRun || payload?.doNotUpdateCurrentThread) {
                return
            }

            const conversation = values.conversation

            // If the user has opened a conversation from a direct link, we verify that the conversation exists
            // after the history has been loaded.
            if (conversation) {
                actions.scrollThreadToBottom('instant')
            } else {
                // If the conversation is not found, retrieve once the conversation status and reset if 404.
                actions.pollConversation(values.conversationId, 0, 0)
            }
        },

        /**
         * Polls the conversation status until it's idle or reaches a max recursion depth.
         */
        pollConversation: async ({ conversationId, currentRecursionDepth, leadingTimeout }, breakpoint) => {
            if (currentRecursionDepth > 10) {
                return
            }

            if (leadingTimeout) {
                await breakpoint(leadingTimeout)
            }

            let conversation: ConversationDetail | null = null

            try {
                conversation = await api.conversations.get(conversationId)
            } catch (err: any) {
                if (err.status === 404) {
                    // If conversation is not found, do nothing. In the normal case a NotFound will be shown.
                    // There's also a not-quite-normal case of a race condition: when loadConversationHistory succeeds WHILE
                    // a message is being generated (e.g. because user messaged Max before initial load of conversations completed).
                    // In this case, we especially want to do nothing, so that the normal course of generation isn't interrupted.
                    return
                }

                lemonToast.error(err?.data?.detail || 'Failed to load the chat.')
            }

            if (conversation && conversation.status === ConversationStatus.Idle) {
                actions.prependOrReplaceConversation(conversation)
                actions.scrollThreadToBottom('instant')
            } else {
                actions.pollConversation(conversationId, currentRecursionDepth + 1)
            }
        },

        toggleConversationHistory: () => {
            if (values.conversationHistoryVisible) {
                const threadEl = document.getElementsByClassName('@container/thread')[0]
                const scrollableEl = getScrollableContainer(threadEl)
                if (scrollableEl) {
                    scrollableEl.scrollTo({
                        top: 0,
                        behavior: 'instant' as ScrollBehavior,
                    })
                }
            } else {
                actions.scrollThreadToBottom('instant')
            }
        },

        openConversation({ conversationId }) {
            actions.setConversationId(conversationId)

            const conversation = values.conversationHistory.find((c) => c.id === conversationId)

            if (conversation) {
                actions.scrollThreadToBottom('instant')
            } else if (!values.conversationHistoryLoading) {
                actions.pollConversation(conversationId, 0, 200)
            }

            if (values.conversationHistoryVisible) {
                actions.toggleConversationHistory(false)
                actions.setBackScreen('history')
            }
        },

        goBack: () => {
            if (values.backToScreen === 'history' && !values.conversationHistoryVisible) {
                actions.toggleConversationHistory(true)
            } else {
                actions.startNewConversation()
            }
        },

        startNewConversation: () => {
            actions.resetContext()
            actions.focusInput()
            const tabId = sceneTabId(props.panelId, props.syncUrl)
            if (tabId) {
                actions.setChatDraftForTab(tabId, '')
            }
        },
    })),

    afterMount(({ actions, values, props }) => {
        if (props.panelId === SIDE_PANEL_PANEL_ID) {
            actions.applyInAppPrompt()
        }
        // Restore per-tab chat draft (typed but unsent input that should survive scene unmount).
        // Side panel Max is excluded — it stays mounted globally, doesn't go through removeTab cleanup.
        const tabId = sceneTabId(props.panelId, props.syncUrl)
        if (!values.question && tabId) {
            const draft = values.chatDraftFor(tabId)
            if (draft) {
                actions.setQuestion(draft)
            }
        }

        // Restore pending prompt from sessionStorage (e.g., after OAuth redirect during consent flow)
        if (!values.question) {
            try {
                const stored = sessionStorage.getItem(PENDING_AI_PROMPT_KEY)
                if (stored) {
                    const { prompt, timestamp } = JSON.parse(stored)
                    const isRecent = Date.now() - timestamp < PENDING_PROMPT_MAX_AGE_MS
                    if (isRecent && prompt) {
                        actions.setQuestion(prompt)
                    }
                    sessionStorage.removeItem(PENDING_AI_PROMPT_KEY)
                }
            } catch {
                // sessionStorage might be unavailable or data malformed
            }
        }

        // If there is a prefill question from side panel state (from opening PostHog AI within the app), use it
        if (
            !values.question &&
            sidePanelStateLogic.isMounted() &&
            sidePanelStateLogic.values.selectedTab === SidePanelTab.Max &&
            sidePanelStateLogic.values.selectedTabOptions &&
            typeof sidePanelStateLogic.values.selectedTabOptions === 'string'
        ) {
            handleCommandString(sidePanelStateLogic.values.selectedTabOptions, actions)
        }

        // The global logic loads history for the navigation at boot. Reuse that request, or its fresh result.
        const historyIsFresh =
            values.conversationHistoryLoadedAt !== null &&
            Date.now() - values.conversationHistoryLoadedAt < FRESH_CONVERSATION_HISTORY_MS
        if (!values.conversationHistoryLoading && !historyIsFresh) {
            actions.loadConversationHistory()
        }
    }),

    urlToAction(({ actions, values }) => ({
        [urls.aiHistory()]: () => {
            if (!values.conversationHistoryVisible) {
                actions.toggleConversationHistory()
            }
        },
        [urls.ai()]: (_, search) => {
            if (search.task) {
                return
            }
            if (search.ask && !search.chat && !values.question) {
                // Clear any existing conversation so the tab title updates
                if (values.conversationId && values.activeStreamingThreads === 0) {
                    actions.startNewConversation()
                }

                actions.setLinkPromptMode(typeof search.mode === 'string' ? search.mode : null)
                actions.setQuestion(normalizeLinkPrompt(String(search.ask)))
                return
            }

            if (!search.chat && values.conversationId) {
                actions.startNewConversation()
            } else if (search.chat && search.chat !== values.conversationId) {
                actions.openConversation(search.chat)
            } else if (values.conversationHistoryVisible) {
                actions.toggleConversationHistory()
            }

            // A fresh chat (no `chat` param) may carry a task to bind via the URL (inbox "Open task").
            // Read it after the `startNewConversation` above (which clears it) so it survives, and the
            // first message resumes that task's run. The param naturally drops once `setConversationId`
            // rewrites the URL to `?chat=<id>` after the first message.
            const bindTaskId = search[SANDBOX_BIND_TASK_PARAM]
            if (!search.chat && bindTaskId) {
                actions.setPendingBindTaskId(String(bindTaskId))
            }
        },
    })),

    trackedActionToUrl(({ values, props }) => {
        // Embedded chats and the side panel float over another scene, so they must never rewrite the
        // route. Only the scene instance, which owns /ai, syncs Max state into the URL.
        if (!shouldSyncMaxUrl(props)) {
            return {}
        }
        return {
            toggleConversationHistory: () => {
                if (values.conversationHistoryVisible) {
                    return [urls.aiHistory(), {}, router.values.location.hash]
                } else if (values.conversationId) {
                    return [urls.ai(values.conversationId), {}, router.values.location.hash]
                }
                return [urls.ai(), {}, router.values.location.hash]
            },
            startNewConversation: () => {
                // A task open at `/ai?task=` keeps its previous chat in this logic, because the
                // `urlToAction` handler above skips the cleanup while a task is selected. Deleting
                // that chat then releases it here without the user navigating, so a bare `/ai`
                // would drop the task parameter and close the task they are reading.
                if (
                    removeProjectIdIfPresent(router.values.location.pathname) === urls.ai() &&
                    router.values.searchParams.task
                ) {
                    return undefined
                }
                return [urls.ai(), {}, router.values.location.hash]
            },
            openConversation: ({ conversationId }) => {
                return [urls.ai(conversationId), {}, router.values.location.hash]
            },
            setConversationId: ({ conversationId }) => {
                // Only set the URL parameter if this is a new conversation (using frontendConversationId)
                if (conversationId && conversationId === values.frontendConversationId) {
                    return [urls.ai(conversationId), {}, router.values.location.hash, { replace: true }]
                }
                // Return undefined to not update URL for existing conversations
                return undefined
            },
        }
    }),
])

/**
 * The side panel chat logic. The first call holds a mount for the rest of the session, so the open chat
 * survives when the panel closes and unmounts its React tree. The hold is separate from any mount React
 * already has, because that mount ends when the panel closes.
 */
export function sidePanelMaxLogic(): ReturnType<typeof maxLogic.build> {
    const logic = maxLogic({ panelId: SIDE_PANEL_PANEL_ID })
    if (!logic.cache.sessionMountHeld) {
        logic.mount()
        logic.cache.sessionMountHeld = true
    }
    return logic
}

export function getScrollableContainer(element?: Element | null): HTMLElement | null {
    if (!element) {
        return null
    }
    // Walk up the DOM and find the nearest ancestor that is actually scrollable.
    // This is more robust than checking for specific tags or attributes, because
    // wrapper components like ScrollableShadows place attributes on a non-scrollable
    // root while the actual scrollable element is a child (ScrollArea.Viewport).
    let current = element.parentElement
    while (current) {
        if (current instanceof HTMLElement) {
            const { overflowY } = getComputedStyle(current)
            if (overflowY === 'auto' || overflowY === 'scroll') {
                return current
            }
        }
        current = current.parentElement
    }
    return null
}

export const QUESTION_SUGGESTIONS_DATA: readonly SuggestionGroup[] = [
    {
        label: 'Product analytics',
        icon: iconForType('product_analytics'),
        suggestions: [
            {
                content: 'Create a funnel of the Pirate Metrics (AARRR)',
            },
            {
                content: 'What are the most popular pages or screens?',
            },
            {
                content: 'What is the retention in the last two weeks?',
            },
            {
                content: 'What are the top referring domains?',
            },
            {
                content: 'Calculate a conversion rate for <events or actions>…',
                requiresUserInput: true,
            },
        ],
        tooltip: 'PostHog AI can generate insights from natural language and tweak existing ones.',
    },
    {
        label: 'SQL',
        icon: iconForType('insight/hog'),
        suggestions: [
            {
                content: 'Write an SQL query to…',
                requiresUserInput: true,
            },
        ],
        url: urls.sqlEditor(),
        tooltip: 'PostHog AI can generate SQL queries for your PostHog data, both analytics and the data warehouse.',
    },
    {
        label: 'Session replay',
        icon: iconForType('session_replay'),
        suggestions: [
            {
                content: 'Find recordings for…',
                requiresUserInput: true,
            },
        ],
        url: productUrls.replay(),
        tooltip: 'PostHog AI can find session recordings for you.',
    },
    {
        label: 'SDK setup',
        icon: iconForType('sql_editor'),
        suggestions: [
            {
                content: 'How can I set up the session replay in <a framework or language>…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up the feature flags in…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up the experiments in…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up the data warehouse in…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up the error tracking in…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up AI observability in…',
                requiresUserInput: true,
            },
            {
                content: 'How can I set up the product analytics in…',
                requiresUserInput: true,
            },
        ],
        tooltip: 'PostHog AI can help you set up PostHog SDKs in your stack.',
    },
    {
        label: 'Feature flags',
        icon: iconForType('feature_flag'),
        url: urls.featureFlags(),
        suggestions: [
            {
                content: 'Create a flag to gradually roll out…',
                requiresUserInput: true,
            },
            {
                content: 'Create a flag that starts at 10% rollout for…',
                requiresUserInput: true,
            },
            {
                content: 'Create a multivariate flag for…',
                requiresUserInput: true,
            },
            {
                content: 'Create a beta testing flag for…',
                requiresUserInput: true,
            },
            {
                content: 'Audit my feature flags for issues',
            },
        ],
    },
    {
        label: 'Experiments',
        icon: iconForType('experiment'),
        url: urls.experiments(),
        suggestions: [
            {
                content: 'Create an experiment to test…',
                requiresUserInput: true,
            },
            {
                content: 'Set up an A/B test with a 70/30 split between control and test for…',
                requiresUserInput: true,
            },
            {
                content: 'Check if my running experiments are set up correctly',
            },
        ],
    },
    {
        label: 'Surveys',
        icon: iconForType('survey'),
        suggestions: [
            {
                content: 'Create a survey to collect NPS responses from users',
            },
            {
                content: 'Create a survey to collect CSAT responses from users',
            },
            {
                content: 'Create a survey to measure product market fit',
            },
            {
                content: 'Analyze survey responses to prioritize key features our users are interested in',
            },
        ],
        url: urls.surveys(),
        tooltip: 'PostHog AI can help you create surveys to collect feedback from your users.',
    },
    {
        label: 'Docs',
        icon: <IconBook />,
        suggestions: [
            {
                content: 'How can I create a feature flag?',
            },
            {
                content: 'Where do I watch session replays?',
            },
            {
                content: 'Help me set up an experiment',
            },
            {
                content: 'Explain autocapture',
            },
            {
                content: 'How can I capture an exception?',
            },
        ],
        tooltip: 'PostHog AI has access to PostHog docs and can help you get the most out of PostHog.',
    },
]

export const RESEARCH_SUGGESTIONS_DATA: readonly SuggestionGroup[] = [
    {
        label: 'User behavior',
        icon: iconForType('product_analytics'),
        suggestions: [
            {
                content: 'Investigate how retained users behave differently from churned ones',
            },
            {
                content: 'Map the most common user journeys from sign-up to first value moment',
            },
            {
                content: 'Compare behavior patterns between power users and casual users',
            },
        ],
    },
    {
        label: 'Growth analysis',
        icon: iconForType('product_analytics'),
        suggestions: [
            {
                content: 'What are the strongest drivers of user activation?',
            },
            {
                content: 'Compare funnel conversion rates across acquisition channels',
            },
            {
                content: 'Which features correlate most with long-term retention?',
            },
        ],
    },
    {
        label: 'Root cause analysis',
        icon: iconForType('error_tracking'),
        suggestions: [
            {
                content: 'Investigate why <metric> dropped last week',
                requiresUserInput: true,
            },
            {
                content: 'Find what caused the spike in <event> on <date>',
                requiresUserInput: true,
            },
            {
                content: 'Analyze where and why users drop off in the onboarding funnel',
            },
        ],
    },
    {
        label: 'UX research',
        icon: iconForType('session_replay'),
        suggestions: [
            {
                content: 'Find session replays showing common user pain points or confusion',
            },
            {
                content: 'Analyze how errors and crashes impact user experience and retention',
            },
        ],
    },
    {
        label: 'Data deep dive',
        icon: iconForType('insight/hog'),
        suggestions: [
            {
                content: 'Build a comprehensive report on power user behavior and characteristics',
            },
            {
                content: 'Run a cohort analysis comparing users by sign-up month',
            },
            {
                content: 'Analyze AI usage patterns and costs across features',
            },
        ],
    },
]

/**
 * Merges a new conversation into the conversation history.
 */
export function mergeConversationHistory(
    state: ConversationDetail[],
    newConversation: ConversationDetail | Conversation
): ConversationDetail[] {
    const index = state.findIndex((c) => c.id === newConversation.id)
    if (index !== -1) {
        return [...state.slice(0, index), mergeConversations(newConversation, state[index]), ...state.slice(index + 1)]
    }

    // Insert and make sure it's sorted by date
    return [mergeConversations(newConversation), ...state].sort((a, b) => {
        const dateA = a.updated_at ? dayjs(a.updated_at).valueOf() : 0
        const dateB = b.updated_at ? dayjs(b.updated_at).valueOf() : 0
        return dateB - dateA
    })
}

/**
 * Streaming and history list responses return `Conversation` objects, which don't have a `messages` property.
 * Full thread loads return `ConversationDetail` objects.
 * This function merges the two types so that we can use the same logic for both.
 */
export function mergeConversations(
    newObj: Conversation | ConversationDetail,
    oldObj?: ConversationDetail
): ConversationDetail {
    if ('messages' in newObj) {
        return newObj
    }

    return {
        ...oldObj,
        ...newObj,
        messages: oldObj?.messages,
    }
}
