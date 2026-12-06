/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 45 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Lists the project's brand catalog by domain: the project itself, competitors, publishers and domains nobody has labeled yet. Each daily run adds the domains its answers cited for the first time.
 * @summary List AEO brands
 */
export const AeoBrandsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoBrandsListQueryLimitMax = 1000

export const aeoBrandsListQuerySearchMax = 200

export const AeoBrandsListQueryParams = () => zod.object({
    kind: zod
        .enum(['own', 'competitor', 'publisher', 'unknown'])
        .optional()
        .describe(
            'Only list brands of this kind.\n\n\* `own` - Own\n\* `competitor` - Competitor\n\* `publisher` - Publisher\n\* `unknown` - Unknown'
        ),
    limit: zod.number().max(aeoBrandsListQueryLimitMax).optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    search: zod
        .string()
        .max(aeoBrandsListQuerySearchMax)
        .optional()
        .describe('Only list brands whose domain or name contains this text, ignoring case.'),
    status: zod
        .enum(['suggested', 'confirmed', 'ignored'])
        .optional()
        .describe(
            'Only list brands with this review status.\n\n\* `suggested` - Suggested\n\* `confirmed` - Confirmed\n\* `ignored` - Ignored'
        ),
})

/**
 * Adds a brand to the project's brand catalog by domain, confirmed. Add the project's own site with kind 'own' before the first daily run: only own brands count as the project in citations and mentions, and the run skips a project without one. Returns 400 when the catalog already has the domain; update that brand instead.
 * @summary Add an AEO brand
 */
export const AeoBrandsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoBrandsCreateBodyDomainMax = 253

export const aeoBrandsCreateBodyNameMax = 200

export const aeoBrandsCreateBodyAliasesItemMax = 200

export const aeoBrandsCreateBodyAliasesMax = 20

export const AeoBrandsCreateBody = () => zod.object({
    domain: zod
        .string()
        .max(aeoBrandsCreateBodyDomainMax)
        .describe(
            "The brand's domain or a URL on it, for example 'example.com'. Stored as its registrable domain, so citations on its subdomains count for the brand."
        ),
    name: zod
        .string()
        .max(aeoBrandsCreateBodyNameMax)
        .optional()
        .describe('Brand name as people say it. Guessed from the domain when empty.'),
    kind: zod
        .enum(['own', 'competitor', 'publisher', 'unknown'])
        .describe('\* `own` - Own\n\* `competitor` - Competitor\n\* `publisher` - Publisher\n\* `unknown` - Unknown')
        .describe(
            "What the brand is to the project: 'own' (the project's site, counted as us in citations), 'competitor', 'publisher' or 'unknown'.\n\n\* `own` - Own\n\* `competitor` - Competitor\n\* `publisher` - Publisher\n\* `unknown` - Unknown"
        ),
    aliases: zod
        .array(zod.string().max(aeoBrandsCreateBodyAliasesItemMax).describe('One other name for the brand.'))
        .max(aeoBrandsCreateBodyAliasesMax)
        .optional()
        .describe(
            'Other names for the brand, used to find it in answer text. Names are trimmed, and repeated names are dropped.'
        ),
})

/**
 * Gets one brand from the project's brand catalog.
 * @summary Get an AEO brand
 */
export const AeoBrandsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Renames, relabels, confirms or ignores a brand, or replaces its other names. The daily run keeps these edits; it only adds newly cited domains.
 * @summary Update an AEO brand
 */
export const AeoBrandsPartialUpdateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoBrandsPartialUpdateBodyNameMax = 200

export const aeoBrandsPartialUpdateBodyAliasesItemMax = 200

export const aeoBrandsPartialUpdateBodyAliasesMax = 20

export const AeoBrandsPartialUpdateBody = () => zod.object({
    name: zod.string().max(aeoBrandsPartialUpdateBodyNameMax).optional().describe('Brand name as people say it.'),
    kind: zod
        .enum(['own', 'competitor', 'publisher', 'unknown'])
        .describe('\* `own` - Own\n\* `competitor` - Competitor\n\* `publisher` - Publisher\n\* `unknown` - Unknown')
        .optional()
        .describe(
            "What the brand is to the project: 'own', 'competitor', 'publisher' or 'unknown'.\n\n\* `own` - Own\n\* `competitor` - Competitor\n\* `publisher` - Publisher\n\* `unknown` - Unknown"
        ),
    status: zod
        .enum(['suggested', 'confirmed', 'ignored'])
        .describe('\* `suggested` - Suggested\n\* `confirmed` - Confirmed\n\* `ignored` - Ignored')
        .optional()
        .describe(
            "'confirmed' to accept the brand, 'ignored' to hide it, 'suggested' to put it back for review.\n\n\* `suggested` - Suggested\n\* `confirmed` - Confirmed\n\* `ignored` - Ignored"
        ),
    aliases: zod
        .array(zod.string().max(aeoBrandsPartialUpdateBodyAliasesItemMax).describe('One other name for the brand.'))
        .max(aeoBrandsPartialUpdateBodyAliasesMax)
        .optional()
        .describe("Replaces the brand's other names. Names are trimmed, and repeated names are dropped."),
})

/**
 * Gets one catalog brand as AI answers treated it from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, against the window of the same length before: its visibility, citation rate, average citation position and positive share, the prompts whose answers name or cite it, the sites and pages those answers cite, how they speak about it with example sentences, and the web searches they ran. An own brand counts with every own brand, as on the rankings. Pass the 'branded', 'engine' and 'topic' values of the rankings so the counts match them. Returns 404 for a brand outside the project's catalog.
 * @summary Get what AI answers say about an AEO brand
 */
export const AeoBrandsDetailParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoBrandsDetailQueryBrandedDefault = `all`
export const aeoBrandsDetailQueryDateFromMax = 32

export const aeoBrandsDetailQueryDateToMax = 32

export const aeoBrandsDetailQueryEngineMax = 64

export const aeoBrandsDetailQueryTopicMax = 200

export const AeoBrandsDetailQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoBrandsDetailQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoBrandsDetailQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoBrandsDetailQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoBrandsDetailQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoBrandsDetailQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Lists every answer engine the product can run, in display order, with whether the project runs it and how often. The no-search engines answer from training data alone and start off.
 * @summary List AEO answer engines
 */
export const AeoEnginesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Turns an answer engine on or off for the project, or sets how often it checks each prompt. The next daily run uses the change. Each check on an engine is a paid model call.
 * @summary Update an AEO answer engine
 */
export const AeoEnginesPartialUpdateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AeoEnginesPartialUpdateBody = () => zod.object({
    enabled: zod.boolean().optional().describe("Whether the daily run checks the project's prompts on this engine."),
    frequency: zod
        .enum(['daily', 'every_3_days', 'weekly'])
        .describe('\* `daily` - Daily\n\* `every_3_days` - Every 72 hours\n\* `weekly` - Weekly')
        .optional()
        .describe(
            "'daily' or 'weekly'. Weekly checks each prompt once a week and costs a seventh as much.\n\n\* `daily` - Daily\n\* `every_3_days` - Every 72 hours\n\* `weekly` - Weekly"
        ),
})

/**
 * Lists the project's keyword list, by keyword. The list holds at most 200 keywords, so it is never paged.
 * @summary List AEO keywords
 */
export const AeoKeywordsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Adds keywords to the project's keyword list. Send many at once. Blank entries and keywords already in the list are skipped and counted. Fails with 400 when the new keywords would take the list past 200.
 * @summary Add AEO keywords
 */
export const AeoKeywordsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoKeywordsCreateBodyKeywordsItemMax = 200

export const aeoKeywordsCreateBodyKeywordsMax = 200

export const AeoKeywordsCreateBody = () => zod.object({
    keywords: zod
        .array(
            zod
                .string()
                .max(aeoKeywordsCreateBodyKeywordsItemMax)
                .describe('One keyword or phrase, at most 100 characters once whitespace is collapsed.')
        )
        .min(1)
        .max(aeoKeywordsCreateBodyKeywordsMax)
        .describe(
            'Keywords to add. Each is lowercased and its whitespace collapsed. Blank entries, entries longer than 100 characters, and keywords the project already tracks are skipped. A project tracks at most 200 keywords.'
        ),
})

/**
 * Gets one keyword from the project's keyword list.
 * @summary Get an AEO keyword
 */
export const AeoKeywordsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Removes a keyword from the project's keyword list. Checks are not changed, so adding it back restores its report.
 * @summary Remove an AEO keyword
 */
export const AeoKeywordsDestroyParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Gets the words and two-word phrases the engines added to their web searches beyond the prompt from 'date_from' to 'date_to' (default the last 7 days), such as years, 'pricing', 'vs' or 'site:'. They show the content the engines look for. Each modifier has a kind, how many answers used it, the citation rate in those answers against the baseline, the engines that used it and example searches. Pass 'keyword' to only count answers whose searches contain it, and 'branded', 'engine' or 'topic' to count only the answers to branded or non-branded prompts, of one answer engine, or of one topic.
 * @summary Get AEO search modifiers
 */
export const AeoKeywordsModifiersParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoKeywordsModifiersQueryBrandedDefault = `all`
export const aeoKeywordsModifiersQueryDateFromMax = 32

export const aeoKeywordsModifiersQueryDateToMax = 32

export const aeoKeywordsModifiersQueryEngineMax = 64

export const aeoKeywordsModifiersQueryKeywordMax = 100

export const aeoKeywordsModifiersQueryTopicMax = 200

export const AeoKeywordsModifiersQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoKeywordsModifiersQueryBrandedDefault)
        .describe(
            "Which answers to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoKeywordsModifiersQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-7d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoKeywordsModifiersQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoKeywordsModifiersQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    keyword: zod
        .string()
        .min(1)
        .max(aeoKeywordsModifiersQueryKeywordMax)
        .optional()
        .describe(
            "Only count answers whose web searches contain this phrase, case ignored. Usually one of the project's keywords."
        ),
    topic: zod
        .string()
        .max(aeoKeywordsModifiersQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Gets one row per keyword from 'date_from' to 'date_to' (default the last 7 days) in the project's timezone: how many prompts contain it and how those answers mention and cite the project, how often the engines searched for it and the citation rate in those answers, and how often answers use it, with the brand-mention rate, citation position and how early the brand is named in those answers. All rates are over answered checks. A keyword matches as a phrase, case ignored. Pass 'branded', 'engine' or 'topic' to count only the answers to branded or non-branded prompts, of one answer engine, or of one topic.
 * @summary Get the AEO keyword report
 */
export const AeoKeywordsReportParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoKeywordsReportQueryBrandedDefault = `all`
export const aeoKeywordsReportQueryDateFromMax = 32

export const aeoKeywordsReportQueryDateToMax = 32

export const aeoKeywordsReportQueryEngineMax = 64

export const aeoKeywordsReportQueryTopicMax = 200

export const AeoKeywordsReportQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoKeywordsReportQueryBrandedDefault)
        .describe(
            "Which answers to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoKeywordsReportQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-7d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoKeywordsReportQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoKeywordsReportQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoKeywordsReportQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Suggests keywords to add to the project's keyword list. Requires AI data processing approved for the organization. PostHog ranks keywords from the site, the project's tracked prompts and topics, and the web searches the engines ran while answering them, and gives a reason for each. PostHog has no search-volume data: each suggestion only carries how many recent answers searched for it. Nothing is saved: add the keywords you keep with aeo_keywords create. Keywords already in the list and keywords that name the brand are left out. Fails with 400 when the list already holds 200 keywords. Returns a pending job right away; poll GET aeo_keywords/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO keywords
 */
export const AeoKeywordsSuggestParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoKeywordsSuggestBodyDomainMax = 200

export const aeoKeywordsSuggestBodyBrandMax = 200

export const aeoKeywordsSuggestBodyDescriptionMax = 1000

export const aeoKeywordsSuggestBodyCountDefault = 20
export const aeoKeywordsSuggestBodyCountMax = 50

export const AeoKeywordsSuggestBody = () => zod.object({
    domain: zod
        .string()
        .max(aeoKeywordsSuggestBodyDomainMax)
        .describe(
            "The project's site, for example posthog.com. The model reads it with web search when the project's prompts and searches are not enough."
        ),
    brand: zod
        .string()
        .max(aeoKeywordsSuggestBodyBrandMax)
        .optional()
        .describe('The brand name. Inferred from the site when empty. Keywords that name the brand are left out.'),
    description: zod
        .string()
        .max(aeoKeywordsSuggestBodyDescriptionMax)
        .optional()
        .describe('What the product does and who it is for. Inferred from the site when empty.'),
    count: zod
        .number()
        .min(1)
        .max(aeoKeywordsSuggestBodyCountMax)
        .default(aeoKeywordsSuggestBodyCountDefault)
        .describe(
            'How many keywords to suggest, at most 50, and never more than the room left in the 200-keyword list.'
        ),
})

/**
 * Gets a keyword suggestion job started with POST aeo_keywords/suggest/. status is pending while PostHog works, then completed with the suggestions or failed with an error. Jobs expire an hour after their last update.
 * @summary Get AEO keyword suggestions
 */
export const aeoKeywordsSuggestionRetrievePathJobIdRegExp = new RegExp('^[0-9a-f-]{36}$')

export const AeoKeywordsSuggestionRetrieveParams = () => zod.object({
    job_id: zod.string().regex(aeoKeywordsSuggestionRetrievePathJobIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Lists the project's AEO prompt set, ordered by topic and then rank, one page at a time. Filter by topic, by on/off state, by whether the prompt names the brand, to the prompts that need improvement, by coverage (who the answers named, such as 'competitors_only' for a competitor named and the own brand not) or by one named brand, over 'date_from' to 'date_to' and optionally one 'engine'. Archived prompts are left out unless include_archived is true. Each prompt carries its latest check per answer engine, and with include_brand_coverage the tracked brands its answers in the window named.
 * @summary List AEO prompts
 */
export const AeoPromptsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsListQueryBrandMax = 253

export const aeoPromptsListQueryDateFromMax = 32

export const aeoPromptsListQueryDateToMax = 32

export const aeoPromptsListQueryEngineMax = 64

export const aeoPromptsListQueryExcludeOwnBrandDefault = false
export const aeoPromptsListQueryIncludeArchivedDefault = false
export const aeoPromptsListQueryIncludeBrandCoverageDefault = false
export const aeoPromptsListQueryLimitMax = 1000

export const aeoPromptsListQueryNeedsImprovementDefault = false
export const aeoPromptsListQueryTopicMax = 200

export const AeoPromptsListQueryParams = () => zod.object({
    active: zod.boolean().nullish().describe('Only list prompts that are on (true) or off (false). Omit to list both.'),
    brand: zod
        .string()
        .max(aeoPromptsListQueryBrandMax)
        .nullish()
        .describe(
            "Only list prompts whose answers from date_from to date_to named or cited the catalog brand on this registrable domain, for example 'example.com'. One of the project's own domains stands for its own brand."
        ),
    branded: zod
        .boolean()
        .nullish()
        .describe(
            "Only list prompts whose current text names the brand (true) or does not (false). Omit to list both. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand."
        ),
    coverage: zod
        .union([
            zod.literal('competitors_only'),
            zod.literal('own_named'),
            zod.literal('shared'),
            zod.literal('own_only'),
            zod.literal('neither'),
            zod.literal(null),
        ])
        .nullish()
        .describe(
            "Only list prompts by who their answers from date_from to date_to named: 'competitors_only' (a tracked competitor, never the own brand), 'own_named' (the own brand, with or without a competitor), 'shared' (both), 'own_only' (the own brand, no competitor) or 'neither'. Prompts with no answered check in that window are left out.\n\n\* `competitors_only` - Competitors only\n\* `own_named` - Own named\n\* `shared` - Shared\n\* `own_only` - Own only\n\* `neither` - Neither"
        ),
    date_from: zod
        .string()
        .max(aeoPromptsListQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsListQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsListQueryEngineMax)
        .nullish()
        .describe(
            "Only read the answers of this engine, for example 'claude-web-search', for needs_improvement, coverage, brand and brand_coverage."
        ),
    exclude_own_brand: zod
        .boolean()
        .default(aeoPromptsListQueryExcludeOwnBrandDefault)
        .describe(
            "Leave the project's own brand out of each prompt's brand_coverage, so its relevancy counts competitors only."
        ),
    include_archived: zod
        .boolean()
        .default(aeoPromptsListQueryIncludeArchivedDefault)
        .describe('Also list archived prompts. Archived prompts are left out by default.'),
    include_brand_coverage: zod
        .boolean()
        .default(aeoPromptsListQueryIncludeBrandCoverageDefault)
        .describe(
            "Fill each prompt's brand_coverage: the tracked brands its answers from date_from to date_to named, and its relevancy. Left null by default, because it reads every answer of the page's prompts."
        ),
    limit: zod.number().max(aeoPromptsListQueryLimitMax).optional().describe('Number of results to return per page.'),
    needs_improvement: zod
        .boolean()
        .default(aeoPromptsListQueryNeedsImprovementDefault)
        .describe(
            'Only list prompts that the engines answered from date_from to date_to without citing a target domain. Prompts with no answered check in that window are left out.'
        ),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    topic: zod
        .string()
        .max(aeoPromptsListQueryTopicMax)
        .optional()
        .describe('Only list prompts with this topic. An empty value lists the prompts that have no topic.'),
})

/**
 * Gets one prompt from the project's AEO prompt set, archived ones included, with its latest check per answer engine.
 * @summary Get an AEO prompt
 */
export const AeoPromptsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Turns a prompt on or off, changes its topic, archives or restores it, or changes its text. A text change adds the next version and makes it current, and current_version moves back to an earlier one. The prompt keeps its id, and past checks are always kept.
 * @summary Update an AEO prompt
 */
export const AeoPromptsPartialUpdateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsPartialUpdateBodyTopicMax = 200

export const aeoPromptsPartialUpdateBodyPromptMax = 2000

export const aeoPromptsPartialUpdateBodyVersionDescriptionMax = 400

export const AeoPromptsPartialUpdateBody = () => zod.object({
    active: zod
        .boolean()
        .nullish()
        .describe(
            'Turn the prompt on or off for future runs. Turning one on fails with 400 when the project already tracks its max_active_prompts, shown by GET aeo_setup\/context\/.'
        ),
    topic: zod
        .string()
        .max(aeoPromptsPartialUpdateBodyTopicMax)
        .optional()
        .describe(
            'New topic for the prompt. An empty string removes the topic. Past checks keep the topic they ran with.'
        ),
    prompt: zod
        .string()
        .max(aeoPromptsPartialUpdateBodyPromptMax)
        .optional()
        .describe(
            'New text for the prompt. A change adds the next version and makes it current; the prompt keeps its id and its check history, and each check records the version that ran. A change of case or whitespace only adds no version. Fails with 409 when another prompt in the set already has the text.'
        ),
    version_description: zod
        .string()
        .max(aeoPromptsPartialUpdateBodyVersionDescriptionMax)
        .optional()
        .describe("Optional note on what the text change does, stored on the new version. Send it with 'prompt'."),
    current_version: zod
        .number()
        .min(1)
        .nullish()
        .describe(
            'Make an existing version current again, for example to roll back a text change. Adds no version. Fails with 400 when the version does not exist, and with 409 when another prompt has its text.'
        ),
    archived: zod
        .boolean()
        .nullish()
        .describe(
            "True archives the prompt: it is turned off, never runs again, and keeps its check history. Send it without other fields. False restores an archived prompt. A restored prompt stays off unless 'active' is true in the same request. An archived prompt accepts no other change until it is restored."
        ),
})

/**
 * Archives a prompt: it is turned off and never runs again. Nothing is deleted, and its versions and checks are kept. Restore it with a PATCH of archived=false.
 * @summary Archive an AEO prompt
 */
export const AeoPromptsDestroyParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Lists every check of one prompt, newest first, one page at a time. Filter by engine, by prompt version, or with since to see only checks from a point in time on. Each check has the start of the engine's answer, the URLs it cited, the searches it ran and the prompt version it ran. Get one check to read its whole answer.
 * @summary List an AEO prompt's checks
 */
export const AeoPromptsChecksParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsChecksQueryEngineMax = 64

export const aeoPromptsChecksQueryLimitMax = 100

export const AeoPromptsChecksQueryParams = () => zod.object({
    engine: zod
        .string()
        .min(1)
        .max(aeoPromptsChecksQueryEngineMax)
        .optional()
        .describe("Only list checks from this answer engine, for example 'claude-web-search'."),
    limit: zod.number().max(aeoPromptsChecksQueryLimitMax).optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    since: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe('Only list checks that ran at or after this time, in ISO 8601 (for example 2026-10-01T00:00:00Z).'),
    version: zod.number().min(1).optional().describe('Only list checks that ran this version of the prompt.'),
})

/**
 * Gets one check of a prompt with the engine's whole answer in answer_text, the URLs it cited and the searches it ran.
 * @summary Get one check of an AEO prompt
 */
export const AeoPromptsCheckRetrieveParams = () => zod.object({
    check_id: zod.string().describe('Check id.'),
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Gets citation and brand-mention totals per answer engine for one prompt, plus, for the last 30 days in the project's timezone, per-day counts, which engines cite which domains, brand sentiment per engine, and the words of the web searches the engines ran.
 * @summary Get an AEO prompt's citation stats
 */
export const AeoPromptsStatsParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Lists every version of a prompt's text, newest first. A text edit adds a version, and one of them is current.
 * @summary List an AEO prompt's versions
 */
export const AeoPromptsVersionsParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Adds prompts to the project's AEO prompt set, or updates the topic and visibility of prompts that already exist. Existing prompts keep their active state. Prompts whose text matches an archived prompt are skipped. New prompts are saved turned on, so an import that would take the project past its max_active_prompts (see GET aeo_setup/context/) is refused whole with a 400 that says how many more fit, and nothing is saved.
 * @summary Import AEO prompts
 */
export const AeoPromptsBulkImportParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsBulkImportBodyPromptsItemPromptMax = 10000

export const aeoPromptsBulkImportBodyPromptsItemTopicMax = 200

export const aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMin = 0
export const aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMax = 100

export const aeoPromptsBulkImportBodyPromptsMax = 2000

export const AeoPromptsBulkImportBody = () => zod.object({
    prompts: zod
        .array(
            zod.object({
                prompt: zod
                    .string()
                    .max(aeoPromptsBulkImportBodyPromptsItemPromptMax)
                    .describe(
                        'The question to ask the answer engines, as a user would phrase it. Matching ignores case and whitespace, so a re-import updates the existing prompt.'
                    ),
                topic: zod
                    .string()
                    .max(aeoPromptsBulkImportBodyPromptsItemTopicMax)
                    .optional()
                    .describe('Theme the prompt belongs to. The runner alternates between topics on each run.'),
                external_visibility: zod
                    .number()
                    .min(aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMin)
                    .max(aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMax)
                    .nullish()
                    .describe(
                        'Share of answers (0-100) that mention the brand for this prompt, as reported by the tool the prompt set came from. Kept to benchmark against our own citation rate.'
                    ),
                origin: zod
                    .enum(['api', 'suggestion'])
                    .describe('\* `api` - Api\n\* `suggestion` - Suggestion')
                    .optional()
                    .describe(
                        "Where the prompt text came from: api (written by a person) or suggestion (picked from aeo_prompts\/suggest). Stored in the prompt's evidence so suggested prompts can be audited later.\n\n\* `api` - Api\n\* `suggestion` - Suggestion"
                    ),
            })
        )
        .min(1)
        .max(aeoPromptsBulkImportBodyPromptsMax)
        .describe('Prompts to add or update, at most 2000 per request.'),
})

/**
 * Sets one topic on the chosen prompts, or removes their topic. Their past checks keep the topic they ran with, as when one prompt's topic changes. Prompt versions don't change. Nothing is saved when a prompt is missing or archived.
 * @summary Set the topic of several AEO prompts
 */
export const AeoPromptsBulkSetTopicParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsBulkSetTopicBodyPromptIdsMax = 500

export const aeoPromptsBulkSetTopicBodyTopicMax = 200

export const AeoPromptsBulkSetTopicBody = () => zod.object({
    prompt_ids: zod
        .array(zod.string())
        .min(1)
        .max(aeoPromptsBulkSetTopicBodyPromptIdsMax)
        .describe('Ids of the prompts to change, from GET aeo_prompts\/. At most 500. Archived prompts are refused.'),
    topic: zod
        .string()
        .max(aeoPromptsBulkSetTopicBodyTopicMax)
        .describe(
            "The topic to set. A name that matches an existing topic in another letter case takes that topic's spelling. An empty string removes the topic."
        ),
})

/**
 * Lists the answered web-search checks across the whole prompt set that cited one URL, cited a page on one domain, or ran one web search, from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, newest first, one page at a time. Pass exactly one of url, domain or search. Each row has the prompt as it ran, whether the answer cited or mentioned the project, the URLs it cited and the searches it ran. Use it to see which prompts and answers sit behind a domain, page or search from the overview or the rankings, with the same 'date_from', 'date_to', 'branded', 'engine' and 'topic' values.
 * @summary List the answers behind a cited page, site or search
 */
export const AeoPromptsCitationsParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsCitationsQueryBrandedDefault = `all`
export const aeoPromptsCitationsQueryDateFromMax = 32

export const aeoPromptsCitationsQueryDateToMax = 32

export const aeoPromptsCitationsQueryDomainMax = 253

export const aeoPromptsCitationsQueryEngineMax = 64

export const aeoPromptsCitationsQueryLimitMax = 100

export const aeoPromptsCitationsQuerySearchMax = 1000

export const aeoPromptsCitationsQueryTopicMax = 200

export const aeoPromptsCitationsQueryUrlMax = 2048

export const AeoPromptsCitationsQueryParams = () => zod.object({
    brand: zod
        .string()
        .nullish()
        .describe(
            "A brand id from aeo_brands_list. Lists only the answers that name or cite that brand, so the list matches the counts of aeo_brands_detail. An own brand counts with every own brand. Returns 404 for a brand outside the project's catalog."
        ),
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsCitationsQueryBrandedDefault)
        .describe(
            "Which answers to list, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Pass the value the overview or rankings used so the list matches their counts. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoPromptsCitationsQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsCitationsQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    domain: zod
        .string()
        .min(1)
        .max(aeoPromptsCitationsQueryDomainMax)
        .optional()
        .describe(
            "List the answers that cited a page on this domain or one of its subdomains, case ignored. Takes a host from the overview's top_domains (docs.example.com) or a domain from the rankings (example.com)."
        ),
    engine: zod
        .string()
        .max(aeoPromptsCitationsQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    limit: zod
        .number()
        .max(aeoPromptsCitationsQueryLimitMax)
        .optional()
        .describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    search: zod
        .string()
        .min(1)
        .max(aeoPromptsCitationsQuerySearchMax)
        .optional()
        .describe(
            "List the answers whose engine ran this web search. Case and repeated spaces are ignored, as in the overview's top_searches."
        ),
    topic: zod
        .string()
        .max(aeoPromptsCitationsQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
    url: zod
        .string()
        .min(1)
        .max(aeoPromptsCitationsQueryUrlMax)
        .optional()
        .describe(
            "List the answers that cited this exact URL, as it appears in cited_urls or the rankings' top_pages."
        ),
})

/**
 * Creates a dashboard named 'AI visibility weekly' with SQL insights over the citation checks of non-branded prompts: visibility and citation rate for the last 7 complete days against the 7 before, visibility per topic, the pages to watch per topic, and an 8-week trend. The queries read the brand catalog when they run, so they follow catalog edits. Each call creates a new dashboard. Subscribe to it with the subscriptions API to get it weekly in Slack or email.
 * @summary Create the AI visibility weekly dashboard
 */
export const AeoPromptsCreateDashboardParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Lists the prompts of one topic from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone whose answers name both the project's brand and one competitor, each with how many of those shared answers name the project first. It is the detail behind one topic of a competitor's 'head_to_head' in the rankings: pass that ranking's 'date_from', 'date_to', 'branded', 'engine' and 'current_prompts' values, the topic in 'topic' and the competitor's domain in 'brand'.
 * @summary Compare the project with one competitor across a topic's prompts
 */
export const AeoPromptsHeadToHeadPromptsParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsHeadToHeadPromptsQueryBrandMax = 253

export const aeoPromptsHeadToHeadPromptsQueryBrandedDefault = `all`
export const aeoPromptsHeadToHeadPromptsQueryCurrentPromptsDefault = false
export const aeoPromptsHeadToHeadPromptsQueryDateFromMax = 32

export const aeoPromptsHeadToHeadPromptsQueryDateToMax = 32

export const aeoPromptsHeadToHeadPromptsQueryEngineMax = 64

export const aeoPromptsHeadToHeadPromptsQueryTopicMax = 200

export const AeoPromptsHeadToHeadPromptsQueryParams = () => zod.object({
    brand: zod
        .string()
        .min(1)
        .max(aeoPromptsHeadToHeadPromptsQueryBrandMax)
        .describe("Registrable domain of a competitor in the rankings' 'brands', for example 'example.com'."),
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsHeadToHeadPromptsQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    current_prompts: zod
        .boolean()
        .default(aeoPromptsHeadToHeadPromptsQueryCurrentPromptsDefault)
        .describe(
            "Count only the checks of prompts that aren't archived. Setup's first results use it, so the answers to prompts archived by a reset don't count."
        ),
    date_from: zod
        .string()
        .max(aeoPromptsHeadToHeadPromptsQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsHeadToHeadPromptsQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsHeadToHeadPromptsQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoPromptsHeadToHeadPromptsQueryTopicMax)
        .describe(
            "The topic whose prompts to list, as in the competitor's 'head_to_head.topics'. Empty for prompts with no topic."
        ),
})

/**
 * Gets the tracked prompts and the pages on the project's own domains that gained and lost the most visibility between 'date_from' and 'date_to' (default the last 30 days) in the project's timezone and the range of the same length before it. A prompt is ranked by the change in its mention rate, the share of its answers that name the brand, and a page by the change in its citation rate, the share of all answers that cite it. A prompt needs at least 3 answers in each window, and archived prompts are left out. Counts cover web-search checks. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get the AEO prompts and pages that moved most
 */
export const AeoPromptsMoversParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsMoversQueryBrandedDefault = `all`
export const aeoPromptsMoversQueryDateFromMax = 32

export const aeoPromptsMoversQueryDateToMax = 32

export const aeoPromptsMoversQueryEngineMax = 64

export const aeoPromptsMoversQueryTopicMax = 200

export const AeoPromptsMoversQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsMoversQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoPromptsMoversQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsMoversQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsMoversQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoPromptsMoversQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Gets an overview of the project's whole AEO prompt set from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone: how many prompts are tracked, how many checks ran, the citation rate and the brand-mention rate, the same counts for the window of the same length before it, the current window split per answer engine (Claude, ChatGPT/OpenAI, Exa) and per topic, and the domains the engines cited most. Those counts cover web-search checks; a prompt's own stats split every engine, no-search ones included. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get the AEO prompt set overview
 */
export const AeoPromptsOverviewParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsOverviewQueryBrandedDefault = `all`
export const aeoPromptsOverviewQueryCurrentPromptsDefault = false
export const aeoPromptsOverviewQueryDateFromMax = 32

export const aeoPromptsOverviewQueryDateToMax = 32

export const aeoPromptsOverviewQueryEngineMax = 64

export const aeoPromptsOverviewQueryTopicMax = 200

export const AeoPromptsOverviewQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsOverviewQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    current_prompts: zod
        .boolean()
        .default(aeoPromptsOverviewQueryCurrentPromptsDefault)
        .describe(
            "Count only the checks of prompts that aren't archived. Setup's first results use it, so the answers to prompts archived by a reset don't count."
        ),
    date_from: zod
        .string()
        .max(aeoPromptsOverviewQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsOverviewQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsOverviewQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoPromptsOverviewQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Gets how often AI answers named the project against its competitors from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, with the same share for the window before, a daily series, and the domains and pages the engines cited most. Competitors are derived from the cited domains. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get AEO brand rankings
 */
export const AeoPromptsRankingsParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsRankingsQueryBrandedDefault = `all`
export const aeoPromptsRankingsQueryCurrentPromptsDefault = false
export const aeoPromptsRankingsQueryDateFromMax = 32

export const aeoPromptsRankingsQueryDateToMax = 32

export const aeoPromptsRankingsQueryEngineMax = 64

export const aeoPromptsRankingsQueryTopicMax = 200

export const AeoPromptsRankingsQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsRankingsQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    current_prompts: zod
        .boolean()
        .default(aeoPromptsRankingsQueryCurrentPromptsDefault)
        .describe(
            "Count only the checks of prompts that aren't archived. Setup's first results use it, so the answers to prompts archived by a reset don't count."
        ),
    date_from: zod
        .string()
        .max(aeoPromptsRankingsQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsRankingsQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsRankingsQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoPromptsRankingsQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Gets one web search the engines ran from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone: how many answers and prompts ran it, the domains those answers cited with their share and the rank of the project's own domain, the other searches the same answers ran, the tracked keywords it contains, and the prompts that ran it most. Citations are stored per answer, not per search, so a domain may come from another search of the same answer. Pass the 'branded', 'engine' and 'topic' values of the overview so the counts match it.
 * @summary Get what one AEO web search tells
 */
export const AeoPromptsSearchDetailParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsSearchDetailQueryBrandedDefault = `all`
export const aeoPromptsSearchDetailQueryDateFromMax = 32

export const aeoPromptsSearchDetailQueryDateToMax = 32

export const aeoPromptsSearchDetailQueryEngineMax = 64

export const aeoPromptsSearchDetailQuerySearchMax = 1000

export const aeoPromptsSearchDetailQueryTopicMax = 200

export const AeoPromptsSearchDetailQueryParams = () => zod.object({
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsSearchDetailQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    date_from: zod
        .string()
        .max(aeoPromptsSearchDetailQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsSearchDetailQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsSearchDetailQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    search: zod
        .string()
        .min(1)
        .max(aeoPromptsSearchDetailQuerySearchMax)
        .describe(
            "The web search to describe. Case and repeated spaces are ignored, as in the overview's top_searches."
        ),
    topic: zod
        .string()
        .max(aeoPromptsSearchDetailQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Suggests prompts to track for a site. Requires AI data processing approved for the organization. PostHog reads the site with web search and writes questions a buyer would ask an AI assistant, each labeled with a topic, a circle, a funnel stage and whether it names the brand. Nothing is saved: import the prompts you keep with bulk_import. Prompts the project already tracks are left out. Returns a pending job right away; poll GET aeo_prompts/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO prompts
 */
export const AeoPromptsSuggestParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsSuggestBodyDomainMax = 200

export const aeoPromptsSuggestBodyBrandMax = 200

export const aeoPromptsSuggestBodyDescriptionMax = 1000

export const aeoPromptsSuggestBodyCompetitorsItemMax = 200

export const aeoPromptsSuggestBodyCompetitorsMax = 20

export const aeoPromptsSuggestBodyTopicsItemMax = 200

export const aeoPromptsSuggestBodyTopicsMax = 20

export const aeoPromptsSuggestBodyCountDefault = 20
export const aeoPromptsSuggestBodyCountMax = 50

export const AeoPromptsSuggestBody = () => zod.object({
    domain: zod
        .string()
        .max(aeoPromptsSuggestBodyDomainMax)
        .describe('The site to suggest prompts for, for example posthog.com. The model reads it with web search.'),
    brand: zod
        .string()
        .max(aeoPromptsSuggestBodyBrandMax)
        .optional()
        .describe('The brand name. Inferred from the site when empty.'),
    description: zod
        .string()
        .max(aeoPromptsSuggestBodyDescriptionMax)
        .optional()
        .describe('What the product does and who it is for. Inferred from the site when empty.'),
    competitors: zod
        .array(zod.string().max(aeoPromptsSuggestBodyCompetitorsItemMax))
        .max(aeoPromptsSuggestBodyCompetitorsMax)
        .optional()
        .describe('Competitor names or domains. The model picks the main ones when empty.'),
    topics: zod
        .array(zod.string().max(aeoPromptsSuggestBodyTopicsItemMax))
        .max(aeoPromptsSuggestBodyTopicsMax)
        .optional()
        .describe('Topics to spread the prompts across. The model picks 3 to 6 when empty.'),
    count: zod
        .number()
        .min(1)
        .max(aeoPromptsSuggestBodyCountMax)
        .default(aeoPromptsSuggestBodyCountDefault)
        .describe('How many prompts to suggest, at most 50.'),
})

/**
 * Gets a prompt suggestion job started with POST aeo_prompts/suggest/. status is pending while PostHog works, then completed with the suggestions or failed with an error. Jobs expire an hour after their last update.
 * @summary Get AEO prompt suggestions
 */
export const aeoPromptsSuggestionRetrievePathJobIdRegExp = new RegExp('^[0-9a-f-]{36}$')

export const AeoPromptsSuggestionRetrieveParams = () => zod.object({
    job_id: zod.string().regex(aeoPromptsSuggestionRetrievePathJobIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Lists the prompts of one topic from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, each with the share of its answers that named the project and the share that named one ranked brand, and the average mention order of each. It is the detail behind one cell of the rankings' 'topic_brands'. Pass the 'date_from', 'date_to', 'branded', 'engine', 'topic' and 'current_prompts' values of those rankings, so the same brands rank, with the cell's topic in 'brand_topic' and its brand in 'brand'.
 * @summary Compare the project with one brand across a topic's prompts
 */
export const AeoPromptsTopicBrandPromptsParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsTopicBrandPromptsQueryBrandMax = 253

export const aeoPromptsTopicBrandPromptsQueryBrandTopicMax = 200

export const aeoPromptsTopicBrandPromptsQueryBrandedDefault = `all`
export const aeoPromptsTopicBrandPromptsQueryCurrentPromptsDefault = false
export const aeoPromptsTopicBrandPromptsQueryDateFromMax = 32

export const aeoPromptsTopicBrandPromptsQueryDateToMax = 32

export const aeoPromptsTopicBrandPromptsQueryEngineMax = 64

export const aeoPromptsTopicBrandPromptsQueryTopicMax = 200

export const AeoPromptsTopicBrandPromptsQueryParams = () => zod.object({
    brand: zod
        .string()
        .min(1)
        .max(aeoPromptsTopicBrandPromptsQueryBrandMax)
        .describe("Registrable domain of a brand in the rankings' 'brands', for example 'example.com'."),
    brand_topic: zod
        .string()
        .max(aeoPromptsTopicBrandPromptsQueryBrandTopicMax)
        .describe(
            "The topic whose prompts to list, as in the rankings' 'topic_brands'. Empty for prompts with no topic."
        ),
    branded: zod
        .enum(['all', 'branded', 'non_branded'])
        .default(aeoPromptsTopicBrandPromptsQueryBrandedDefault)
        .describe(
            "Which checks to count, by the prompt as it ran: 'all' (default), 'branded' (the prompt names the brand) or 'non_branded'. Every count, the window before included, uses the same checks. Use 'non_branded' to judge visibility, since a prompt that names the brand almost always gets an answer that mentions it. A prompt is branded when its text names the brand: the registrable name of a target domain as a word, case ignored, so 'example' and 'example.com' both name example.com. Branded prompts almost always get answers that mention the brand.\n\n\* `all` - All\n\* `branded` - Branded\n\* `non_branded` - Non-branded"
        ),
    current_prompts: zod
        .boolean()
        .default(aeoPromptsTopicBrandPromptsQueryCurrentPromptsDefault)
        .describe(
            "Count only the checks of prompts that aren't archived. Setup's first results use it, so the answers to prompts archived by a reset don't count."
        ),
    date_from: zod
        .string()
        .max(aeoPromptsTopicBrandPromptsQueryDateFromMax)
        .nullish()
        .describe(
            "First day of the window. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default '-30d'. The window from date_from to date_to can cover at most 91 days."
        ),
    date_to: zod
        .string()
        .max(aeoPromptsTopicBrandPromptsQueryDateToMax)
        .nullish()
        .describe(
            "Last day of the window, included. Takes a date such as '2026-11-01' or a relative day such as '-30d' (30 days ago), '-2w', 'mStart' (first day of this month) or 'yStart'. Days are whole days in the project's timezone. Default today. A later day is read as today."
        ),
    engine: zod
        .string()
        .max(aeoPromptsTopicBrandPromptsQueryEngineMax)
        .nullish()
        .describe(
            "Only count checks from this answer engine, for example 'claude-web-search'. Omit to count every engine."
        ),
    topic: zod
        .string()
        .max(aeoPromptsTopicBrandPromptsQueryTopicMax)
        .nullish()
        .describe(
            'Only count checks that ran with this prompt topic. A prompt moved to another topic keeps its past checks under the old one. An empty value counts the checks of prompts that had no topic. Omit to count every topic.'
        ),
})

/**
 * Lists the topics in the project's AEO prompt set, with the number of prompts in each. Archived prompts are not counted, and a topic only archived prompts have is left out.
 * @summary List AEO prompt topics
 */
export const AeoPromptsTopicsParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Moves every prompt of one topic, archived prompts included, to another topic, along with the past checks that ran with it. The first topic is gone afterwards. Prompt versions don't change.
 * @summary Merge two AEO prompt topics
 */
export const AeoPromptsTopicsMergeParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsTopicsMergeBodyTopicMax = 200

export const aeoPromptsTopicsMergeBodyIntoTopicMax = 200

export const AeoPromptsTopicsMergeBody = () => zod.object({
    topic: zod
        .string()
        .max(aeoPromptsTopicsMergeBodyTopicMax)
        .describe("The topic to merge away. Its prompts move to 'into_topic'. Letter case is ignored."),
    into_topic: zod
        .string()
        .max(aeoPromptsTopicsMergeBodyIntoTopicMax)
        .describe(
            'The topic to keep, as listed by GET aeo_prompts\/topics\/. It keeps its current spelling. Letter case is ignored.'
        ),
})

/**
 * Removes a topic from every prompt that has it, archived prompts included, and from the past checks that ran with it. The prompts are kept and have no topic afterwards. Prompt versions don't change.
 * @summary Remove an AEO prompt topic
 */
export const AeoPromptsTopicsRemoveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsTopicsRemoveBodyTopicMax = 200

export const AeoPromptsTopicsRemoveBody = () => zod.object({
    topic: zod
        .string()
        .max(aeoPromptsTopicsRemoveBodyTopicMax)
        .describe('The topic to remove. Its prompts are kept and are left with no topic. Letter case is ignored.'),
})

/**
 * Renames a topic on every prompt that has it, archived prompts included, and on the past checks that ran with it, so the reports show its history under the new name. Prompt versions don't change.
 * @summary Rename an AEO prompt topic
 */
export const AeoPromptsTopicsRenameParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoPromptsTopicsRenameBodyTopicMax = 200

export const aeoPromptsTopicsRenameBodyNewTopicMax = 200

export const AeoPromptsTopicsRenameBody = () => zod.object({
    topic: zod
        .string()
        .max(aeoPromptsTopicsRenameBodyTopicMax)
        .describe('The topic to rename, as listed by GET aeo_prompts\/topics\/. Letter case is ignored.'),
    new_topic: zod
        .string()
        .max(aeoPromptsTopicsRenameBodyNewTopicMax)
        .describe(
            'The new name. It may differ from the old one only in letter case, to fix its spelling. Fails with 409 when another topic already has the name: merge the two instead.'
        ),
})

/**
 * Sets up AI visibility tracking for the project in one job. Requires AI data processing approved for the organization. In order, it adds the site as the project's own brand; has PostHog suggest 20 prompts and saves them, with the competitors the model found saved as suggested competitors for a person to confirm; queues the first citation check run when run_first_check is set; and has PostHog suggest 20 keywords and saves them. With run_first_check the prompts are saved active and the first run uses the enabled engines; each check is a paid call to every enabled engine, and each engine keeps checking active prompts on its schedule. Prompts that would pass the project's max_active_prompts are saved paused. Without run_first_check, new prompts are saved paused, so nothing is checked or spent until they are turned on. A step the project already covers is skipped: an own brand exists, 10 or more unarchived prompts, 10 or more keywords, or any check already recorded. With engines, the chosen engines are turned on and every other one off before the job starts. Returns a pending job right away; poll GET aeo_setup/<id>/ until it completes, which takes a few minutes. Running it again only fills the gaps.
 * @summary Set up AI visibility
 */
export const AeoSetupCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aeoSetupCreateBodyDomainMax = 200

export const aeoSetupCreateBodyBrandMax = 200

export const aeoSetupCreateBodyDescriptionMax = 1000

export const aeoSetupCreateBodyEnginesItemMax = 64

export const aeoSetupCreateBodyEnginesMax = 20

export const aeoSetupCreateBodyRunFirstCheckDefault = false
export const aeoSetupCreateBodyOnlyFirstRunDefault = false
export const aeoSetupCreateBodyActivatePausedPromptsDefault = false
export const aeoSetupCreateBodyPromptCountDefault = 20
export const aeoSetupCreateBodyPromptCountMax = 50

export const AeoSetupCreateBody = () => zod.object({
    domain: zod
        .string()
        .max(aeoSetupCreateBodyDomainMax)
        .optional()
        .describe(
            "The project's site, for example example.com. It becomes the own brand, and PostHog reads it to suggest prompts and keywords. Required unless only_first_run is true."
        ),
    brand: zod
        .string()
        .max(aeoSetupCreateBodyBrandMax)
        .optional()
        .describe('The brand name. Inferred from the site when empty.'),
    description: zod
        .string()
        .max(aeoSetupCreateBodyDescriptionMax)
        .optional()
        .describe('What the product does and who it is for. Inferred from the site when empty.'),
    engines: zod
        .array(
            zod.string().max(aeoSetupCreateBodyEnginesItemMax).describe('An engine id from GET aeo_setup\/context\/.')
        )
        .max(aeoSetupCreateBodyEnginesMax)
        .optional()
        .describe(
            'The engines to track, by id. Every other engine is turned off before any run. An engine that is not available yet may be chosen: it stays on and PostHog starts checking with it once it is available. Leave it out to keep the current engine settings.'
        ),
    run_first_check: zod
        .boolean()
        .default(aeoSetupCreateBodyRunFirstCheckDefault)
        .describe(
            'Queue a first citation check run after setup. Each check is a paid call to every enabled engine. When false, setup saves the new prompts paused, so no checks run and nothing is spent until they are turned on, for example with only_first_run and activate_paused_prompts.'
        ),
    only_first_run: zod
        .boolean()
        .default(aeoSetupCreateBodyOnlyFirstRunDefault)
        .describe(
            'Queue a citation check run and nothing else: no brand, prompts or keywords, and no engine change. Use it when the project is already set up and should be checked now instead of on its schedule. Each check is a paid call to every enabled engine.'
        ),
    activate_paused_prompts: zod
        .boolean()
        .default(aeoSetupCreateBodyActivatePausedPromptsDefault)
        .describe(
            "With only_first_run, turn on paused prompts before the run, such as the ones a setup without run_first_check saved paused, highest ranked first and up to the project's max_active_prompts. Turned-on prompts are checked on each engine's schedule from then on."
        ),
    prompt_count: zod
        .number()
        .min(1)
        .max(aeoSetupCreateBodyPromptCountMax)
        .default(aeoSetupCreateBodyPromptCountDefault)
        .describe(
            "How many prompts setup asks PostHog to suggest and save. One run makes this many checks per enabled engine, so it sets the cost of each run. Prompts past the project's max_active_prompts are saved paused."
        ),
})

/**
 * Gets a setup job started with POST aeo_setup/, with the state of each step. Jobs expire an hour after their last update.
 * @summary Get AEO setup job
 */
export const aeoSetupRetrievePathIdRegExp = new RegExp('^[0-9a-f-]{36}$')

export const AeoSetupRetrieveParams = () => zod.object({
    id: zod.string().regex(aeoSetupRetrievePathIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Cancels a pending setup job. It saves nothing more, and its first run is stopped, or skipped if it hasn't started. What the job already saved stays; POST aeo_setup/reset/ removes it. A finished job is returned unchanged.
 * @summary Cancel AEO setup
 */
export const aeoSetupCancelPathIdRegExp = new RegExp('^[0-9a-f-]{36}$')

export const AeoSetupCancelParams = () => zod.object({
    id: zod.string().regex(aeoSetupCancelPathIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Gets what PostHog already knows about the project for AI visibility setup: the domains it may be about, from its own brands, authorized URLs, recording domains and pageview hosts, and how many prompts, keywords and checks it has. Use the first website as the default domain for POST aeo_setup/.
 * @summary Get AEO setup context
 */
export const AeoSetupContextParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Undoes what setup saved so the project can be set up again, such as for another site: archives the prompts that have answers, deletes the rest, removes every keyword, and turns the own site and the competitors suggested for it back into cited domains. Checks already collected, confirmed competitors and engine settings stay. Run POST aeo_setup/ afterwards to set up again.
 * @summary Reset AEO setup
 */
export const AeoSetupResetParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Stops the project's check run, such as the first run that setup queued. Checks already in flight finish and are kept; the rest are dropped, so they cost nothing. If setup has yet to queue its run, that run is skipped. Prompts and engines stay on, so the next scheduled run checks them as usual.
 * @summary Stop the AEO check run
 */
export const AeoSetupStopChecksParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})
