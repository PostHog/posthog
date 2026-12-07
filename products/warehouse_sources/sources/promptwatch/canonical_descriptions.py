from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "prompts": {
        "description": "Tracked prompts and their response counts and visibility scores.",
        "docs_url": "https://promptwatch.com/docs/api-reference/prompts/list-prompts",
        "columns": {
            "id": "Unique prompt identifier.",
            "prompt": "Text sent to the model.",
            "llmMonitorId": "Monitor that owns this prompt.",
            "isActive": "Whether the prompt is active.",
            "createdAt": "Time when the prompt was created.",
            "updatedAt": "Time when the prompt was last updated.",
        },
    },
    "responses": {
        "description": "Model answers to tracked prompts, with citations and brand mentions.",
        "docs_url": "https://promptwatch.com/docs/api-reference/responses/list-responses",
        "columns": {
            "id": "Unique response identifier.",
            "content": "Text of the model answer.",
            "model": "Model that produced the answer.",
            "createdAt": "Time when the response was created.",
            "citations": "Sources cited in the answer.",
            "brandMentions": "Brands found in the answer, with metrics for each brand.",
            "visibilityScore": "Brand visibility score for this response.",
        },
    },
    "monitors": {
        "description": "Active project monitors. Visibility and response metrics use the API's default seven-day range.",
        "docs_url": "https://promptwatch.com/docs/api-reference/monitors/list-monitors",
        "columns": {
            "id": "Unique monitor identifier.",
            "name": "Monitor name.",
            "models": "Models selected for this monitor.",
        },
    },
    "tags": {
        "description": "Project tags and the number of prompts that use each tag.",
        "docs_url": "https://promptwatch.com/docs/api-reference/tags/list-tags",
        "columns": {
            "id": "Unique tag identifier.",
            "name": "Tag name.",
            "promptCount": "Number of prompts with this tag.",
        },
    },
    "topics": {
        "description": "Project topics and the number of prompts that use each topic.",
        "docs_url": "https://promptwatch.com/docs/api-reference/topics/list-topics",
        "columns": {
            "id": "Unique topic identifier.",
            "name": "Topic name.",
            "promptCount": "Number of prompts with this topic.",
        },
    },
    "personas": {
        "description": "Audience profiles configured for the project.",
        "docs_url": "https://promptwatch.com/docs/api-reference/personas/list-personas",
        "columns": {
            "id": "Unique persona identifier.",
            "name": "Persona name.",
            "description": "Description of the audience profile.",
        },
    },
    "models": {
        "description": "Language models that Promptwatch supports, including deprecated models.",
        "docs_url": "https://promptwatch.com/docs/api-reference/models/list-models",
        "columns": {
            "id": "Unique model identifier, as used in responses and monitors.",
            "label": "Readable model label.",
            "provider": "Provider identifier, for example openai or anthropic.",
            "providerName": "Readable provider name.",
            "modelName": "Model name.",
            "apiIdentifier": "API identifier for the model.",
            "description": "Model description.",
            "searchEnabled": "Whether search is enabled for this model.",
            "liveSearch": "Whether this model supports live search.",
            "deprecated": "Whether the model is deprecated.",
        },
    },
    "brands": {
        "description": "Brands tracked in the project, with their relation to the project.",
        "docs_url": "https://promptwatch.com/docs/api-reference/brands/list-brands",
        "columns": {
            "id": "Unique brand identifier.",
            "name": "Brand name.",
            "domain": "Brand hostname, when known.",
            "relation": "Relation to the project: SELF, DIRECT_COMPETITOR, OTHER, or IGNORED.",
        },
    },
    "grouped_citations": {
        "description": (
            "Cited URLs over the last 92 days, with citation count, share, and position. "
            "Each sync keeps the 1,000 most cited URLs."
        ),
        "docs_url": "https://promptwatch.com/docs/api-reference/citations/grouped-citations",
        "columns": {
            "urlId": "Unique identifier of the cited URL.",
            "url": "Cited page, with its title, source type, content type, page rank, traffic, and domain metrics.",
            "count": "Number of times this URL was cited.",
            "citationShare": "Percentage of analyzed responses that cite this URL.",
            "avgPosition": "Average citation position, starting at 1.",
            "minPosition": "Best (lowest) citation position.",
            "maxPosition": "Worst (highest) citation position.",
            "models": "Models that cited this URL most often.",
            "totalModels": "Number of models that cited this URL.",
            "providers": "Providers of the models that cited this URL.",
        },
    },
    "visitor_trends": {
        "description": "Daily website visits from AI referrers, with one row for each date and referrer.",
        "docs_url": "https://promptwatch.com/docs/api-reference/analytics/visitor-trends",
        "columns": {
            "date": "Day of the visits, in UTC.",
            "referrer": "AI referrer domain, for example chatgpt.com.",
            "visitors": "Number of visits from this referrer on this day.",
        },
    },
    "query_fanouts": {
        "description": (
            "Tracked prompts with the search queries (fanouts) that AI models ran while they answered each prompt. "
            "One row for each prompt."
        ),
        "docs_url": "https://promptwatch.com/docs/api-reference/query-fanouts/list-query-fanouts",
        "columns": {
            "id": "Unique prompt identifier.",
            "prompt": "Text of the tracked prompt.",
            "type": "Prompt type: ORGANIC, BRAND_SPECIFIC, or COMPETITOR_COMPARISON.",
            "intent": "Prompt intent: BRANDED, INFORMATIONAL, NAVIGATIONAL, COMMERCIAL, or TRANSACTIONAL.",
            "combined_volume": "Combined search volume of the fanout queries.",
            "combined_difficulty": "Combined keyword difficulty of the fanout queries.",
            "fanouts": "Search queries taken from AI responses, each with its text, collection time, and source response.",
        },
    },
    "tracked_pages": {
        "description": "Pages tracked in the page tracker, with citation counts over the last 92 days.",
        "docs_url": "https://promptwatch.com/docs/api-reference/page-tracker/list-tracked-pages",
        "columns": {
            "id": "Unique tracked page identifier.",
            "url": "Canonical page URL.",
            "title": "Page title.",
            "domain_name": "Page domain.",
            "created_at": "Time when the page was added to the tracker.",
            "prompt_count": "Number of distinct prompts that cite this page in the last 92 days.",
            "citation_count": "Number of responses that cite this page in the last 92 days.",
            "last_cited_at": "Time of the most recent citation in the last 92 days.",
        },
    },
    "actions": {
        "description": "Optimization action items for the project. Dismissed action items are not included.",
        "docs_url": "https://promptwatch.com/docs/api-reference/actions/list-action-items",
        "columns": {
            "id": "Unique action item identifier.",
            "project_id": "Project that owns the action item.",
            "type": "Action type, for example CONTENT_GAP, SITE_AUDIT, or CUSTOM.",
            "status": "Action item status: suggested, todo, in_progress, or done.",
            "severity": "Priority: critical, high, medium, or low.",
            "title": "Action item headline.",
            "description": "Action item body.",
            "reasoning": "Evidence for the suggestion.",
            "geo_impact": "Summary of the expected effect on AI visibility.",
            "data": "Payload that depends on the action type.",
            "completed_at": "Time when the action item was completed.",
            "created_at": "Time when the action item was created.",
            "updated_at": "Time when the action item was last updated.",
        },
    },
}
