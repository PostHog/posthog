"""Canonical, documentation-sourced descriptions for Hugging Face Hub endpoints and columns.

Sourced from the official Hugging Face Hub API reference (https://huggingface.co/docs/hub/api).
Keyed by the endpoint names in `settings.py` `HUGGING_FACE_ENDPOINTS`, which match the
`ExternalDataSchema.name` of a synced Hugging Face table. Columns absent here fall back to LLM
enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields common to every repo kind returned by the list endpoints.
_COMMON_COLUMNS = {
    "id": "Repository identifier in `namespace/name` form (unique across the Hub).",
    "_id": "Internal database identifier for the repository.",
    "author": "The user or organization that owns the repository.",
    "private": "Whether the repository is private.",
    "gated": "Access-gating status of the repository (false, or a gating mode such as 'auto' or 'manual').",
    "likes": "Number of users who have liked the repository.",
    "tags": "Tags attached to the repository (task, library, language, license, etc.).",
    "createdAt": "Time at which the repository was created.",
    "lastModified": "Time at which the repository was last modified.",
    "sha": "Commit SHA of the current main revision.",
}

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "models": {
        "description": "A model repository on the Hugging Face Hub, owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/api#get-apimodels",
        "columns": {
            **_COMMON_COLUMNS,
            "modelId": "Alias of `id`; the model repository identifier.",
            "downloads": "Number of downloads of the model in the last 30 days.",
            "pipeline_tag": "The primary task the model is for (e.g. text-generation, image-classification).",
            "library_name": "The library the model is compatible with (e.g. transformers, diffusers).",
            "trendingScore": "Score used to rank trending models.",
            "siblings": "The files that make up the model repository.",
        },
    },
    "datasets": {
        "description": "A dataset repository on the Hugging Face Hub, owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/api#get-apidatasets",
        "columns": {
            **_COMMON_COLUMNS,
            "downloads": "Number of downloads of the dataset in the last 30 days.",
            "disabled": "Whether the dataset has been disabled.",
            "key": "Internal search/relevance key for the dataset.",
        },
    },
    "spaces": {
        "description": "A Space (hosted app) repository on the Hugging Face Hub, owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/api#get-apispaces",
        "columns": {
            **_COMMON_COLUMNS,
            "sdk": "The SDK the Space runs on (e.g. gradio, streamlit, docker, static).",
        },
    },
    "discussions": {
        "description": "A discussion or pull request on a model, dataset, or Space repository owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/repositories-pull-requests-discussions",
        "columns": {
            "num": "Number of the discussion, unique within its repository.",
            "repo_type": "Kind of repository the discussion belongs to (model, dataset, or space).",
            "repo_name": "Repository identifier in `namespace/name` form.",
            "repo": "The repository the discussion belongs to.",
            "title": "Title of the discussion.",
            "status": "Status of the discussion (open, closed, merged, or draft).",
            "isPullRequest": "Whether the discussion is a pull request.",
            "author": "The user or organization that opened the discussion.",
            "createdAt": "Time at which the discussion was opened.",
            "numComments": "Number of comments on the discussion.",
            "numReactionUsers": "Number of users who reacted to the discussion.",
            "topReactions": "The most used reactions on the discussion.",
            "pinned": "Whether the discussion is pinned on the repository.",
            "repoOwner": "The owner of the repository and its relation to the discussion.",
        },
    },
    "commits": {
        "description": "A commit on the main branch of a model, dataset, or Space repository owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/api",
        "columns": {
            "id": "Commit SHA, unique within its repository.",
            "repo_type": "Kind of repository the commit belongs to (model, dataset, or space).",
            "repo_name": "Repository identifier in `namespace/name` form.",
            "title": "Title (first line) of the commit message.",
            "message": "Body of the commit message.",
            "authors": "The users who authored the commit.",
            "date": "Time at which the commit was made.",
        },
    },
    "refs": {
        "description": "A git ref (branch, tag, conversion ref, or pull request ref) of a model, dataset, or Space repository owned by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/hub/api",
        "columns": {
            "repo_type": "Kind of repository the ref belongs to (model, dataset, or space).",
            "repo_name": "Repository identifier in `namespace/name` form.",
            "ref_type": "Kind of ref: branch, tag, convert (a Hub-generated conversion such as parquet), or pull_request.",
            "name": "Short ref name (e.g. `main`, `v1.0`, or the pull request number).",
            "ref": "Full git ref (e.g. `refs/heads/main`, `refs/tags/v1.0`, `refs/pr/3`).",
            "targetCommit": "SHA of the commit the ref points to.",
        },
    },
    "jobs": {
        "description": "A compute job run on Hugging Face Jobs infrastructure by the connected namespace.",
        "docs_url": "https://huggingface.co/docs/huggingface_hub/guides/jobs",
        "columns": {
            "id": "Unique identifier of the job.",
            "createdAt": "Time at which the job was created.",
            "startedAt": "Time at which the job started running.",
            "finishedAt": "Time at which the job finished.",
            "status": "Current status of the job, with its stage (SCHEDULING, RUNNING, COMPLETED, ERROR, CANCELED, or DELETED) and message.",
            "flavor": "Hardware flavor the job runs on (e.g. cpu-basic, a10g-small, h200).",
            "arch": "CPU architecture of the job (amd64 or arm64).",
            "dockerImage": "Docker image the job runs, when it runs an image.",
            "spaceId": "Space whose image the job runs, when it runs a Space.",
            "command": "Command the job runs.",
            "arguments": "Arguments passed to the command.",
            "timeout": "Maximum run time of the job, in seconds.",
            "durations": "Time spent scheduling and running the job, and in total, in seconds.",
            "secrets": "Names of the secrets passed to the job. Values are not returned.",
            "labels": "Key-value labels attached to the job.",
            "owner": "The user or organization that owns the job.",
            "createdBy": "The user who created the job.",
            "initiator": "What started the job: a user, a scheduled job, or a duplicated job.",
        },
    },
    "organization_members": {
        "description": "A member of the connected organization. Empty when the namespace is a user.",
        "docs_url": "https://huggingface.co/docs/hub/organizations",
        "columns": {
            "_id": "Internal identifier of the user.",
            "user": "Username of the member.",
            "fullname": "Display name of the member.",
            "avatarUrl": "URL of the member's avatar image.",
            "isPro": "Whether the member has a PRO subscription.",
            "type": "Account type of the member (always user).",
            "role": "Role of the member in the organization (admin, write, contributor, read, or no_access).",
            "resourceGroups": "Resource groups of the organization the member belongs to, with the member's role in each.",
            "twoFaEnabled": "Whether the member has two-factor authentication turned on.",
            "isExternalCollaborator": "Whether the member is an external collaborator rather than a full member.",
        },
    },
    "collections": {
        "description": "A collection owned by the connected namespace, grouping models, datasets, Spaces, and papers.",
        "docs_url": "https://huggingface.co/docs/hub/collections",
        "columns": {
            "slug": "Collection identifier in `namespace/title-id` form (unique across the Hub).",
            "title": "Title of the collection.",
            "description": "Description of the collection.",
            "owner": "The user or organization that owns the collection.",
            "items": "The models, datasets, Spaces, and papers in the collection.",
            "lastUpdated": "Time at which the collection was last updated.",
            "private": "Whether the collection is private.",
            "upvotes": "Number of upvotes on the collection.",
            "theme": "Display color theme of the collection.",
            "gating": "Access-gating status applied to the collection's items.",
        },
    },
    "likes": {
        "description": "A repository liked by the connected user. Empty when the namespace is an organization.",
        "docs_url": "https://huggingface.co/docs/hub/api",
        "columns": {
            "repo_type": "Kind of liked repository (model, dataset, or space).",
            "repo_name": "Liked repository identifier in `namespace/name` form.",
            "repo": "The liked repository.",
            "createdAt": "Time at which the user liked the repository.",
        },
    },
    "model_tags": {
        "description": "Lookup of the tags that can appear on model repositories, grouped by tag type.",
        "docs_url": "https://huggingface.co/docs/hub/api",
        "columns": {
            "id": "Tag string as it appears in a model's `tags`.",
            "label": "Human-readable label of the tag.",
            "type": "Tag type (e.g. pipeline_tag, library, language, license).",
            "subType": "Optional subdivision of the tag type.",
        },
    },
    "dataset_tags": {
        "description": "Lookup of the tags that can appear on dataset repositories, grouped by tag type.",
        "docs_url": "https://huggingface.co/docs/hub/api",
        "columns": {
            "id": "Tag string as it appears in a dataset's `tags`.",
            "label": "Human-readable label of the tag.",
            "type": "Tag type (e.g. task_categories, modality, format, license).",
            "subType": "Optional subdivision of the tag type.",
        },
    },
}
