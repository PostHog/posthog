from products.warehouse_sources.sources.sdk import CanonicalDescriptions

_DOCS_API = "https://shapelessai.com/docs/api"

_METRICS_DAY_COLUMNS = {
    "date": "The UTC day.",
    "reach": "Impressions or views gained this day across the posts counted.",
    "engagements": "Reactions, comments and shares gained this day.",
    "posts": "Posts that went live this day.",
}

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "connections": {
        "description": "A social account connected to ShapelessAI. Holds identity only, never tokens.",
        "docs_url": _DOCS_API,
        "columns": {
            "id": "ShapelessAI connection ID.",
            "platform": "Platform of the account, for example `linkedin` or `x`.",
            "handle": "Handle of the account on the platform.",
            "displayName": "Display name of the account on the platform.",
            "avatarUrl": "URL of the account's avatar.",
            "status": "`active`, or `expired` when the platform grant must be renewed.",
            "mode": "`oauth` for an account that can publish, `tracked` for an account added by handle only.",
            "connect": "How the account was connected: oauth, webhook, key, login or bot. Null for a tracked account.",
            "queue": "The account's posting slots and their IANA timezone. Null until the slots are set.",
            "reconnect": "For an expired grant only: the short-lived link that reconnects the account.",
        },
    },
    "posts": {
        "description": (
            "A post on the ShapelessAI calendar: proposed, scheduled, published, handed off or failed. "
            "Canceled posts are not included."
        ),
        "docs_url": "https://shapelessai.com/docs/posts",
        "columns": {
            "id": "ShapelessAI post ID.",
            "connectionId": "Connection the post goes out on.",
            "platform": "Platform of the connection.",
            "postText": "Text of the post.",
            "mediaKeys": "Media keys of the images or videos attached to the post.",
            "scheduledAt": "The slot the post is scheduled for, or went out at.",
            "status": "proposed, scheduled, publishing, published, handoff or failed.",
            "settings": "Platform-specific settings sent with the post.",
            "firstComment": "Text of the first comment under the post.",
            "firstCommentUrl": "Where the first comment landed, once it did.",
            "firstCommentError": "Set when the post published but its first comment did not.",
            "comments": "Every comment under the post, with its outcome.",
            "altText": "Alt text by media key, for the items that have one.",
            "plugs": "The post's plugs and what each did.",
            "publishedLocation": "URL of the post on the platform once it is published.",
            "error": "Why publishing failed, for a failed post.",
            "publishNote": "Set when the post is live but not exactly as sent, with the platform's reason.",
            "metrics": "Latest metrics of a published post.",
            "cover": "What the feed shows before the video plays. Null without a video.",
        },
    },
    "jobs": {
        "description": "A job: a goal handed to the ShapelessAI agent team, with the state of its last run.",
        "docs_url": "https://shapelessai.com/docs/jobs",
        "columns": {
            "id": "ShapelessAI job ID.",
            "title": "Title of the job.",
            "status": "queued, running, idle, failed or stopped.",
            "createdAt": "When the job was created.",
            "updatedAt": "When the job last changed.",
            "createdBy": "Who started the job, for example `agent`.",
            "lastRun": "The last run: its state, how it ended, why it failed or stopped, and when it started and ended.",
        },
    },
    "tags": {
        "description": "A named, coloured label that posts carry.",
        "docs_url": "https://shapelessai.com/docs/posts",
        "columns": {
            "id": "ShapelessAI tag ID.",
            "name": "Tag name.",
            "color": "Tag color.",
        },
    },
    "daily_metrics": {
        "description": "Reach, engagements and posts per UTC day for the whole account.",
        "docs_url": _DOCS_API,
        "columns": _METRICS_DAY_COLUMNS,
    },
    "connection_metrics": {
        "description": "Followers, totals and daily numbers of each connected account over the last 365 days.",
        "docs_url": _DOCS_API,
        "columns": {
            "connectionId": "ShapelessAI connection ID.",
            "platform": "Platform of the account.",
            "handle": "Handle of the account on the platform.",
            "displayName": "Display name of the account on the platform.",
            "status": "`active` or `expired`.",
            "mode": "`oauth` for an account that can publish, `tracked` for an account added by handle only.",
            "followers": "Follower captures in the window: the start reading, one capture per day, and the change.",
            "totals": "Reach, engagements and posts summed over the window.",
            "days": "Reach, engagements and posts for each day of the window.",
        },
    },
}
