/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface KnowledgeAccessApi {
    /** ID of the project whose business knowledge the caller reads. */
    project_id: number
    /** True when the caller reads one library. False when it reads all business knowledge in the project. */
    is_limited: boolean
    /**
     * The library a limited caller reads. Null when the caller is not limited.
     * @nullable
     */
    library_id: string | null
}

/**
 * One chunk in a drill-down window over a single knowledge document.
 *
 * Output-only — the rows come from the `get_document_window` logic helper
 * (a `KnowledgeSearchResult` dataclass), not the ORM, so this is a plain
 * read serializer rather than a `ModelSerializer`.
 */
export interface KnowledgeDocumentWindowApi {
    /** Stable identifier of this chunk. Same value used in search results. */
    readonly chunk_id: string
    /** Zero-based position of this chunk within its document. Use it as `around_ordinal` to recenter the window. */
    readonly ordinal: number
    /** The chunk's text content. */
    readonly content: string
    /** Breadcrumb of section headings this chunk sits under. Empty when the document has no heading structure. */
    readonly heading_path: string
    /** Human label of the knowledge source this chunk belongs to. */
    readonly source_name: string
    /** Title of the document this chunk belongs to. */
    readonly document_title: string
    /** Fetched page URL. Empty for text and file sources. */
    readonly url: string
}

/**
 * * `keyword` - Keyword
 * * `semantic` - Semantic
 * * `both` - Keyword and semantic
 * * `context` - Surrounding context
 */
export type SearchMatchEnumApi = (typeof SearchMatchEnumApi)[keyof typeof SearchMatchEnumApi]

export const SearchMatchEnumApi = {
    Keyword: 'keyword',
    Semantic: 'semantic',
    Both: 'both',
    Context: 'context',
} as const

/**
 * One ranked chunk from a business knowledge search.
 *
 * Output-only — the rows come from the ``search_knowledge_for_team`` logic
 * helper (a ``KnowledgeSearchResult`` dataclass), not the ORM.
 */
export interface KnowledgeSearchResultApi {
    /** Stable identifier of this chunk. */
    readonly chunk_id: string
    /** ID of the parent document. Pass to the document-window endpoint with `around_ordinal` to drill down. */
    readonly document_id: string
    /** Zero-based position of this chunk within its document. Use as `around_ordinal` in the document-window endpoint. */
    readonly ordinal: number
    /** ID of the knowledge source this chunk belongs to. */
    readonly source_id: string
    /** Human label of the knowledge source this chunk belongs to. */
    readonly source_name: string
    /** Source type: text, URL, or file. */
    readonly source_type: string
    /** Title of the document this chunk belongs to. */
    readonly document_title: string
    /** Breadcrumb of section headings this chunk sits under. Empty when the document has no heading structure. */
    readonly heading_path: string
    /** The chunk's text content. */
    readonly content: string
    /** True when this chunk comes from a generated source learned from a past support ticket. */
    readonly is_generated: boolean
    /** Fetched page URL. Empty for text and file sources. */
    readonly url: string
    /** Why this chunk is in the result. `both`: the chunk matched the query words and the query meaning, the strongest evidence. `semantic`: it matched the meaning only. `keyword`: it shares words with the query, which can be a weak match for a long question. `context`: it did not match; it is a neighbour of a matching chunk, returned so the match reads in context.
     *
     * * `keyword` - Keyword
     * * `semantic` - Semantic
     * * `both` - Keyword and semantic
     * * `context` - Surrounding context */
    readonly matched_by: SearchMatchEnumApi
    /**
     * Semantic similarity between the query and this chunk, from 0 to 1, higher is closer. Null when the semantic index did not return this chunk.
     * @nullable
     */
    readonly similarity: number | null
}

/**
 * Body of a search sent with POST, which keeps the query text out of the request URL.
 */
export interface KnowledgeSearchRequestApi {
    /**
     * Natural-language search query. Runs hybrid (semantic + full-text) retrieval over all SAFE, READY knowledge chunks in this project. At most 2000 characters.
     * @maxLength 2000
     */
    query: string
    /** Maximum number of ranked chunks to return. Defaults to 10, capped at 20. */
    limit?: number
    /** When true, rerank search results with a listwise LLM pass for better relevance. Defaults to false (RRF order only). Falls back to RRF order on rerank failure. */
    rerank?: boolean
    /**
     * Limit retrieval to sources in this library. Omit to search every ready source.
     * @nullable
     */
    library_id?: string | null
}

export interface KnowledgeGapSuggestionApi {
    /** Unique identifier for this gap suggestion. */
    readonly id: string
    /** The ticket that surfaced this gap. */
    readonly ticket_id: string
    /** Raw topic the AI couldn't answer. */
    readonly topic: string
    /** Normalized cluster key for grouping. */
    readonly normalized_topic: string
    /** Ticket classification type. */
    readonly ticket_type: string
    /** Pipeline outcome that produced this gap. */
    readonly outcome: string
    /** Current status: pending, accepted, or dismissed. */
    readonly status: string
    /**
     * Knowledge source created to fill this gap.
     * @nullable
     */
    readonly resolved_source_id: string | null
    /** When this gap was first recorded. */
    readonly created_at: string
}

export interface PaginatedKnowledgeGapSuggestionListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: KnowledgeGapSuggestionApi[]
}

export interface GapActionApi {
    /**
     * Optional knowledge source to link when accepting.
     * @nullable
     */
    resolved_source_id?: string | null
}

export interface GapTopicActionApi {
    /** The normalized topic key identifying the gap cluster to act on. */
    normalized_topic: string
    /**
     * Optional knowledge source to link when accepting.
     * @nullable
     */
    resolved_source_id?: string | null
}

export interface GapTopicActionResultApi {
    /** The normalized topic cluster that was acted on. */
    readonly normalized_topic: string
    /** Number of gap rows whose status changed. */
    readonly updated: number
}

export interface KnowledgeKeyApi {
    /** Project secret API key id. */
    id: string
    /** Name of the key. Unique in this project. */
    label: string
    /**
     * First and last characters of the key.
     * @nullable
     */
    mask_value: string | null
    /**
     * The key itself. Returned once, in the response that creates the key. Null everywhere else.
     * @nullable
     */
    value: string | null
    /** When the key was created. */
    created_at: string
    /**
     * When the key last made a request, to the hour. Null when it never has.
     * @nullable
     */
    last_used_at: string | null
    /** True when the key reads one library. False when it reads all business knowledge in the project. */
    is_limited: boolean
    /**
     * The library a limited key reads. Null on a limited key means its library was deleted, so the key reads nothing.
     * @nullable
     */
    library_id: string | null
}

export interface KnowledgeKeyCreateApi {
    /**
     * Name for the key. Must be unique in this project.
     * @maxLength 40
     */
    label: string
    /**
     * The library this key reads. Send null for a key that reads all business knowledge in the project. It cannot be changed later.
     * @nullable
     */
    library_id: string | null
}

/**
 * * `running` - Reading past tickets
 * * `completed` - Read every past ticket
 */
export type LearningBackfillStatusEnumApi =
    (typeof LearningBackfillStatusEnumApi)[keyof typeof LearningBackfillStatusEnumApi]

export const LearningBackfillStatusEnumApi = {
    Running: 'running',
    Completed: 'completed',
} as const

export interface LearningBackfillProgressApi {
    /** `running` while PostHog reads past tickets. `completed` once every ticket in the window is read.
     *
     * * `running` - Reading past tickets
     * * `completed` - Read every past ticket */
    status: LearningBackfillStatusEnumApi
    /** When someone started learning from past tickets. */
    started_at: string
    /**
     * When every past ticket was read. Null while the run continues.
     * @nullable
     */
    finished_at: string | null
    /** Tickets analyzed since the run started, including tickets from the regular 7-day pass. */
    tickets_read: number
    /** Tickets that are being analyzed now. */
    tickets_in_progress: number
    /** Analyzed tickets that added a learned source to business knowledge. */
    knowledge_created: number
}

export interface BusinessKnowledgeSettingsApi {
    /** When true, PostHog learns reusable knowledge from public human replies on resolved support tickets. Requires Support to be enabled for this environment. */
    learn_from_support_enabled: boolean
    /** Whether Support is enabled for this environment. Learning cannot be turned on while this is false. */
    readonly support_enabled: boolean
    /** The last run of learning from past tickets. Null when none ran since learning was turned on. */
    readonly learning_backfill: LearningBackfillProgressApi | null
}

export interface KnowledgeLibraryApi {
    /** Library id. */
    id: string
    /** Library name. Unique in this project, ignoring case. */
    name: string
    /** True when new sources learned from support tickets join this library. Several libraries can have it. */
    is_default: boolean
    /** How many sources are in this library. */
    source_count: number
    /** Selected repositories in this library that this environment is allowed to read. */
    repos: string[]
}

export interface KnowledgeLibraryCreateApi {
    /**
     * Name for the new library.
     * @maxLength 255
     */
    name: string
}

export interface PatchedKnowledgeLibraryUpdateApi {
    /**
     * New name. Omit to keep the current name.
     * @maxLength 255
     */
    name?: string
    /** Replaces every source in this library. Omit to leave sources unchanged. An empty list removes them all. */
    source_ids?: string[]
    /** Replaces this environment's repositories in the library. Omit to leave them unchanged. Repositories only another environment allows stay. */
    repos?: string[]
    /** Whether new sources learned from support tickets join this library. Omit to leave it unchanged. Sources that are already in the library stay. At least one library must have it. */
    is_default?: boolean
}

export interface KnowledgeLibraryAddSourcesApi {
    /**
     * Sources to add to this library. Sources already in it, and every other source in it, stay.
     * @minItems 1
     * @maxItems 1000
     */
    source_ids: string[]
}

export interface PlaygroundChatListApi {
    /** Playground chat id. */
    id: string
    /** First question, truncated. Empty until someone asks. */
    title: string
    /** When this chat was created. */
    created_at: string
    /** When this chat was last asked in. */
    updated_at: string
    /** True while an answer in this chat is still running. Another question in this chat returns 409 until it finishes. */
    has_open_turn: boolean
}

export interface PaginatedPlaygroundChatListListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: PlaygroundChatListApi[]
}

/**
 * * `running` - Running
 * * `completed` - Completed
 * * `failed` - Failed
 * * `cancelled` - Cancelled
 */
export type SandboxPollStatusEnumApi = (typeof SandboxPollStatusEnumApi)[keyof typeof SandboxPollStatusEnumApi]

export const SandboxPollStatusEnumApi = {
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

export interface SandboxSourceApi {
    /** Source reference the reply relies on. */
    ref: string
    /** Short excerpt that supports the reply. */
    excerpt: string
}

/**
 * * `business-knowledge-documents-search` - Search
 * * `business-knowledge-document-window-retrieve` - Window
 * * `business-knowledge-repositories-search` - Repository search
 * * `business-knowledge-repositories-file-retrieve` - Repository file
 */
export type SandboxToolNameEnumApi = (typeof SandboxToolNameEnumApi)[keyof typeof SandboxToolNameEnumApi]

export const SandboxToolNameEnumApi = {
    BusinessKnowledgeDocumentsSearch: 'business-knowledge-documents-search',
    BusinessKnowledgeDocumentWindowRetrieve: 'business-knowledge-document-window-retrieve',
    BusinessKnowledgeRepositoriesSearch: 'business-knowledge-repositories-search',
    BusinessKnowledgeRepositoriesFileRetrieve: 'business-knowledge-repositories-file-retrieve',
} as const

export interface SandboxSearchApi {
    /** Business knowledge tool the agent called.
     *
     * * `business-knowledge-documents-search` - Search
     * * `business-knowledge-document-window-retrieve` - Window
     * * `business-knowledge-repositories-search` - Repository search
     * * `business-knowledge-repositories-file-retrieve` - Repository file */
    tool: SandboxToolNameEnumApi
    /** Tool input the agent sent. */
    input: string
}

export interface SandboxRunApi {
    /** Sandbox task id. */
    task_id: string
    /** Latest run id for this task. */
    run_id: string
    /** running while the agent works. completed carries reply and sources. failed and cancelled carry error.
     *
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed
     * * `cancelled` - Cancelled */
    status: SandboxPollStatusEnumApi
    /**
     * Answer text when status is completed. Null otherwise.
     * @nullable
     */
    reply: string | null
    /** Sources cited in a completed answer. Empty when the run has not completed. */
    sources: SandboxSourceApi[]
    /** Business knowledge search and window calls observed in the run log. */
    searches: SandboxSearchApi[]
    /**
     * Why the run did not produce an answer. Null while running and on a completed answer.
     * @nullable
     */
    error: string | null
    /** True when the run log contains an exact docs-search call. That tool is not granted to this sandbox. */
    docs_search_called: boolean
}

export interface PlaygroundTurnApi {
    /** Turn id. */
    id: string
    /** Question that started this turn's sandbox run. */
    question: string
    /** Sandbox task id for this turn. */
    task_id: string
    /** Order of this turn in the chat, starting at 0. */
    position: number
    /** Current sandbox run for this turn. Null when the run cannot be loaded. */
    run: SandboxRunApi | null
    /**
     * Why this turn could not be loaded. Null when run is present.
     * @nullable
     */
    error: string | null
}

export interface PlaygroundChatApi {
    /** Playground chat id. */
    id: string
    /** First question, truncated. Empty until someone asks. */
    title: string
    /** When this chat was created. */
    created_at: string
    /** When this chat was last asked in. */
    updated_at: string
    /** True while an answer in this chat is still running. Another question in this chat returns 409 until it finishes. */
    has_open_turn: boolean
    /** Questions in this chat, oldest first. Each turn's answer comes from its sandbox run. */
    turns: PlaygroundTurnApi[]
}

export interface SandboxQuestionApi {
    /**
     * Question to answer from this project's business knowledge. Blank questions are rejected. Maximum 4000 characters.
     * @maxLength 4000
     */
    question: string
}

export interface ErrorResponseApi {
    /** Error message */
    error: string
}

export interface RepositoryConnectApi {
    /** Id of a GitHub integration on this environment. */
    integration_id: number
}

/**
 * * `public` - Public
 * * `private` - Private
 */
export type RepositoryVisibilityEnumApi = (typeof RepositoryVisibilityEnumApi)[keyof typeof RepositoryVisibilityEnumApi]

export const RepositoryVisibilityEnumApi = {
    Public: 'public',
    Private: 'private',
} as const

export interface RepositoryVisibilityApi {
    /** Lowercased owner/repo name of a selected repository. */
    full_name: string
    /** Whether GitHub reports the repository as public or private.
     *
     * * `public` - Public
     * * `private` - Private */
    visibility: RepositoryVisibilityEnumApi
}

export interface RepositoryConnectionApi {
    /** True when a GitHub installation is connected for this environment. */
    connected: boolean
    /**
     * Connected GitHub integration id, or null when GitHub is not connected.
     * @nullable
     */
    integration_id: number | null
    /** GitHub account name for the connected installation. Empty when GitHub is not connected. */
    integration_name: string
    /** Lowercased owner/repo names business knowledge is allowed to read. */
    repos: string[]
    /** Visibility of each selected repository. A repository is missing when its visibility is not known yet. */
    repo_visibility: RepositoryVisibilityApi[]
}

export interface RepositoryFileApi {
    /** Lowercased owner/repo. */
    repo: string
    /** File path that was read. */
    path: string
    /** Permalink for this file at the cached commit. Cite this when you use the file. */
    url: string
    /** File text, cut off at 32,000 characters. */
    content: string
    /** True when content was cut off at 32,000 characters. */
    truncated: boolean
}

/**
 * * `path` - Path
 * * `readme` - Readme
 */
export type RepositoryHitKindEnumApi = (typeof RepositoryHitKindEnumApi)[keyof typeof RepositoryHitKindEnumApi]

export const RepositoryHitKindEnumApi = {
    Path: 'path',
    Readme: 'readme',
} as const

export interface RepositorySearchHitApi {
    /** Lowercased owner/repo the hit came from. */
    repo: string
    /** File path. Empty for a README hit. */
    path: string
    /** Permalink for the hit. Cite this when you use the hit. */
    url: string
    /** path is a file name match. readme is a short excerpt of the repository README.
     *
     * * `path` - Path
     * * `readme` - Readme */
    kind: RepositoryHitKindEnumApi
    /** Short README excerpt. Empty for a path hit. */
    excerpt: string
}

/**
 * * `ready` - Ready
 * * `warming` - Warming
 */
export type RepositoryCacheStatusEnumApi =
    (typeof RepositoryCacheStatusEnumApi)[keyof typeof RepositoryCacheStatusEnumApi]

export const RepositoryCacheStatusEnumApi = {
    Ready: 'ready',
    Warming: 'warming',
} as const

export interface RepositoryCacheStateApi {
    /** Lowercased owner/repo. */
    repo: string
    /** True when the cached file list is incomplete because the repository has too many files. */
    tree_truncated: boolean
    /** ready means the file list was cached recently. warming means a refresh was just queued.
     *
     * * `ready` - Ready
     * * `warming` - Warming */
    cache_status: RepositoryCacheStatusEnumApi
    /** GitHub description for this repository. Empty when GitHub has none or the cache has not loaded it. */
    description: string
}

export interface RepositorySearchResponseApi {
    /** Path matches, then README excerpts. */
    results: RepositorySearchHitApi[]
    /** Cache state for each repository that was searched. Empty when no repository is selected for business knowledge, so there is nothing to search. */
    repositories: RepositoryCacheStateApi[]
}

export interface RepositorySelectionApi {
    /**
     * owner/repo names to allow. At most 100. Replaces the current list.
     * @maxItems 100
     */
    repos: string[]
}

export interface SandboxRunStartedApi {
    /** Sandbox task id. Poll this id until the run finishes. */
    task_id: string
    /** Run id for this question. */
    run_id: string
}

export interface PatchedBusinessKnowledgeSettingsUpdateApi {
    /** When true, PostHog learns reusable knowledge from public human replies on resolved support tickets. Rejected when Support is off for this environment. */
    learn_from_support_enabled?: boolean
}

/**
 * * `text` - Text
 * * `url` - URL
 * * `file` - File
 */
export type SourceTypeEnumApi = (typeof SourceTypeEnumApi)[keyof typeof SourceTypeEnumApi]

export const SourceTypeEnumApi = {
    Text: 'text',
    Url: 'url',
    File: 'file',
} as const

/**
 * * `pending` - Pending
 * * `processing` - Processing
 * * `ready` - Ready
 * * `error` - Error
 */
export type SourceStatusEnumApi = (typeof SourceStatusEnumApi)[keyof typeof SourceStatusEnumApi]

export const SourceStatusEnumApi = {
    Pending: 'pending',
    Processing: 'processing',
    Ready: 'ready',
    Error: 'error',
} as const

/**
 * * `success` - Success
 * * `not_modified` - Not modified
 * * `error` - Error
 */
export type RefreshStatusEnumApi = (typeof RefreshStatusEnumApi)[keyof typeof RefreshStatusEnumApi]

export const RefreshStatusEnumApi = {
    Success: 'success',
    NotModified: 'not_modified',
    Error: 'error',
} as const

/**
 * * `manual` - Manual only
 * * `1h` - Every hour
 * * `6h` - Every 6 hours
 * * `24h` - Every day
 * * `7d` - Every week
 */
export type RefreshIntervalEnumApi = (typeof RefreshIntervalEnumApi)[keyof typeof RefreshIntervalEnumApi]

export const RefreshIntervalEnumApi = {
    Manual: 'manual',
    '1h': '1h',
    '6h': '6h',
    '24h': '24h',
    '7d': '7d',
} as const

export type EmbeddingStatusEnumApi = (typeof EmbeddingStatusEnumApi)[keyof typeof EmbeddingStatusEnumApi]

export const EmbeddingStatusEnumApi = {
    Pending: 'pending',
    Completed: 'completed',
    Disabled: 'disabled',
} as const

/**
 * * `single` - Single page
 * * `sitemap` - Sitemap
 * * `same_origin` - Same origin crawl
 * * `github_repo` - GitHub repository
 * * `notion` - Notion workspace
 */
export type CrawlModeEnumApi = (typeof CrawlModeEnumApi)[keyof typeof CrawlModeEnumApi]

export const CrawlModeEnumApi = {
    Single: 'single',
    Sitemap: 'sitemap',
    SameOrigin: 'same_origin',
    GithubRepo: 'github_repo',
    Notion: 'notion',
} as const

export interface KnowledgeSourceApi {
    readonly id: string
    readonly team_id: number
    readonly name: string
    readonly source_type: SourceTypeEnumApi
    /** Whether PostHog manages this source with knowledge learned from resolved support tickets. */
    readonly is_generated: boolean
    readonly status: SourceStatusEnumApi
    readonly error_message: string
    /** Number of documents belonging to this source. */
    readonly document_count: number
    /** Number of chunks belonging to this source. */
    readonly chunk_count: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    readonly source_url: string
    /** @nullable */
    readonly last_refresh_at: string | null
    readonly last_refresh_status: RefreshStatusEnumApi
    readonly last_refresh_error: string
    readonly refresh_interval: RefreshIntervalEnumApi
    /**
     * When the background coordinator will next auto-refresh this source. Null for manual sources or sources never refreshed.
     * @nullable
     */
    readonly next_refresh_at: string | null
    /** True when at least one document in this source was flagged unsafe by the content classifier and is therefore excluded from agent search. */
    readonly has_unsafe_documents: boolean
    /** Semantic-index state of this source. A `ready` source serves keyword (full-text) search immediately, but semantic search needs a background job to classify and embed its documents, which can take up to an hour. `pending` — at least one document is still awaiting classification or embedding. `completed` — every eligible document has been submitted to the embedding pipeline. `disabled` — the organization has not approved AI data processing, so embeddings never run and search stays keyword-only. Only meaningful while `status` is `ready`. */
    readonly embedding_status: EmbeddingStatusEnumApi
    /**
     * Support ticket number this learned source came from. Null for sources you added yourself.
     * @nullable
     */
    readonly learned_from_ticket_number: number | null
    /**
     * App URL of the originating support ticket. Null for sources you added yourself.
     * @nullable
     */
    readonly learned_from_ticket_url: string | null
    readonly crawl_mode: CrawlModeEnumApi
    readonly crawl_config: unknown
    readonly original_filename: string
    readonly file_content_type: string
    /** @nullable */
    readonly file_size_bytes: number | null
    readonly always_include: boolean
    /** Libraries this source belongs to. Empty when the source is in none. */
    readonly library_ids: readonly string[]
    /** Number of support agent runs that cited this source. */
    readonly cited_run_count: number
    /**
     * When a support agent run last cited this source. Null when none has.
     * @nullable
     */
    readonly last_cited_at: string | null
}

export interface PaginatedKnowledgeSourceListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: KnowledgeSourceApi[]
}

export interface CreateTextSourceApi {
    /**
     * Short human label for the source. Shown in the settings list and in agent citations.
     * @maxLength 255
     */
    name: string
    /** Raw text to index. Capped at 1 MB; larger payloads should be split into multiple sources or wait for URL/file support in Stage 2/3. */
    text: string
    /** When true, this source's content is injected into every support reply prompt as general context (tone, policies, direction). */
    always_include?: boolean
}

/**
 * PATCH payload for text sources. All fields optional, at least one
 * required. `text` triggers a re-chunk; `name` or `always_include` alone does not.
 */
export interface PatchedUpdateTextSourceApi {
    /**
     * New human label for the source.
     * @maxLength 255
     */
    name?: string
    /** Replacement text. Omit to keep the existing content. */
    text?: string
    /** When true, this source's content is injected into every support reply prompt as general context. */
    always_include?: boolean
    /** Replaces the libraries this source belongs to. Omit to leave membership unchanged. An empty list removes it from every library. */
    library_ids?: string[]
}

/**
 * * `unknown` - Unknown
 * * `safe` - Safe
 * * `unsafe` - Unsafe
 */
export type SafetyVerdictEnumApi = (typeof SafetyVerdictEnumApi)[keyof typeof SafetyVerdictEnumApi]

export const SafetyVerdictEnumApi = {
    Unknown: 'unknown',
    Safe: 'safe',
    Unsafe: 'unsafe',
} as const

export interface KnowledgeSourceDocumentApi {
    /** Document id. */
    readonly id: string
    /** Fetched page URL after redirects. Empty for text and file documents. */
    readonly url: string
    /** Page title extracted while indexing. Falls back to empty when the page had none. */
    readonly title: string
    /** Content-safety verdict. Only `safe` documents are included in search. `unknown` is still waiting on classification.
     *
     * * `unknown` - Unknown
     * * `safe` - Safe
     * * `unsafe` - Unsafe */
    readonly safety_verdict: SafetyVerdictEnumApi
}

export interface PaginatedKnowledgeSourceDocumentListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: KnowledgeSourceDocumentApi[]
}

export interface KnowledgeAvailabilityApi {
    /** True when the project has at least one business knowledge source. */
    readonly has_sources: boolean
    /** True when this environment has at least one GitHub repository selected. */
    readonly has_repositories: boolean
}

export interface SurfaceUsageApi {
    /** Where the usage came from. For chunks: text, url, file, or generated (learned from a support ticket). For searches: api (the API and MCP), support, posthog_ai, or learning. */
    readonly surface: string
    /** Usage from this surface in the period. */
    readonly total: number
}

export interface DailyUsageApi {
    /** Day, in UTC. */
    readonly date: string
    /** Support agent runs that cited knowledge on this day. */
    readonly cited_run_count: number
    /** Chunks written on this day. */
    readonly chunks_ingested: number
    /** Knowledge searches made on this day. */
    readonly query_count: number
}

export interface SourceUsageApi {
    /** ID of the knowledge source. */
    readonly source_id: string
    /** Name of the knowledge source. */
    readonly name: string
    /** True when the source was learned from a past support ticket. */
    readonly is_generated: boolean
    /** Support agent runs that cited this source in the period. */
    readonly cited_run_count: number
    /** When a run last cited this source in the period. */
    readonly last_cited_at: string
}

/**
 * How much the knowledge base was used in a period: ingestion, searches, and support agent citations.
 */
export interface KnowledgeUsageApi {
    /** Number of days the report covers, today included. */
    readonly days: number
    /** Support agent runs that cited at least one knowledge source. */
    readonly cited_run_count: number
    /** Runs that cited at least one source learned from a past support ticket. */
    readonly learned_cited_run_count: number
    /** Knowledge sources in the project. */
    readonly source_count: number
    /** Knowledge sources that at least one run cited in the period. */
    readonly cited_source_count: number
    /** Chunks written in the period. Content that a refresh finds changed is chunked again and counts again. */
    readonly chunks_ingested: number
    /** Knowledge searches made in the period, from every surface. */
    readonly query_count: number
    /** Chunks written in the period by source type, largest first. */
    readonly chunks_by_surface: readonly SurfaceUsageApi[]
    /** Searches in the period by where they came from, largest first. */
    readonly queries_by_surface: readonly SurfaceUsageApi[]
    /** One entry per day, oldest first. */
    readonly daily: readonly DailyUsageApi[]
    /** The most cited sources in the period, most cited first. */
    readonly top_sources: readonly SourceUsageApi[]
}

export type BusinessKnowledgeDocumentsWindowListParams = {
    /**
     * Zero-based chunk ordinal to center the window on (from a search result).
     */
    around_ordinal: number
    /**
     * Number of chunks before and after the center to include. Defaults to 5, clamped to [0, 15].
     */
    radius?: number
}

export type BusinessKnowledgeDocumentsSearchListParams = {
    /**
     * Limit retrieval to sources in this library. Pass the same id to repository search and file read. Omit to search every ready source.
     */
    library_id?: string
    /**
     * Maximum number of ranked chunks to return. Defaults to 10, capped at 20.
     */
    limit?: number
    /**
     * Natural-language search query. Runs hybrid (semantic + full-text) retrieval over all SAFE, READY knowledge chunks in this project. At most 2000 characters.
     */
    query: string
    /**
     * When true, rerank search results with a listwise LLM pass for better relevance. Defaults to false (RRF order only). Falls back to RRF order on rerank failure.
     */
    rerank?: boolean
}

export type BusinessKnowledgeGapSuggestionsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * When provided, returns per-ticket gap rows instead of aggregated view. Requires `ticket:read` scope in addition to `business_knowledge:read`.
     */
    ticket_id?: string
}

export type BusinessKnowledgePlaygroundChatsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type BusinessKnowledgeRepositoriesFileRetrieveParams = {
    /**
     * Require the repository to be in this library. Pass the same id used for document search and repository search. Omit to read any selected repository.
     */
    library_id?: string
    /**
     * File path returned by the repository search.
     * @minLength 1
     */
    path: string
    /**
     * owner/repo to read. It must already be selected.
     * @minLength 1
     */
    repo: string
}

export type BusinessKnowledgeRepositoriesSearchParams = {
    /**
     * Limit the search to repositories in this library. Pass the same id to document search and file read. Omit to search every selected repository.
     */
    library_id?: string
    /**
     * File names, path fragments, or identifiers to match. Not a full sentence.
     * @minLength 1
     */
    query: string
    /**
     * Limit the search to this owner/repo. It must already be selected. Omit to search every selected repository.
     */
    repo?: string
}

export type BusinessKnowledgeSourcesListParams = {
    /**
     * Filter by who added the source: human (you added it) or learned (from a resolved support ticket).
     */
    added_by?: BusinessKnowledgeSourcesListAddedBy
    /**
     * Return only sources in this library. Do not combine with unfiled.
     */
    library_id?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Case-insensitive substring match against the source name and URL.
     */
    search?: string
    /**
     * Filter to a single source type (text, url, or file).
     */
    source_type?: BusinessKnowledgeSourcesListSourceType
    /**
     * When true, return only sources that are in no library. Do not combine with library_id.
     */
    unfiled?: boolean
}

export type BusinessKnowledgeSourcesListAddedBy =
    (typeof BusinessKnowledgeSourcesListAddedBy)[keyof typeof BusinessKnowledgeSourcesListAddedBy]

export const BusinessKnowledgeSourcesListAddedBy = {
    Human: 'human',
    Learned: 'learned',
} as const

export type BusinessKnowledgeSourcesListSourceType =
    (typeof BusinessKnowledgeSourcesListSourceType)[keyof typeof BusinessKnowledgeSourcesListSourceType]

export const BusinessKnowledgeSourcesListSourceType = {
    File: 'file',
    Text: 'text',
    Url: 'url',
} as const

export type BusinessKnowledgeSourcesDocumentsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 5000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type BusinessKnowledgeSourcesTextRetrieve200 = {
    text?: string
}

export type BusinessKnowledgeSourcesUsageRetrieveParams = {
    /**
     * Number of days to report, counting back from today. From 1 to 90.
     * @minimum 1
     * @maximum 90
     */
    days?: number
}
