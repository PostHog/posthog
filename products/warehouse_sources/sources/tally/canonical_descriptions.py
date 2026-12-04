from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "workspaces": {
        "description": "A workspace groups forms and the members who can access them.",
        "docs_url": "https://developers.tally.so/api-reference/endpoint/workspaces/list",
        "columns": {
            "id": "Unique identifier for the workspace.",
            "name": "Name of the workspace.",
            "index": "Position of the workspace in the account's workspace list.",
            "members": "Users who belong to the workspace.",
            "invites": "Pending invitations to join the workspace.",
            "folders": "Folders used to organize the workspace's forms.",
            "createdByUserId": "Identifier of the user who created the workspace.",
            "createdAt": "When the workspace was created.",
            "updatedAt": "When the workspace was last updated.",
        },
    },
    "forms": {
        "description": "A form or survey, including its publication status and submission count.",
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/list",
        "columns": {
            "id": "Unique identifier for the form.",
            "name": "Name of the form.",
            "workspaceId": "Identifier of the workspace the form belongs to.",
            "status": "Publication status of the form: BLANK, DRAFT, PUBLISHED, or DELETED.",
            "numberOfSubmissions": "Number of submissions the form has received.",
            "isClosed": "Whether the form has stopped accepting submissions.",
            "payments": "Payment amounts and currencies configured on the form.",
            "createdAt": "When the form was created.",
            "updatedAt": "When the form was last updated.",
        },
    },
    "questions": {
        "description": (
            "A question in a form. Submission answers are keyed by question id, so this table is "
            "what makes the submissions table readable."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/questions/list",
        "columns": {
            "id": "Unique identifier for the question within its form.",
            "formId": "Identifier of the form the question belongs to.",
            "type": "Block type of the question, such as INPUT_TEXT or MULTIPLE_CHOICE.",
            "title": "Question text shown to respondents.",
            "isTitleModifiedByUser": "Whether the question title was edited rather than left at its default.",
            "isDeleted": "Whether the question has been removed from the form.",
            "numberOfResponses": "Number of responses recorded for this question.",
            "fields": "Individual input fields that make up the question block.",
            "createdAt": "When the question was created.",
            "updatedAt": "When the question was last updated.",
        },
    },
    "folders": {
        "description": "A folder used to organize a workspace's forms. Folders can nest under a parent folder.",
        "docs_url": "https://developers.tally.so/api-reference/endpoint/workspaces/folders/list",
        "columns": {
            "id": "Unique identifier for the folder within its workspace.",
            "name": "Name of the folder.",
            "workspaceId": "Identifier of the workspace the folder belongs to.",
            "parentId": "Identifier of the parent folder, or null for a top-level folder.",
            "createdByUserId": "Identifier of the user who created the folder.",
            "createdAt": "When the folder was created.",
            "updatedAt": "When the folder was last updated.",
        },
    },
    "form_analytics_metrics": {
        "description": (
            "Aggregate performance metrics for a form over its whole history. One row per form, "
            "recomputed on every sync."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/analytics/metrics",
        "columns": {
            "formId": "Identifier of the form the metrics are for.",
            "visits": "Number of visits to the form.",
            "visitDuration": "Average time spent on the form, in seconds.",
            "submissions": "Number of submissions the form received.",
            "uniqueRespondents": "Number of distinct respondents who submitted the form.",
            "totalViews": "Total number of times the form was viewed.",
            "starts": "Number of respondents who began filling in the form.",
            "completions": "Number of respondents who completed the form.",
            "completionDuration": "Average time to complete the form, in seconds.",
            "completionRate": "Share of starts that resulted in a completion.",
        },
    },
    "form_analytics_visits": {
        "description": (
            "Visits to a form over its whole history, one row per form and time bucket. Recomputed on every sync."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/analytics/visits",
        "columns": {
            "form_id": "Identifier of the form the visits are for.",
            "bucket": "Time bucket the counts cover, as Tally returns it.",
            "interval": "Width of each time bucket that Tally chose for the form's history.",
            "total_visits": "Number of visits to the form in the bucket.",
        },
    },
    "form_analytics_submissions": {
        "description": (
            "Completed and partial submissions of a form over its whole history, one row per form and "
            "time bucket. Recomputed on every sync."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/analytics/submissions",
        "columns": {
            "form_id": "Identifier of the form the submissions are for.",
            "bucket": "Time bucket the counts cover, as Tally returns it.",
            "interval": "Width of each time bucket that Tally chose for the form's history.",
            "completed": "Number of completed submissions in the bucket.",
            "partial": "Number of partial submissions in the bucket.",
        },
    },
    "form_analytics_dimensions": {
        "description": (
            "Visitor breakdowns of a form over its whole history, one row per form, dimension and value. "
            "Recomputed on every sync."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/analytics/dimensions",
        "columns": {
            "form_id": "Identifier of the form the breakdown is for.",
            "dimension": "Breakdown the row belongs to: source, browser, os, device, country, city, or language.",
            "value": (
                "Value within the breakdown, such as a browser name or a country. For language, a form "
                "language code such as `nl` or `pt-BR`."
            ),
            "visits": (
                "Count Tally reports for this value. Tally calls the breakdowns visitor breakdowns, but "
                "describes the language breakdown as visits, so this can differ from total_visits."
            ),
        },
    },
    "form_analytics_drop_off": {
        "description": (
            "Per-question drop-off statistics for a form, one row per question block. Tally keeps this data "
            "only from data_available_since, so the counts can cover less than the form's whole history. "
            "Recomputed on every sync."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/analytics/drop-off",
        "columns": {
            "form_id": "Identifier of the form the question belongs to.",
            "block_group_uuid": "Identifier of the question block within the form.",
            "title": "Title of the question.",
            "type": "Type of the question block.",
            "is_required": "Whether the question must be answered.",
            "views": "Number of times the question was viewed.",
            "started_views": "Number of views by respondents who had started the form.",
            "answers": "Number of times the question was answered.",
            "drops": "Number of respondents who left the form at this question.",
            "answer_rate": "Share of views that resulted in an answer.",
            "drop_rate": "Share of views where the respondent left the form.",
            "data_available_since": "When Tally started keeping drop-off data for the form. The counts start here.",
            "has_conditional_logic": (
                "Whether the form has conditional logic, which can skip questions and so changes their drop rates."
            ),
        },
    },
    "submissions": {
        "description": (
            "A single submission of a form, with every answer nested under `responses`. Answers are "
            "keyed by question id, which joins to the questions table."
        ),
        "docs_url": "https://developers.tally.so/api-reference/endpoint/forms/submissions/list",
        "columns": {
            "id": "Unique identifier for the submission within its form.",
            "formId": "Identifier of the form that was submitted.",
            "isCompleted": "Whether the respondent finished the form or left it partially filled in.",
            "submittedAt": "When the submission was recorded.",
            "previewUrl": "Link to a rendered preview of the submission.",
            "pdfUrl": "Link to a PDF export of the submission.",
            "responses": (
                "The answers in this submission. Each carries the question id it answers, the raw "
                "answer, a formatted answer, and the respondent and session identifiers."
            ),
        },
    },
    "webhooks": {
        "description": "A webhook registered on a form to push form events to an external URL.",
        "docs_url": "https://developers.tally.so/api-reference/endpoint/webhooks/get",
        "columns": {
            "id": "Unique identifier for the webhook.",
            "formId": "Identifier of the form the webhook is registered on.",
            "url": "Destination the webhook posts events to.",
            "signingSecret": "Secret used to sign webhook payloads, if one was set.",
            "httpHeaders": "Custom headers sent with each delivery.",
            "eventTypes": "Events the webhook is subscribed to.",
            "externalSubscriber": "Optional identifier of the system that registered the webhook.",
            "isEnabled": "Whether the webhook is currently delivering events.",
            "lastSyncedAt": "When the webhook last delivered successfully.",
            "createdAt": "When the webhook was created.",
            "updatedAt": "When the webhook was last updated.",
        },
    },
}
