from typing import NotRequired, TypedDict


class AstronomerParent(TypedDict):
    name: str
    param: str
    column: str


class AstronomerEndpoint(TypedDict):
    path: str
    primary_keys: list[str]
    permission: str
    partition_key: str | None
    data_selector: NotRequired[str]
    parent: NotRequired[AstronomerParent]


BASE_URL = "https://api.astronomer.io/v1/"
PAGE_SIZE = 100
ENDPOINTS: dict[str, AstronomerEndpoint] = {
    "deployments": {
        "path": "deployments",
        "primary_keys": ["id"],
        "permission": "organization.deployments.get",
        "partition_key": "createdAt",
    },
    "deploys": {
        "path": "deployments/{deployment_id}/deploys",
        "primary_keys": ["deploymentId", "id"],
        "permission": "deployment.deploys.get",
        "partition_key": "createdAt",
        "parent": {"name": "deployments", "param": "deployment_id", "column": "deploymentId"},
    },
    "workspaces": {
        "path": "workspaces",
        "primary_keys": ["id"],
        "permission": "organization.workspaces.get",
        "partition_key": "createdAt",
    },
    "clusters": {
        "path": "clusters",
        "primary_keys": ["id"],
        "permission": "organization.clusters.get",
        "partition_key": "createdAt",
    },
    "users": {
        "path": "users",
        "primary_keys": ["id"],
        "permission": "organization.users.get",
        "partition_key": "createdAt",
    },
    "teams": {
        "path": "teams",
        "primary_keys": ["id"],
        "permission": "organization.teams.get",
        "partition_key": "createdAt",
    },
    # The API does not always return createdAt for a team member, so this table has no partition key.
    "team_members": {
        "path": "teams/{team_id}/members",
        "primary_keys": ["teamId", "userId"],
        "permission": "organization.teams.get",
        "partition_key": None,
        "data_selector": "teamMembers",
        "parent": {"name": "teams", "param": "team_id", "column": "teamId"},
    },
}

AUTH_ERROR = "Astronomer rejected the API token. Check that the token is correct and has not expired."
ACCESS_ERROR = "Astronomer denied access. Check the token permissions and the organization ID."
