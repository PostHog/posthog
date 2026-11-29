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
 * Adds a brand to the project's brand catalog by domain, confirmed. Add the project's own site with kind 'own' before the first daily run: only own brands count as the project in citations and mentions, and the run skips a project without one. Returns 400 when the catalog already has the domain; update that brand instead.
 * @summary Add an AEO brand
 */
export const aeoBrandsCreateBodyDomainMax = 253

export const aeoBrandsCreateBodyKeepSubdomainDefault = false
export const aeoBrandsCreateBodyNameMax = 200

export const aeoBrandsCreateBodyAliasesItemMax = 200

export const aeoBrandsCreateBodyAliasesMax = 20

export const AeoBrandsCreateBody = /* @__PURE__ */ zod.object({
    domain: zod
        .string()
        .max(aeoBrandsCreateBodyDomainMax)
        .describe(
            "The brand's domain or a URL on it, for example 'example.com'. Stored as its registrable domain, so citations on its subdomains count for the brand."
        ),
    keep_subdomain: zod
        .boolean()
        .default(aeoBrandsCreateBodyKeepSubdomainDefault)
        .describe(
            "Store the host as given instead of its registrable domain, for a sub-brand on a subdomain of its parent's site, for example 'analytics.example.com' next to 'example.com'. Answers that name or link the host count for the sub-brand, not the parent. A leading 'www.' is dropped."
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
 * Renames, relabels, confirms or ignores a brand, or replaces its other names. The daily run keeps these edits; it only adds newly cited domains.
 * @summary Update an AEO brand
 */
export const aeoBrandsPartialUpdateBodyNameMax = 200

export const aeoBrandsPartialUpdateBodyAliasesItemMax = 200

export const aeoBrandsPartialUpdateBodyAliasesMax = 20

export const AeoBrandsPartialUpdateBody = /* @__PURE__ */ zod.object({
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
 * Turns an answer engine on or off for the project, or sets how often it checks each prompt. The next daily run uses the change. Each check on an engine is a paid model call.
 * @summary Update an AEO answer engine
 */
export const aeoEnginesPartialUpdateBodyOptionsOneConsumerInstructionsDefault = false
export const aeoEnginesPartialUpdateBodyOptionsOneUserCountryRegExp = new RegExp('^[A-Za-z]{2}$')

export const AeoEnginesPartialUpdateBody = /* @__PURE__ */ zod.object({
    enabled: zod.boolean().optional().describe("Whether the daily run checks the project's prompts on this engine."),
    frequency: zod
        .enum(['daily', 'every_3_days', 'weekly'])
        .describe('\* `daily` - Daily\n\* `every_3_days` - Every 72 hours\n\* `weekly` - Weekly')
        .optional()
        .describe(
            "'daily' or 'weekly'. Weekly checks each prompt once a week and costs a seventh as much.\n\n\* `daily` - Daily\n\* `every_3_days` - Every 72 hours\n\* `weekly` - Weekly"
        ),
    options: zod
        .object({
            consumer_instructions: zod
                .boolean()
                .default(aeoEnginesPartialUpdateBodyOptionsOneConsumerInstructionsDefault)
                .describe(
                    "Send a fixed instruction to answer as a consumer chat assistant: thorough, well structured, and naming the specific tools that fit a question about software. It names no brand, but answers name more tools, so every brand's mention rate rises."
                ),
            user_country: zod
                .string()
                .regex(aeoEnginesPartialUpdateBodyOptionsOneUserCountryRegExp)
                .nullish()
                .describe(
                    "Two-letter country code (ISO 3166-1) sent as the web search's approximate location, for example 'US'. Null sends no location."
                ),
            search_context_size: zod
                .union([
                    zod
                        .enum(['low', 'medium', 'high'])
                        .describe('\* `low` - Low context\n\* `medium` - Medium context\n\* `high` - High context'),
                    zod.null(),
                ])
                .optional()
                .describe(
                    "How much search context the engine reads per search: 'low', 'medium' or 'high'. Null leaves the provider's default.\n\n\* `low` - Low context\n\* `medium` - Medium context\n\* `high` - High context"
                ),
        })
        .optional()
        .describe(
            "Opt-in request options, replaced as a whole; fields left out are off. Only engines whose 'options' are not null take them."
        ),
})

/**
 * Adds keywords to the project's keyword list. Send many at once. Blank entries and keywords already in the list are skipped and counted. Fails with 400 when the new keywords would take the list past 200.
 * @summary Add AEO keywords
 */
export const aeoKeywordsCreateBodyKeywordsItemMax = 200

export const aeoKeywordsCreateBodyKeywordsMax = 200

export const AeoKeywordsCreateBody = /* @__PURE__ */ zod.object({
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
 * Suggests keywords to add to the project's keyword list. Requires AI data processing approved for the organization. PostHog ranks keywords from the site, the project's tracked prompts and topics, and the web searches the engines ran while answering them, and gives a reason for each. PostHog has no search-volume data: each suggestion only carries how many recent answers searched for it. Nothing is saved: add the keywords you keep with aeo_keywords create. Keywords already in the list and keywords that name the brand are left out. Fails with 400 when the list already holds 200 keywords. Returns a pending job right away; poll GET aeo_keywords/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO keywords
 */
export const aeoKeywordsSuggestBodyDomainMax = 200

export const aeoKeywordsSuggestBodyBrandMax = 200

export const aeoKeywordsSuggestBodyDescriptionMax = 1000

export const aeoKeywordsSuggestBodyCountDefault = 20
export const aeoKeywordsSuggestBodyCountMax = 50

export const AeoKeywordsSuggestBody = /* @__PURE__ */ zod.object({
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
 * Turns a prompt on or off, changes its topic, archives or restores it, or changes its text. A text change adds the next version and makes it current, and current_version moves back to an earlier one. The prompt keeps its id, and past checks are always kept.
 * @summary Update an AEO prompt
 */
export const aeoPromptsPartialUpdateBodyTopicMax = 200

export const aeoPromptsPartialUpdateBodyPromptMax = 2000

export const aeoPromptsPartialUpdateBodyVersionDescriptionMax = 400

export const AeoPromptsPartialUpdateBody = /* @__PURE__ */ zod.object({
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
 * Adds prompts to the project's AEO prompt set, or updates the topic and visibility of prompts that already exist. Existing prompts keep their active state. Prompts whose text matches an archived prompt are skipped. New prompts are saved turned on, so an import that would take the project past its max_active_prompts (see GET aeo_setup/context/) is refused whole with a 400 that says how many more fit, and nothing is saved.
 * @summary Import AEO prompts
 */
export const aeoPromptsBulkImportBodyPromptsItemPromptMax = 10000

export const aeoPromptsBulkImportBodyPromptsItemTopicMax = 200

export const aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMin = 0
export const aeoPromptsBulkImportBodyPromptsItemExternalVisibilityMax = 100

export const aeoPromptsBulkImportBodyPromptsMax = 2000

export const AeoPromptsBulkImportBody = /* @__PURE__ */ zod.object({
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
export const aeoPromptsBulkSetTopicBodyPromptIdsMax = 500

export const aeoPromptsBulkSetTopicBodyTopicMax = 200

export const AeoPromptsBulkSetTopicBody = /* @__PURE__ */ zod.object({
    prompt_ids: zod
        .array(zod.uuid())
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
 * Suggests prompts to track for a site. Requires AI data processing approved for the organization. PostHog reads the site with web search and writes questions a buyer would ask an AI assistant, each labeled with a topic, a circle, a funnel stage and whether it names the brand. Nothing is saved: import the prompts you keep with bulk_import. Prompts the project already tracks are left out. Returns a pending job right away; poll GET aeo_prompts/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO prompts
 */
export const aeoPromptsSuggestBodyDomainMax = 200

export const aeoPromptsSuggestBodyBrandMax = 200

export const aeoPromptsSuggestBodyDescriptionMax = 1000

export const aeoPromptsSuggestBodyCompetitorsItemMax = 200

export const aeoPromptsSuggestBodyCompetitorsMax = 20

export const aeoPromptsSuggestBodyTopicsItemMax = 200

export const aeoPromptsSuggestBodyTopicsMax = 20

export const aeoPromptsSuggestBodyCountDefault = 20
export const aeoPromptsSuggestBodyCountMax = 50

export const AeoPromptsSuggestBody = /* @__PURE__ */ zod.object({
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
 * Moves every prompt of one topic, archived prompts included, to another topic, along with the past checks that ran with it. The first topic is gone afterwards. Prompt versions don't change.
 * @summary Merge two AEO prompt topics
 */
export const aeoPromptsTopicsMergeBodyTopicMax = 200

export const aeoPromptsTopicsMergeBodyIntoTopicMax = 200

export const AeoPromptsTopicsMergeBody = /* @__PURE__ */ zod.object({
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
export const aeoPromptsTopicsRemoveBodyTopicMax = 200

export const AeoPromptsTopicsRemoveBody = /* @__PURE__ */ zod.object({
    topic: zod
        .string()
        .max(aeoPromptsTopicsRemoveBodyTopicMax)
        .describe('The topic to remove. Its prompts are kept and are left with no topic. Letter case is ignored.'),
})

/**
 * Renames a topic on every prompt that has it, archived prompts included, and on the past checks that ran with it, so the reports show its history under the new name. Prompt versions don't change.
 * @summary Rename an AEO prompt topic
 */
export const aeoPromptsTopicsRenameBodyTopicMax = 200

export const aeoPromptsTopicsRenameBodyNewTopicMax = 200

export const AeoPromptsTopicsRenameBody = /* @__PURE__ */ zod.object({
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

export const AeoSetupCreateBody = /* @__PURE__ */ zod.object({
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

export const heatmapCaptureSettingsUpdateBodyUrlAllowlistItemMax = 2000

export const heatmapCaptureSettingsUpdateBodyUrlAllowlistMax = 100

export const HeatmapCaptureSettingsUpdateBody = /* @__PURE__ */ zod.object({
    capture_mode: zod
        .enum(['all', 'url_allowlist'])
        .describe('\* `all` - All URLs\n\* `url_allowlist` - Only listed URLs')
        .optional()
        .describe(
            "Whether to capture heatmap data from every page ('all') or only listed URLs ('url_allowlist').\n\n\* `all` - All URLs\n\* `url_allowlist` - Only listed URLs"
        ),
    url_allowlist: zod
        .array(zod.string().max(heatmapCaptureSettingsUpdateBodyUrlAllowlistItemMax))
        .max(heatmapCaptureSettingsUpdateBodyUrlAllowlistMax)
        .optional()
        .describe('Full http(s) URLs that may send heatmap data. Use \* to match any characters.'),
})

export const heatmapScreenshotSettingsUpdateBodyAllowedHostnamesItemMax = 253

export const heatmapScreenshotSettingsUpdateBodyAllowedHostnamesMax = 100

export const HeatmapScreenshotSettingsUpdateBody = /* @__PURE__ */ zod.object({
    allowed_hostnames: zod
        .array(zod.string().max(heatmapScreenshotSettingsUpdateBodyAllowedHostnamesItemMax))
        .max(heatmapScreenshotSettingsUpdateBodyAllowedHostnamesMax)
        .optional()
        .describe(
            'Exact DNS hostnames approved to receive the screenshot cookie. No URLs, wildcards, or IP addresses.'
        ),
})

/**
 * Create a saved heatmap for a page URL. For type 'screenshot' (the default) this enqueues a headless render of the page at each target width; poll the saved heatmap or its content endpoint until status is 'completed'. Provide 'widths' to control which viewport widths are rendered.
 */
export const savedCreateBodyNameMax = 400

export const savedCreateBodyUrlMax = 2000

export const savedCreateBodyDataUrlOneMax = 2000

export const savedCreateBodyDataUrlTwoMax = 0

export const savedCreateBodyWidthsItemMin = 100
export const savedCreateBodyWidthsItemMax = 3000

export const savedCreateBodyWidthsMax = 16

export const savedCreateBodyTypeDefault = `screenshot`

export const SavedCreateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(savedCreateBodyNameMax).nullish().describe('Human-readable label for the saved heatmap.'),
    url: zod
        .url()
        .max(savedCreateBodyUrlMax)
        .describe('Exact page URL to render and overlay heatmap data on. Wildcards are not allowed.'),
    data_url: zod
        .union([zod.url().max(savedCreateBodyDataUrlOneMax).nullable(), zod.string().max(savedCreateBodyDataUrlTwoMax)])
        .optional()
        .describe("URL whose heatmap data is overlaid on the screenshot. Defaults to 'url' when omitted."),
    widths: zod
        .array(zod.number().min(savedCreateBodyWidthsItemMin).max(savedCreateBodyWidthsItemMax))
        .max(savedCreateBodyWidthsMax)
        .optional()
        .describe(
            'Viewport widths (px, 100-3000) to render the heatmap screenshot at — one render per width. Defaults to [320, 375, 425, 768, 1024, 1440, 1920] when omitted. At most 16 widths.'
        ),
    type: zod
        .enum(['screenshot', 'iframe', 'recording'])
        .describe('\* `screenshot` - Screenshot\n\* `iframe` - Iframe\n\* `recording` - Recording')
        .default(savedCreateBodyTypeDefault)
        .describe(
            "Render mode: 'screenshot' (renders the page headlessly, default), 'iframe', or 'recording'. Only 'screenshot' generates image bytes.\n\n\* `screenshot` - Screenshot\n\* `iframe` - Iframe\n\* `recording` - Recording"
        ),
    deleted: zod.boolean().optional().describe('Set true to soft-delete the saved heatmap.'),
    block_consent_modals: zod
        .boolean()
        .optional()
        .describe(
            "When true, ask the headless browser to dismiss cookie\/consent banners before capturing the screenshot. Off by default: the blocker can stall the render on some sites and time out. Only applies to 'screenshot' heatmaps."
        ),
})

/**
 * Update a saved heatmap (e.g. rename, change widths, or soft-delete via 'deleted'). Changing the URL of a 'screenshot' heatmap triggers a re-render.
 */
export const savedPartialUpdateBodyNameMax = 400

export const savedPartialUpdateBodyUrlMax = 2000

export const savedPartialUpdateBodyDataUrlOneMax = 2000

export const savedPartialUpdateBodyDataUrlTwoMax = 0

export const savedPartialUpdateBodyWidthsItemMin = 100
export const savedPartialUpdateBodyWidthsItemMax = 3000

export const savedPartialUpdateBodyWidthsMax = 16

export const savedPartialUpdateBodyTypeDefault = `screenshot`

export const SavedPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(savedPartialUpdateBodyNameMax)
        .nullish()
        .describe('Human-readable label for the saved heatmap.'),
    url: zod
        .url()
        .max(savedPartialUpdateBodyUrlMax)
        .optional()
        .describe('Exact page URL to render and overlay heatmap data on. Wildcards are not allowed.'),
    data_url: zod
        .union([
            zod.url().max(savedPartialUpdateBodyDataUrlOneMax).nullable(),
            zod.string().max(savedPartialUpdateBodyDataUrlTwoMax),
        ])
        .optional()
        .describe("URL whose heatmap data is overlaid on the screenshot. Defaults to 'url' when omitted."),
    widths: zod
        .array(zod.number().min(savedPartialUpdateBodyWidthsItemMin).max(savedPartialUpdateBodyWidthsItemMax))
        .max(savedPartialUpdateBodyWidthsMax)
        .optional()
        .describe(
            'Viewport widths (px, 100-3000) to render the heatmap screenshot at — one render per width. Defaults to [320, 375, 425, 768, 1024, 1440, 1920] when omitted. At most 16 widths.'
        ),
    type: zod
        .enum(['screenshot', 'iframe', 'recording'])
        .describe('\* `screenshot` - Screenshot\n\* `iframe` - Iframe\n\* `recording` - Recording')
        .default(savedPartialUpdateBodyTypeDefault)
        .describe(
            "Render mode: 'screenshot' (renders the page headlessly, default), 'iframe', or 'recording'. Only 'screenshot' generates image bytes.\n\n\* `screenshot` - Screenshot\n\* `iframe` - Iframe\n\* `recording` - Recording"
        ),
    deleted: zod.boolean().optional().describe('Set true to soft-delete the saved heatmap.'),
    block_consent_modals: zod
        .boolean()
        .optional()
        .describe(
            "When true, ask the headless browser to dismiss cookie\/consent banners before capturing the screenshot. Off by default: the blocker can stall the render on some sites and time out. Only applies to 'screenshot' heatmaps."
        ),
})

/**
 * Persist screenshots captured client-side by the on-page toolbar as a completed screenshot heatmap. No headless render is enqueued: the toolbar runs in the user's authenticated browser, so this is the path for pages behind a login that Browserless cannot reach. Send one 'image'+'width', or 'images'+'widths' parallel arrays to store several viewport widths on one heatmap (the toolbar re-lays out the page at each width and captures it, matching the widths the server renders). The image bytes are stored and served only through the authenticated content endpoint. The optional data URL selects which pages supply the overlay data and defaults to the captured URL.
 */
export const savedCaptureCreateBodyWidthMin = 100
export const savedCaptureCreateBodyWidthMax = 3000

export const savedCaptureCreateBodyImagesMax = 16

export const savedCaptureCreateBodyWidthsItemMin = 100
export const savedCaptureCreateBodyWidthsItemMax = 3000

export const savedCaptureCreateBodyWidthsMax = 16

export const savedCaptureCreateBodyUrlMax = 2000

export const savedCaptureCreateBodyDataUrlOneMax = 2000

export const savedCaptureCreateBodyDataUrlTwoMax = 0

export const savedCaptureCreateBodyNameMax = 400

export const SavedCaptureCreateBody = /* @__PURE__ */ zod.object({
    image: zod
        .url()
        .nullish()
        .describe(
            "Single screenshot of the page, captured client-side by the toolbar (JPEG or PNG). Max 20MB. Pair with 'width'. Use 'images'\/'widths' instead to save several viewport widths on one heatmap."
        ),
    width: zod
        .number()
        .min(savedCaptureCreateBodyWidthMin)
        .max(savedCaptureCreateBodyWidthMax)
        .optional()
        .describe("Viewport width (CSS pixels) the single 'image' was captured at."),
    images: zod
        .array(zod.url())
        .max(savedCaptureCreateBodyImagesMax)
        .optional()
        .describe(
            "One screenshot per viewport width, parallel to 'widths' (same length, same order). Lets a single toolbar capture cover the same viewport widths the server renders. At most 16 widths."
        ),
    widths: zod
        .array(zod.number().min(savedCaptureCreateBodyWidthsItemMin).max(savedCaptureCreateBodyWidthsItemMax))
        .max(savedCaptureCreateBodyWidthsMax)
        .optional()
        .describe("Viewport widths (CSS pixels) the 'images' were captured at, parallel to 'images'."),
    url: zod
        .string()
        .max(savedCaptureCreateBodyUrlMax)
        .describe('Exact page URL the screenshot was captured on. Wildcards are not allowed.'),
    data_url: zod
        .union([
            zod.url().max(savedCaptureCreateBodyDataUrlOneMax),
            zod.string().max(savedCaptureCreateBodyDataUrlTwoMax),
        ])
        .optional()
        .describe(
            'URL or wildcard pattern used to select the heatmap data overlaid on the screenshot. Defaults to the captured page URL when omitted or empty.'
        ),
    name: zod
        .string()
        .max(savedCaptureCreateBodyNameMax)
        .optional()
        .describe('Human-readable label for the saved heatmap. Defaults to the URL when omitted.'),
})

/**
 * Fetch a page URL server-side and report whether it allows being embedded in the live preview iframe, plus the HTTP status it returned. The live preview loads the customer's site directly in their browser, so a site that sends X-Frame-Options or a restrictive frame-ancestors will never render, and a 4xx or 5xx from the site's own host or CDN leaves an empty frame with no explanation. This endpoint makes both cases explainable. The fetch comes from PostHog's own network rather than from the screenshot renderer, so a host that varies its response by IP or user agent can answer this differently than it answers a screenshot render. Settled verdicts are cached briefly, so repeat checks for the same URL do not refetch it.
 * @summary Check whether a page can back a heatmap
 */
export const SavedPreflightCreateBody = /* @__PURE__ */ zod.object({
    url: zod
        .string()
        .describe(
            'Exact page URL to probe. Wildcards are not allowed. This is the URL that would be loaded in the live preview iframe, not the data URL used to look up heatmap events.'
        ),
})

/**
 * Speculatively render a screenshot for a page URL ahead of heatmap creation, so it's ready (or closer to ready) by the time the user reaches the generation screen. Renders a single preview width. Idempotent within a short window: returns the existing in-flight or completed prewarm render for the same URL and consent setting if one exists (200), otherwise starts a new one (201). The result is reused when a heatmap is later created for the same URL.
 */
export const savedPrewarmCreateBodyBlockConsentModalsDefault = false

export const SavedPrewarmCreateBody = /* @__PURE__ */ zod.object({
    url: zod
        .string()
        .describe('Exact page URL to speculatively render ahead of heatmap creation. Wildcards are not allowed.'),
    block_consent_modals: zod
        .boolean()
        .default(savedPrewarmCreateBodyBlockConsentModalsDefault)
        .describe(
            'When true, ask the headless browser to dismiss cookie\/consent banners before capturing. Must match the value used at creation time for the prewarmed render to be reused.'
        ),
})

/**
 * Loads an llms.txt file from a public URL for coverage analysis without saving it.
 * @summary Load an llms.txt file
 */
export const webAnalyticsFetchLlmsTxtBodyUrlMax = 2048

export const WebAnalyticsFetchLlmsTxtBody = /* @__PURE__ */ zod.object({
    url: zod
        .url()
        .max(webAnalyticsFetchLlmsTxtBodyUrlMax)
        .describe('Public HTTP or HTTPS URL of the llms.txt file to load.'),
})

/**
 * Clears a pending celebration for the given track and stage once the client has shown it, so it isn't celebrated again. Idempotent.
 * @summary Acknowledge an achievement celebration
 */
export const webAnalyticsAchievementsAcknowledgeCelebrationBodyStageMax = 5

export const WebAnalyticsAchievementsAcknowledgeCelebrationBody = /* @__PURE__ */ zod.object({
    track_key: zod.string().describe('Track of the celebration being acknowledged.'),
    stage: zod
        .number()
        .min(1)
        .max(webAnalyticsAchievementsAcknowledgeCelebrationBodyStageMax)
        .describe('Stage number being acknowledged, 1-5.'),
})

/**
 * Sets the requesting user's per-project Web analytics achievements preferences.
 * @summary Update Web analytics achievements preferences
 */
export const WebAnalyticsAchievementsUpdatePreferencesBody = /* @__PURE__ */ zod.object({
    achievements_opt_out: zod
        .boolean()
        .describe(
            'When true, the requesting user has hidden the Web analytics achievements gamification UI and suppressed achievement-unlocked notifications for this project. Scoped per (project, user).'
        ),
})

/**
 * Idempotently increments the requesting user's first-party counter for an in-product Web analytics interaction (slicing data, or opening a session recording), which drives the Explorer and Detective achievement tracks.
 * @summary Record a Web analytics interaction
 */
export const WebAnalyticsAchievementsRecordInteractionBody = /* @__PURE__ */ zod.object({
    interaction_kind: zod
        .enum(['data', 'recording'])
        .describe('\* `data` - data\n\* `recording` - recording')
        .describe(
            "Which interaction counter to increment: 'data' (slicing\/filtering the dashboard) or 'recording' (opening a session recording).\n\n\* `data` - data\n\* `recording` - recording"
        ),
})

/**
 * Add one bot rule to the project. A rule combines one or more single-property conditions with AND or OR. A pattern is rejected if it cannot run, because a broken rule would break every query that classifies traffic for the project.
 * @summary Create a custom bot rule
 */
export const webAnalyticsBotRulesCreateBodyCombinerDefault = `AND`
export const webAnalyticsBotRulesCreateBodyItemsItemIdMax = 100

export const WebAnalyticsBotRulesCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .describe(
            'Label reported by the `Bot name` property when the rule matches. Also the operator for a rule on a bot PostHog does not know.'
        ),
    category: zod
        .string()
        .optional()
        .describe(
            "Reported by the `Traffic category` property. Defaults to 'custom'. A built-in category such as ai_crawler or search_crawler relabels the traffic type too."
        ),
    combiner: zod
        .string()
        .default(webAnalyticsBotRulesCreateBodyCombinerDefault)
        .describe(
            "How the conditions combine: 'AND' flags an event only when every condition matches, 'OR' when any one of them does."
        ),
    items: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .max(webAnalyticsBotRulesCreateBodyItemsItemIdMax)
                    .optional()
                    .describe('Stable id for the condition. Generated when omitted.'),
                key: zod
                    .string()
                    .describe(
                        'Event property the condition reads. One of: $raw_user_agent, $ip, $lib, $host, $pathname, $current_url, $browser, $os, $browser_language, $screen_width, $screen_height, $geoip_country_code, $referrer, $referring_domain.'
                    ),
                matcher: zod
                    .string()
                    .describe(
                        "How `pattern` is compared: 'contains' (case-insensitive substring), 'regex' (RE2), 'exact' (case-sensitive equality), or 'cidr' (an IP network range, only valid with the `$ip` property)."
                    ),
                pattern: zod
                    .string()
                    .describe(
                        "Value matched against the property named by `key`. For 'cidr' this is a network range like 192.0.2.0\/24."
                    ),
            })
        )
        .describe('The conditions of this rule. Each one reads a single event property.'),
})

/**
 * Starts a run that researches and drafts content for the selected opportunities.
 * @summary Draft content for opportunities
 */
export const webAnalyticsContentAutopilotOpportunitiesDraftBodyOpportunityIdsMax = 5

export const WebAnalyticsContentAutopilotOpportunitiesDraftBody = /* @__PURE__ */ zod.object({
    profile_id: zod.uuid().describe('Site profile the opportunities belong to.'),
    opportunity_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(webAnalyticsContentAutopilotOpportunitiesDraftBodyOpportunityIdsMax)
        .describe('Opportunities to draft, up to 5 at a time.'),
})

/**
 * Re-reads AI citation checks and updates the site's content opportunities. Makes no model calls.
 * @summary Refresh content opportunities
 */
export const WebAnalyticsContentAutopilotOpportunitiesRefreshBody = /* @__PURE__ */ zod.object({
    profile_id: zod.uuid().describe('Site profile to refresh opportunities for.'),
})

export const webAnalyticsContentAutopilotProfilesCreateBodyNameMax = 255

export const webAnalyticsContentAutopilotProfilesCreateBodyDomainMax = 2048

export const WebAnalyticsContentAutopilotProfilesCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(webAnalyticsContentAutopilotProfilesCreateBodyNameMax)
        .optional()
        .describe('Name used to identify this site in the workspace.'),
    domain: zod
        .url()
        .max(webAnalyticsContentAutopilotProfilesCreateBodyDomainMax)
        .describe('Authorized site origin for this profile.'),
    source_urls: zod
        .array(zod.url())
        .describe('Public sitemap and factual source URLs used to build the site profile.'),
    content_boundaries: zod.array(zod.string()).describe('Same-origin URL path prefixes allowed for research.'),
    brand_rules: zod.array(zod.string()).describe('Brand, terminology, and editorial rules applied to every proposal.'),
    search_console_enabled: zod.boolean().optional().describe('Whether to use connected Google Search Console data.'),
})

export const webAnalyticsContentAutopilotProfilesPartialUpdateBodyNameMax = 255

export const webAnalyticsContentAutopilotProfilesPartialUpdateBodyDomainMax = 2048

export const WebAnalyticsContentAutopilotProfilesPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(webAnalyticsContentAutopilotProfilesPartialUpdateBodyNameMax)
        .optional()
        .describe('Name used to identify this site in the workspace.'),
    domain: zod
        .url()
        .max(webAnalyticsContentAutopilotProfilesPartialUpdateBodyDomainMax)
        .optional()
        .describe('Authorized site origin for this profile.'),
    source_urls: zod
        .array(zod.url())
        .optional()
        .describe('Public sitemap and factual source URLs used to build the site profile.'),
    content_boundaries: zod
        .array(zod.string())
        .optional()
        .describe('Same-origin URL path prefixes allowed for research.'),
    brand_rules: zod
        .array(zod.string())
        .optional()
        .describe('Brand, terminology, and editorial rules applied to every proposal.'),
    search_console_enabled: zod.boolean().optional().describe('Whether to use connected Google Search Console data.'),
})

/**
 * Inspects a public site for its canonical origin, name, and sitemap URLs.
 * @summary Discover content autopilot site settings
 */
export const WebAnalyticsContentAutopilotProfilesDiscoverBody = /* @__PURE__ */ zod.object({
    domain: zod.url().describe('Public site URL to inspect for onboarding defaults.'),
})

/**
 * Saves reviewed Markdown and its structured package without publishing it.
 * @summary Edit a content proposal
 */
export const webAnalyticsContentAutopilotProposalsEditBodyProposedMarkdownMax = 500000

export const WebAnalyticsContentAutopilotProposalsEditBody = /* @__PURE__ */ zod.object({
    proposed_markdown: zod
        .string()
        .max(webAnalyticsContentAutopilotProposalsEditBodyProposedMarkdownMax)
        .describe('Edited Markdown to save for review.'),
    content_package: zod
        .object({
            file_path: zod.string().describe('Repository-relative Markdown or MDX file path.'),
            title: zod.string().describe('Content title.'),
            description: zod.string().describe('Search description or summary.'),
            slug: zod.string().describe('URL slug.'),
            frontmatter: zod
                .array(
                    zod.object({
                        key: zod.string().describe('Frontmatter field name.'),
                        value: zod.string().describe('Serialized frontmatter value.'),
                    })
                )
                .describe('Ordered frontmatter entries.'),
            internal_links: zod
                .array(zod.url())
                .describe('Validated same-origin internal links included in the content.'),
            source_notes: zod.array(zod.string()).describe('Portable source notes included with the export.'),
            json_ld: zod
                .string()
                .optional()
                .describe('JSON-LD structured data to embed in the page, such as an FAQPage document.'),
            llms_txt_line: zod.string().optional().describe('Suggested llms.txt entry for the page.'),
        })
        .describe('Updated structured package to save with the proposal.'),
})

/**
 * Captures the current profile and creates one pending on-demand content research run.
 * @summary Start a content autopilot run
 */
export const WebAnalyticsContentAutopilotRunsStartBody = /* @__PURE__ */ zod.object({
    profile_id: zod.uuid().describe('Site profile to research.'),
})

export const webAnalyticsFilterPresetsCreateBodyNameMax = 400

export const WebAnalyticsFilterPresetsCreateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(webAnalyticsFilterPresetsCreateBodyNameMax),
    description: zod.string().optional(),
    pinned: zod.boolean().optional(),
    deleted: zod.boolean().optional(),
    filters: zod.unknown().optional(),
})

export const webAnalyticsFilterPresetsUpdateBodyNameMax = 400

export const WebAnalyticsFilterPresetsUpdateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(webAnalyticsFilterPresetsUpdateBodyNameMax),
    description: zod.string().optional(),
    pinned: zod.boolean().optional(),
    deleted: zod.boolean().optional(),
    filters: zod.unknown().optional(),
})

export const webAnalyticsFilterPresetsPartialUpdateBodyNameMax = 400

export const WebAnalyticsFilterPresetsPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(webAnalyticsFilterPresetsPartialUpdateBodyNameMax).optional(),
    description: zod.string().optional(),
    pinned: zod.boolean().optional(),
    deleted: zod.boolean().optional(),
    filters: zod.unknown().optional(),
})
