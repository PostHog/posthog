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

/**
 * The same search as the GET form. The query travels in the request body, so it does not appear in request URLs or in the logs that record them.
 * @summary Search business knowledge with the query in the request body
 */
export const businessKnowledgeDocumentsSearchCreateBodyQueryMax = 2000

export const businessKnowledgeDocumentsSearchCreateBodyLimitDefault = 10
export const businessKnowledgeDocumentsSearchCreateBodyRerankDefault = false

export const BusinessKnowledgeDocumentsSearchCreateBody = /* @__PURE__ */ zod
    .object({
        query: zod
            .string()
            .max(businessKnowledgeDocumentsSearchCreateBodyQueryMax)
            .describe(
                'Natural-language search query. Runs hybrid (semantic + full-text) retrieval over all SAFE, READY knowledge chunks in this project. At most 2000 characters.'
            ),
        limit: zod
            .number()
            .default(businessKnowledgeDocumentsSearchCreateBodyLimitDefault)
            .describe('Maximum number of ranked chunks to return. Defaults to 10, capped at 20.'),
        rerank: zod
            .boolean()
            .default(businessKnowledgeDocumentsSearchCreateBodyRerankDefault)
            .describe(
                'When true, rerank search results with a listwise LLM pass for better relevance. Defaults to false (RRF order only). Falls back to RRF order on rerank failure.'
            ),
        library_id: zod
            .uuid()
            .nullish()
            .describe('Limit retrieval to sources in this library. Omit to search every ready source.'),
    })
    .describe('Body of a search sent with POST, which keeps the query text out of the request URL.')

/**
 * Surfaces topics the support AI couldn't answer from the knowledge base.
 *
 * Two list shapes controlled by the ``ticket_id`` query param:
 * - **per-ticket** (``?ticket_id=<uuid>``): individual gap rows for that ticket.
 * - **aggregated** (no ``ticket_id``): gaps grouped by normalized topic with counts,
 *   for the Business knowledge suggestions panel.
 */
export const BusinessKnowledgeGapSuggestionsAcceptCreateBody = /* @__PURE__ */ zod.object({
    resolved_source_id: zod.uuid().nullish().describe('Optional knowledge source to link when accepting.'),
})

/**
 * Accept all pending suggestions for a normalized topic cluster.
 */
export const BusinessKnowledgeGapSuggestionsAcceptTopicCreateBody = /* @__PURE__ */ zod.object({
    normalized_topic: zod.string().describe('The normalized topic key identifying the gap cluster to act on.'),
    resolved_source_id: zod.uuid().nullish().describe('Optional knowledge source to link when accepting.'),
})

/**
 * Dismiss all pending suggestions for a normalized topic cluster.
 */
export const BusinessKnowledgeGapSuggestionsDismissTopicCreateBody = /* @__PURE__ */ zod.object({
    normalized_topic: zod.string().describe('The normalized topic key identifying the gap cluster to act on.'),
    resolved_source_id: zod.uuid().nullish().describe('Optional knowledge source to link when accepting.'),
})

/**
 * Creates a project secret API key with the business_knowledge:read scope. The key reads one library, or all business knowledge in the project when library_id is null. The response is the only place the key value appears. Delete or roll the key through the project secret API keys endpoint.
 * @summary Create a key that reads business knowledge
 */
export const businessKnowledgeKeysCreateBodyLabelMax = 40

export const BusinessKnowledgeKeysCreateBody = /* @__PURE__ */ zod.object({
    label: zod
        .string()
        .max(businessKnowledgeKeysCreateBodyLabelMax)
        .describe('Name for the key. Must be unique in this project.'),
    library_id: zod
        .uuid()
        .nullable()
        .describe(
            'The library this key reads. Send null for a key that reads all business knowledge in the project. It cannot be changed later.'
        ),
})

/**
 * @summary Create a business knowledge library
 */
export const businessKnowledgeLibrariesCreateBodyNameMax = 255

export const BusinessKnowledgeLibrariesCreateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(businessKnowledgeLibrariesCreateBodyNameMax).describe('Name for the new library.'),
})

/**
 * Send only the fields you want to change. `source_ids` replaces every source in the library. `repos` replaces this environment's repositories and leaves repositories that only another environment allows.
 * @summary Rename a library, replace its sources and repositories, or choose whether learned sources join it
 */
export const businessKnowledgeLibrariesPartialUpdateBodyNameMax = 255

export const BusinessKnowledgeLibrariesPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(businessKnowledgeLibrariesPartialUpdateBodyNameMax)
        .optional()
        .describe('New name. Omit to keep the current name.'),
    source_ids: zod
        .array(zod.uuid())
        .optional()
        .describe(
            'Replaces every source in this library. Omit to leave sources unchanged. An empty list removes them all.'
        ),
    repos: zod
        .array(zod.string())
        .optional()
        .describe(
            "Replaces this environment's repositories in the library. Omit to leave them unchanged. Repositories only another environment allows stay."
        ),
    is_default: zod
        .boolean()
        .optional()
        .describe(
            'Whether new sources learned from support tickets join this library. Omit to leave it unchanged. Sources that are already in the library stay. At least one library must have it.'
        ),
})

/**
 * Adds the sources and keeps every source already in the library.
 * @summary Add sources to a business knowledge library
 */
export const businessKnowledgeLibrariesAddSourcesBodySourceIdsMax = 1000

export const BusinessKnowledgeLibrariesAddSourcesBody = /* @__PURE__ */ zod.object({
    source_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(businessKnowledgeLibrariesAddSourcesBodySourceIdsMax)
        .describe('Sources to add to this library. Sources already in it, and every other source in it, stay.'),
})

/**
 * Append a turn and start a sandbox run. A second question in the same chat while its answer is still open returns 409. Other chats can run at the same time, up to 3 open answers per person.
 * @summary Ask a question in a playground chat
 */
export const businessKnowledgePlaygroundChatsAskCreateBodyQuestionMax = 4000

export const BusinessKnowledgePlaygroundChatsAskCreateBody = /* @__PURE__ */ zod.object({
    question: zod
        .string()
        .max(businessKnowledgePlaygroundChatsAskCreateBodyQuestionMax)
        .describe(
            "Question to answer from this project's business knowledge. Blank questions are rejected. Maximum 4000 characters."
        ),
})

/**
 * Stores the installation for this environment. Switching installations clears the selected repositories.
 * @summary Connect a GitHub installation to business knowledge
 */
export const BusinessKnowledgeRepositoriesConnectCreateBody = /* @__PURE__ */ zod.object({
    integration_id: zod.number().describe('Id of a GitHub integration on this environment.'),
})

/**
 * Every name must be a repository the connected installation can see. Names are stored lowercased.
 * @summary Replace the repositories business knowledge can read
 */
export const businessKnowledgeRepositoriesSelectionCreateBodyReposMax = 100

export const BusinessKnowledgeRepositoriesSelectionCreateBody = /* @__PURE__ */ zod.object({
    repos: zod
        .array(zod.string())
        .max(businessKnowledgeRepositoriesSelectionCreateBodyReposMax)
        .describe('owner\/repo names to allow. At most 100. Replaces the current list.'),
})

/**
 * Start a sandbox agent that can search only this project's business knowledge. Returns immediately.
 * @summary Ask a business knowledge sandbox question
 */
export const businessKnowledgeSandboxCreateBodyQuestionMax = 4000

export const BusinessKnowledgeSandboxCreateBody = /* @__PURE__ */ zod.object({
    question: zod
        .string()
        .max(businessKnowledgeSandboxCreateBodyQuestionMax)
        .describe(
            "Question to answer from this project's business knowledge. Blank questions are rejected. Maximum 4000 characters."
        ),
})

/**
 * Partially update Business knowledge learning settings. Enabling learn-from-support requires Support to be on in this environment.
 * @summary Update business knowledge settings
 */
export const BusinessKnowledgeSettingsPartialUpdateBody = /* @__PURE__ */ zod.object({
    learn_from_support_enabled: zod
        .boolean()
        .optional()
        .describe(
            'When true, PostHog learns reusable knowledge from public human replies on resolved support tickets. Rejected when Support is off for this environment.'
        ),
})

export const businessKnowledgeSourcesCreateBodyNameMax = 255

export const businessKnowledgeSourcesCreateBodyAlwaysIncludeDefault = false

export const BusinessKnowledgeSourcesCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(businessKnowledgeSourcesCreateBodyNameMax)
        .describe('Short human label for the source. Shown in the settings list and in agent citations.'),
    text: zod
        .string()
        .describe(
            'Raw text to index. Capped at 1 MB; larger payloads should be split into multiple sources or wait for URL\/file support in Stage 2\/3.'
        ),
    always_include: zod
        .boolean()
        .default(businessKnowledgeSourcesCreateBodyAlwaysIncludeDefault)
        .describe(
            "When true, this source's content is injected into every support reply prompt as general context (tone, policies, direction)."
        ),
})

export const businessKnowledgeSourcesPartialUpdateBodyNameMax = 255

export const BusinessKnowledgeSourcesPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        name: zod
            .string()
            .max(businessKnowledgeSourcesPartialUpdateBodyNameMax)
            .optional()
            .describe('New human label for the source.'),
        text: zod.string().optional().describe('Replacement text. Omit to keep the existing content.'),
        always_include: zod
            .boolean()
            .optional()
            .describe(
                "When true, this source's content is injected into every support reply prompt as general context."
            ),
        library_ids: zod
            .array(zod.uuid())
            .optional()
            .describe(
                'Replaces the libraries this source belongs to. Omit to leave membership unchanged. An empty list removes it from every library.'
            ),
    })
    .describe(
        'PATCH payload for text sources. All fields optional, at least one\nrequired. `text` triggers a re-chunk; `name` or `always_include` alone does not.'
    )

export const BusinessKnowledgeSourcesRefreshCreateBody = /* @__PURE__ */ zod.looseObject({})
