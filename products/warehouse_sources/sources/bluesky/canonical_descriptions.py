"""Canonical, documentation-sourced descriptions for Bluesky (AT Protocol) endpoints and columns.

Sourced from the official Bluesky HTTP API reference (https://docs.bsky.app/docs/category/http-reference).
Keyed by the resource names in `settings.py` `ENDPOINTS`, which match the `ExternalDataSchema.name`
of a synced Bluesky table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "Profile": {
        "description": "The configured account's public Bluesky profile.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-actor-get-profile",
        "columns": {
            "did": "The account's decentralized identifier, a stable, globally unique account id.",
            "handle": "The account's current handle (e.g. jay.bsky.team).",
            "displayName": "The account's display name.",
            "description": "The account's bio text.",
            "avatar": "URL of the account's avatar image.",
            "banner": "URL of the account's profile banner image.",
            "followersCount": "Number of accounts following this account.",
            "followsCount": "Number of accounts this account follows.",
            "postsCount": "Number of posts this account has made.",
            "createdAt": "Time the account was created.",
            "indexedAt": "Time the AppView last indexed this profile.",
        },
    },
    "Posts": {
        "description": "Posts and reposts from the configured account's feed, newest first.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-feed-get-author-feed",
        "columns": {
            "uri": "The post's AT-URI, globally unique across the network.",
            "cid": "The post record's content hash.",
            "author": "The author's profile, embedded in the post.",
            "record": "The raw post record, including its text and creation time.",
            "replyCount": "Number of replies to the post.",
            "repostCount": "Number of reposts of the post.",
            "likeCount": "Number of likes on the post.",
            "quoteCount": "Number of quote posts of the post.",
            "indexedAt": "Time the AppView first indexed the post.",
        },
    },
    "Followers": {
        "description": "Accounts following the configured account.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-graph-get-followers",
        "columns": {
            "did": "The follower's decentralized identifier.",
            "handle": "The follower's current handle.",
            "displayName": "The follower's display name.",
            "description": "The follower's bio text.",
            "createdAt": "Time the follower's account was created.",
            "indexedAt": "Time the AppView last indexed the follower's profile.",
        },
    },
    "Follows": {
        "description": "Accounts the configured account follows.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-graph-get-follows",
        "columns": {
            "did": "The followed account's decentralized identifier.",
            "handle": "The followed account's current handle.",
            "displayName": "The followed account's display name.",
            "description": "The followed account's bio text.",
            "createdAt": "Time the followed account was created.",
            "indexedAt": "Time the AppView last indexed the followed account's profile.",
        },
    },
    "Likes": {
        "description": "Likes on each post in the configured account's feed, one row per liking account.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-feed-get-likes",
        "columns": {
            "post_uri": "AT-URI of the liked post.",
            "actor_did": "Decentralized identifier of the account that liked the post.",
            "actor": "Profile of the account that liked the post.",
            "createdAt": "Time the like record was created, as set by the liking account.",
            "indexedAt": "Time the AppView indexed the like.",
        },
    },
    "Quotes": {
        "description": "Posts that quote a post in the configured account's feed.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-feed-get-quotes",
        "columns": {
            "quoted_post_uri": "AT-URI of the quoted post from the configured account's feed.",
            "uri": "The quote post's AT-URI, globally unique across the network.",
            "cid": "The quote post record's content hash.",
            "author": "Profile of the quote post's author.",
            "record": "The raw quote post record, including its text and creation time.",
            "replyCount": "Number of replies to the quote post.",
            "repostCount": "Number of reposts of the quote post.",
            "likeCount": "Number of likes on the quote post.",
            "quoteCount": "Number of quote posts of the quote post.",
            "indexedAt": "Time the AppView first indexed the quote post.",
        },
    },
    "Reposts": {
        "description": "Accounts that reposted each post in the configured account's feed, one row per reposting account.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-feed-get-reposted-by",
        "columns": {
            "post_uri": "AT-URI of the reposted post.",
            "did": "Decentralized identifier of the account that reposted the post.",
            "handle": "The reposting account's current handle.",
            "displayName": "The reposting account's display name.",
            "description": "The reposting account's bio text.",
            "createdAt": "Time the reposting account was created.",
            "indexedAt": "Time the AppView last indexed the reposting account's profile.",
        },
    },
    "Replies": {
        "description": "Replies in the thread below each post in the configured account's feed, at every depth.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-feed-get-post-thread",
        "columns": {
            "thread_post_uri": "AT-URI of the post from the configured account's feed that the thread was read from.",
            "parent_uri": "AT-URI of the post this reply answers directly.",
            "depth": "Reply level below the feed post: 1 for a direct reply, 2 for a reply to a reply, and so on.",
            "uri": "The reply's AT-URI, globally unique across the network.",
            "cid": "The reply record's content hash.",
            "author": "Profile of the reply's author.",
            "record": "The raw reply record, including its text and creation time.",
            "replyCount": "Number of replies to the reply.",
            "repostCount": "Number of reposts of the reply.",
            "likeCount": "Number of likes on the reply.",
            "quoteCount": "Number of quote posts of the reply.",
            "indexedAt": "Time the AppView first indexed the reply.",
        },
    },
    "Lists": {
        "description": "Lists created by the configured account: curation lists and moderation lists.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-graph-get-lists",
        "columns": {
            "uri": "The list's AT-URI, globally unique across the network.",
            "cid": "The list record's content hash.",
            "creator": "Profile of the account that created the list.",
            "name": "The list's name.",
            "purpose": "What the list is for, e.g. app.bsky.graph.defs#curatelist or app.bsky.graph.defs#modlist.",
            "description": "The list's description text.",
            "avatar": "URL of the list's avatar image.",
            "listItemCount": "Number of accounts on the list.",
            "indexedAt": "Time the AppView indexed the list.",
        },
    },
    "ListMembers": {
        "description": "Accounts on each list created by the configured account, one row per list item.",
        "docs_url": "https://docs.bsky.app/docs/api/app-bsky-graph-get-list",
        "columns": {
            "list_uri": "AT-URI of the list the account is on.",
            "uri": "AT-URI of the list item record that adds the account to the list.",
            "subject": "Profile of the account on the list.",
        },
    },
}
