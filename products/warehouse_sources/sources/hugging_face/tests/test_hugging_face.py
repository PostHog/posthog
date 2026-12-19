from typing import Any

from parameterized import parameterized
from requests import HTTPError

from products.warehouse_sources.sources.hugging_face._config import HuggingFaceSourceConfig
from products.warehouse_sources.sources.hugging_face.hugging_face import (
    HUGGING_FACE_BASE_URL,
    _build_initial_params,
    validate_credentials,
)
from products.warehouse_sources.sources.hugging_face.settings import HUGGING_FACE_ENDPOINTS
from products.warehouse_sources.sources.hugging_face.source import HuggingFaceSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, route, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(HuggingFaceSource(), HuggingFaceSourceConfig(api_token="hf_token", author="acme"))


def _discussion(repo: str, repo_type: str, num: int) -> dict[str, Any]:
    return {"num": num, "repo": {"name": repo, "type": repo_type}, "createdAt": "2024-01-01T00:00:00.000Z"}


def _commit(sha: str) -> dict[str, Any]:
    return {
        "id": sha,
        "title": f"commit {sha}",
        "message": "",
        "authors": [{"user": "alice"}],
        "date": "2024-01-01T00:00:00.000Z",
    }


class TestBuildInitialParams:
    @parameterized.expand(
        [("models", "author"), ("datasets", "author"), ("spaces", "author"), ("collections", "owner")]
    )
    def test_every_endpoint_is_scoped_to_author(self, endpoint: str, param: str) -> None:
        params = _build_initial_params(HUGGING_FACE_ENDPOINTS[endpoint], author="acme")
        assert params[param] == "acme"


class TestLikes:
    def test_follows_next_link_past_empty_page_and_flattens_repo(self) -> None:
        # The Hub filters likes after paging, so an empty page can still carry a next link.
        page2 = "https://huggingface.co/api/users/acme/likes?cursor=2"
        page3 = "https://huggingface.co/api/users/acme/likes?cursor=3"
        result = _driver().run(
            "likes",
            [
                ScriptedResponse(json=[], headers={"Link": f'<{page2}>; rel="next"'}),
                ScriptedResponse(
                    json=[{"createdAt": "2024-01-01T00:00:00.000Z", "repo": {"name": "x/y", "type": "model"}}],
                    headers={"Link": f'<{page3}>; rel="next"'},
                ),
                ScriptedResponse(
                    json=[{"createdAt": "2024-01-02T00:00:00.000Z", "repo": {"name": "x/y", "type": "dataset"}}]
                ),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/users/acme/likes"] * 3
        assert result.params("cursor") == [None, "2", "3"]
        assert result.requests[0].origin == HUGGING_FACE_BASE_URL
        assert [(row["repo_type"], row["repo_name"]) for row in result.rows] == [
            ("model", "x/y"),
            ("dataset", "x/y"),
        ]


class TestTags:
    @parameterized.expand([("model_tags", "/api/models-tags-by-type"), ("dataset_tags", "/api/datasets-tags-by-type")])
    def test_flattens_tags_grouped_by_type(self, endpoint: str, path: str) -> None:
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(
                    json={
                        "library": [{"id": "pytorch", "label": "PyTorch", "type": "library"}],
                        "license": [
                            {"id": "license:mit", "label": "mit", "type": "license"},
                            {"id": "license:apache-2.0", "label": "apache-2.0", "type": "license"},
                        ],
                    }
                )
            ],
        )

        assert result.raised is None
        assert result.paths == [path]
        assert [(row["type"], row["id"]) for row in result.rows] == [
            ("library", "pytorch"),
            ("license", "license:mit"),
            ("license", "license:apache-2.0"),
        ]


class TestDiscussions:
    def _routes(self) -> dict[str, list[ScriptedResponse]]:
        return {
            "/api/models": [ScriptedResponse(json=[{"id": "acme/m1"}, {"id": "acme/m2"}])],
            "/api/datasets": [ScriptedResponse(json=[{"id": "acme/d1"}])],
            "/api/spaces": [ScriptedResponse(json=[])],
            "/api/models/acme/m1/discussions": [
                ScriptedResponse(
                    json={
                        "discussions": [_discussion("acme/m1", "model", 3), _discussion("acme/m1", "model", 2)],
                        "count": 3,
                        "start": 0,
                    }
                ),
                ScriptedResponse(json={"discussions": [_discussion("acme/m1", "model", 1)], "count": 3, "start": 2}),
            ],
            "/api/models/acme/m2/discussions": [
                ScriptedResponse(json={"error": "Discussions are disabled for this repo"}, status=403)
            ],
            "/api/datasets/acme/d1/discussions": [
                ScriptedResponse(json={"discussions": [_discussion("acme/d1", "dataset", 1)], "count": 1, "start": 0})
            ],
        }

    def test_fans_out_over_every_repo_kind(self) -> None:
        result = _driver().run("discussions", route(self._routes()))

        assert result.raised is None
        assert [(row["repo_type"], row["repo_name"], row["num"]) for row in result.rows] == [
            ("model", "acme/m1", 3),
            ("model", "acme/m1", 2),
            ("model", "acme/m1", 1),
            ("dataset", "acme/d1", 1),
        ]
        # Pagination stops at the reported count, so no repo pays a trailing empty-page request.
        sent = [(request.path, request.param("p")) for request in result.requests]
        assert {path for path, _page in sent} == set(self._routes())
        assert ("/api/models/acme/m1/discussions", "0") in sent
        assert ("/api/models/acme/m1/discussions", "1") in sent
        assert ("/api/models/acme/m1/discussions", "2") not in sent
        assert ("/api/datasets/acme/d1/discussions", "1") not in sent


class TestCommits:
    def test_fans_out_over_every_repo_kind_and_tags_rows_with_their_repo(self) -> None:
        page2 = "https://huggingface.co/api/models/acme/m1/commits/main?p=1&limit=1000"
        routes = {
            "/api/models": [ScriptedResponse(json=[{"id": "acme/m1"}, {"id": "acme/gone"}])],
            "/api/datasets": [ScriptedResponse(json=[])],
            "/api/spaces": [ScriptedResponse(json=[{"id": "acme/s1"}])],
            "/api/models/acme/m1/commits/main": [
                ScriptedResponse(json=[_commit("c2"), _commit("c1")], headers={"Link": f'<{page2}>; rel="next"'}),
                ScriptedResponse(json=[_commit("c0")]),
            ],
            # A repo deleted between the listing and its commits fetch.
            "/api/models/acme/gone/commits/main": [ScriptedResponse(json={"error": "not found"}, status=404)],
            "/api/spaces/acme/s1/commits/main": [ScriptedResponse(json=[_commit("c1")])],
        }

        result = _driver().run("commits", route(routes))

        assert result.raised is None
        assert [(row["repo_type"], row["repo_name"], row["id"]) for row in result.rows] == [
            ("model", "acme/m1", "c2"),
            ("model", "acme/m1", "c1"),
            ("model", "acme/m1", "c0"),
            ("space", "acme/s1", "c1"),
        ]
        assert not any(key.startswith("_repos_") for row in result.rows for key in row)
        commit_requests = [request for request in result.requests if "/commits/" in request.path]
        assert [request.param("p") for request in commit_requests if request.path.endswith("m1/commits/main")] == [
            None,
            "1",
        ]
        assert {request.param("limit") for request in commit_requests} == {"1000"}
        assert result.response is not None
        assert result.response.primary_keys == ["repo_type", "repo_name", "id"]


class TestRefs:
    def test_fans_out_and_splits_refs_grouped_by_kind(self) -> None:
        def ref(name: str, ref: str) -> dict[str, str]:
            return {"name": name, "ref": ref, "targetCommit": f"sha-{name}"}

        routes = {
            "/api/models": [ScriptedResponse(json=[{"id": "acme/m1"}, {"id": "acme/gone"}])],
            "/api/datasets": [ScriptedResponse(json=[{"id": "acme/d1"}])],
            "/api/spaces": [ScriptedResponse(json=[])],
            "/api/models/acme/m1/refs": [
                ScriptedResponse(
                    json={
                        "branches": [ref("main", "refs/heads/main")],
                        "tags": [ref("v1", "refs/tags/v1")],
                        "converts": [],
                        "pullRequests": [ref("3", "refs/pr/3")],
                    }
                )
            ],
            "/api/models/acme/gone/refs": [ScriptedResponse(json={"error": "not found"}, status=404)],
            "/api/datasets/acme/d1/refs": [
                ScriptedResponse(
                    json={
                        "branches": [ref("main", "refs/heads/main")],
                        "tags": [],
                        "converts": [ref("parquet", "refs/convert/parquet")],
                    }
                )
            ],
        }

        result = _driver().run("refs", route(routes))

        assert result.raised is None
        assert [(row["repo_type"], row["repo_name"], row["ref_type"], row["ref"]) for row in result.rows] == [
            ("model", "acme/m1", "branch", "refs/heads/main"),
            ("model", "acme/m1", "tag", "refs/tags/v1"),
            ("model", "acme/m1", "pull_request", "refs/pr/3"),
            ("dataset", "acme/d1", "branch", "refs/heads/main"),
            ("dataset", "acme/d1", "convert", "refs/convert/parquet"),
        ]
        assert not any(key.startswith("_repos_") for row in result.rows for key in row)
        ref_requests = [request for request in result.requests if request.path.endswith("/refs")]
        assert {request.param("include_prs") for request in ref_requests} == {"1"}


class TestJobs:
    def test_walks_cursor_pages_and_drops_environment_values(self) -> None:
        def job(job_id: str) -> dict[str, Any]:
            return {
                "id": job_id,
                "createdAt": "2026-01-01T00:00:00.000Z",
                "flavor": "cpu-basic",
                "environment": {"API_KEY": "plain-value"},
                "secrets": ["HF_TOKEN"],
                "status": {"stage": "COMPLETED", "message": None},
            }

        result = _driver().run(
            "jobs",
            [
                ScriptedResponse(
                    json=[job("j1")],
                    headers={"Link": '<https://huggingface.co/api/jobs/acme?cursor=c1>; rel="next"'},
                ),
                ScriptedResponse(json=[job("j2")]),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/jobs/acme"] * 2
        assert result.params("cursor") == [None, "c1"]
        assert [row["id"] for row in result.rows] == ["j1", "j2"]
        assert all("environment" not in row and row["secrets"] == ["HF_TOKEN"] for row in result.rows)


class TestOrganizationMembers:
    @parameterized.expand(
        [
            (
                "organization_walks_cursor_pages",
                [
                    ScriptedResponse(
                        json=[{"_id": "u1", "user": "alice"}],
                        headers={
                            "Link": '<https://huggingface.co/api/organizations/acme/members?cursor=u1&limit=1000>; rel="next"'
                        },
                    ),
                    ScriptedResponse(json=[{"_id": "u2", "user": "bob"}]),
                ],
                [None, "u1"],
                ["u1", "u2"],
            ),
            (
                "user_namespace_answers_404",
                [ScriptedResponse(json={"error": "Sorry, we can't find the page you are looking for."}, status=404)],
                [None],
                [],
            ),
        ]
    )
    def test_members(
        self,
        _name: str,
        responses: list[ScriptedResponse],
        expected_cursors: list[str | None],
        expected_ids: list[str],
    ) -> None:
        result = _driver().run("organization_members", responses)

        assert result.raised is None
        assert result.paths == ["/api/organizations/acme/members"] * len(responses)
        assert result.params("cursor") == expected_cursors
        assert [row["_id"] for row in result.rows] == expected_ids


class TestRetries:
    def test_unauthorized_raises_http_error(self) -> None:
        result = _driver().run("models", [ScriptedResponse(json={"error": "unauthorized"}, status=401)])

        assert isinstance(result.raised, HTTPError)


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, True),
        ]
    )
    def test_status_maps_to_bool(self, _name: str, status_code: int, expected: bool) -> None:
        with scripted_network([ScriptedResponse(status=status_code)]) as network:
            assert validate_credentials("hf_token") is expected

        assert network.requests_log[0].path == "/api/whoami-v2"
        assert network.requests_log[0].headers["authorization"] == "Bearer hf_token"


class TestHuggingFaceSourceResponse:
    @parameterized.expand([("models",), ("datasets",), ("spaces",)])
    def test_source_response_shape(self, endpoint: str) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=[])])

        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == ["id"]
        assert result.response.partition_mode == "datetime"
        assert result.response.partition_keys == ["createdAt"]
