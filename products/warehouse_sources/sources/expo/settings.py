from datetime import timedelta
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

_BUILD_FIELDS = """
    id
    status
    platform
    distribution
    buildProfile
    appIdentifier
    sdkVersion
    appVersion
    appBuildVersion
    gitCommitHash
    gitCommitMessage
    message
    priority
    createdAt
    updatedAt
    completedAt
    expirationDate
    isForIosSimulator
    error {
      errorCode
      message
    }
    artifacts {
      buildUrl
      applicationArchiveUrl
      buildArtifactsUrl
    }
    initiatingActor {
      id
      displayName
    }
    updateChannel {
      id
      name
    }
    runtime {
      id
      version
    }
    metrics {
      buildWaitTime
      buildQueueTime
      buildDuration
    }
"""

_SUBMISSION_FIELDS = """
    id
    status
    platform
    androidConfig {
      track
      releaseStatus
      rollout
    }
    iosConfig {
      ascAppIdentifier
      appleIdUsername
    }
    error {
      errorCode
      message
    }
"""

_UPDATE_FIELDS = """
    id
    group
    message
    platform
    environment
    createdAt
    updatedAt
    gitCommitHash
    isGitWorkingTreeDirty
    isRollBackToEmbedded
    rolloutPercentage
    rolloutControlUpdate {
      id
    }
    expoGoSDKVersion
    manifestPermalink
    branch {
      id
      name
    }
    runtime {
      id
      version
    }
    actor {
      id
      displayName
    }
"""

_WORKFLOW_RUN_FIELDS = """
    id
    name
    displayTitle
    status
    triggerEventType
    triggeringLabelName
    triggeringSchedule
    requestedGitRef
    gitCommitHash
    gitCommitMessage
    pullRequestNumber
    durationSeconds
    createdAt
    updatedAt
    finalizedAt
    errors {
      title
      message
    }
    actor {
      id
      displayName
    }
    workflow {
      id
      name
      fileName
    }
    retriedWorkflowRun {
      id
    }
    jobs {
      id
      key
      name
      type
      status
      environment
      createdAt
      updatedAt
      errors {
        title
        message
      }
    }
"""

_OBSERVE_ERROR_FIELDS = """
    id
    timestamp
    ingestedAt
    eventName
    kind
    type
    message
    source
    fingerprint
    isFatal
    severityNumber
    severityText
    stacktrace
    body
    sessionId
    appIdentifier
    appVersion
    appBuildNumber
    appUpdateId
    appUpdateMessage
    appEasBuildId
    clientVersion
    expoSdkVersion
    reactNativeVersion
    deviceOs
    deviceOsVersion
    deviceModel
    deviceLanguageTag
    environment
    easClientId
    countryCode
    properties {
      key
      value
      type
    }
"""

_OBSERVE_UPDATE_DOWNLOAD_FIELDS = """
    appUpdateId
    appUpdateMessage
    appVersion
    branchName
    updateGroupId
    platform
    runtimeVersion
    gitCommitHash
    publishedAt
    firstSeenAt
    downloadCount
    medianDownloadTime
    p90DownloadTime
"""

# Expo Observe deletes collected data after 90 days, so a longer window returns nothing more.
OBSERVE_RETENTION = timedelta(days=90)
# Errors are stored on the device and sent on a later flush, so they can arrive days after
# their timestamp. Each incremental run reads this far back again, and merge dedupes on `id`.
# Expo filters only on the device `timestamp`, not on `ingestedAt`, so an error that arrives later
# than the lookback is only read by a full refresh.
OBSERVE_ERRORS_LOOKBACK_SECONDS = int(timedelta(days=3).total_seconds())


@frozen
class ExpoEndpointConfig:
    name: str
    # Fields under `app.byId` that lead to the collection. An offset collection is a list of rows. A
    # cursor collection is a Relay connection, with the rows under `edges[].node`.
    collection_path: tuple[str, ...]
    fields: str
    # `offset` collections return a list of rows. `cursor` collections return a Relay connection.
    pagination: Literal["offset", "cursor"] = "offset"
    # Observe queries require a time range. The source passes one window per sync.
    time_window: bool = False
    # Sorts a cursor collection ascending by this field.
    order_by: Optional[str] = None
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: Optional[str] = None
    sort_mode: Optional[Literal["asc", "desc"]] = None


EXPO_ENDPOINTS: dict[str, ExpoEndpointConfig] = {
    # EAS returns the offset collections newest first and offers no sort argument.
    "builds": ExpoEndpointConfig(
        name="builds",
        collection_path=("builds",),
        fields=_BUILD_FIELDS,
        partition_key="createdAt",
        sort_mode="desc",
    ),
    "submissions": ExpoEndpointConfig(
        name="submissions",
        collection_path=("submissions",),
        fields=_SUBMISSION_FIELDS,
        sort_mode="desc",
    ),
    "updates": ExpoEndpointConfig(
        name="updates",
        collection_path=("updatesPaginated",),
        fields=_UPDATE_FIELDS,
        pagination="cursor",
        partition_key="createdAt",
    ),
    "workflow_runs": ExpoEndpointConfig(
        name="workflow_runs",
        collection_path=("workflowRunsPaginated",),
        fields=_WORKFLOW_RUN_FIELDS,
        pagination="cursor",
        partition_key="createdAt",
    ),
    "observe_errors": ExpoEndpointConfig(
        name="observe_errors",
        collection_path=("observe", "errors", "occurrences"),
        fields=_OBSERVE_ERROR_FIELDS,
        pagination="cursor",
        time_window=True,
        order_by="TIMESTAMP",
        partition_key="timestamp",
        sort_mode="asc",
    ),
    "observe_update_downloads": ExpoEndpointConfig(
        name="observe_update_downloads",
        collection_path=("observe", "easUpdates", "list"),
        fields=_OBSERVE_UPDATE_DOWNLOAD_FIELDS,
        pagination="cursor",
        time_window=True,
        order_by="FIRST_SEEN_AT",
        # Download statistics are grouped per update. `appVersion` is in the key in case Expo
        # splits one update across app versions.
        primary_keys=("appUpdateId", "appVersion"),
    ),
}

ENDPOINTS = tuple(EXPO_ENDPOINTS.keys())

# Only Observe errors take a server-side time filter that sorts by the same field. The other
# collections have no date filter, so they are a full refresh. Update downloads are totals over the
# retention window, which change on every sync, so that table is a full refresh too.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "observe_errors": [
        {
            "label": "timestamp",
            "type": IncrementalFieldType.DateTime,
            "field": "timestamp",
            "field_type": IncrementalFieldType.DateTime,
        }
    ],
}

DEFAULT_INCREMENTAL_LOOKBACK_SECONDS: dict[str, int] = {"observe_errors": OBSERVE_ERRORS_LOOKBACK_SECONDS}

# Observe is a paid add-on that needs the `expo-observe` library, so most projects have no data there
# and some plans reject the query.
SHOULD_SYNC_DEFAULT: dict[str, bool] = {"observe_errors": False, "observe_update_downloads": False}


def _build_cursor_query(config: ExpoEndpointConfig) -> str:
    # The argument shapes follow the types in eas-cli's generated GraphQL schema. They have not been
    # run against a live account.
    variables = "$appId: String!, $first: Int!, $after: String"
    arguments = "first: $first, after: $after"
    if config.time_window:
        variables += ", $startTime: DateTime!, $endTime: DateTime!"
        arguments += ", filter: {startTime: $startTime, endTime: $endTime}"
    if config.order_by:
        arguments += f", orderBy: {{field: {config.order_by}, direction: ASC}}"

    *parents, collection = config.collection_path
    opening = "".join(f"{parent} {{ " for parent in parents)
    closing = " }" * len(parents)
    operation = "".join(part.title() for part in config.name.split("_"))
    return f"""
query PostHogExpo{operation}({variables}) {{
  app {{
    byId(appId: $appId) {{
      id
      {opening}{collection}({arguments}) {{
        pageInfo {{
          hasNextPage
          endCursor
        }}
        edges {{
          node {{
{config.fields}
          }}
        }}
      }}{closing}
    }}
  }}
}}
"""


def build_query(endpoint: str) -> str:
    config = EXPO_ENDPOINTS[endpoint]
    if config.pagination == "cursor":
        return _build_cursor_query(config)

    collection = config.collection_path[0]
    collection_arguments = (
        "filter: {}, offset: $offset, limit: $limit" if endpoint == "submissions" else "offset: $offset, limit: $limit"
    )
    return f"""
query PostHogExpo{collection.title()}($appId: String!, $offset: Int!, $limit: Int!) {{
  app {{
    byId(appId: $appId) {{
      id
      {collection}({collection_arguments}) {{
{config.fields}
      }}
    }}
  }}
}}
"""
