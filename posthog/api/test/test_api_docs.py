import os
import re
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest import mock

from django.urls import URLPattern, path, re_path

from drf_spectacular.generators import SchemaGenerator
from parameterized import parameterized
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import extend_schema
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin


class _XInternalMarkerSerializer(serializers.Serializer):
    ok = serializers.BooleanField(help_text="Always true.")


class _XInternalMarkerViewSet(viewsets.ViewSet):
    scope_object = "project"

    @extend_schema(responses={200: _XInternalMarkerSerializer}, extensions={"x-internal": True})
    def list(self, request: Request) -> Response:
        return Response({"ok": True})


def _thing_viewset(operation_id: str, *, org_paths_are_not_duplicates: bool) -> type[viewsets.ViewSet]:
    class ThingViewSet(viewsets.ViewSet):
        scope_object = "project"
        schema_org_paths_are_not_duplicates = org_paths_are_not_duplicates

        @extend_schema(operation_id=operation_id, responses={200: _XInternalMarkerSerializer})
        def list(self, request: Request) -> Response:
            return Response({"ok": True})

    return ThingViewSet


@extend_schema(responses={200: _XInternalMarkerSerializer}, extensions={"x-internal": True})
class _XInternalClassMarkerViewSet(viewsets.ViewSet):
    scope_object = "project"

    def list(self, request: Request) -> Response:
        return Response({"ok": True})

    @extend_schema(description="Marker action with its own schema annotation.")
    @action(detail=False, methods=["GET"])
    def summary(self, request: Request) -> Response:
        return Response({"ok": True})


class _RequestDependentScopesViewSet(viewsets.ViewSet):
    scope_object = "project"
    request_dependent_scope_actions = frozenset({"retrieve"})

    @extend_schema(responses={200: _XInternalMarkerSerializer})
    def list(self, request: Request) -> Response:
        return Response({"ok": True})

    @extend_schema(responses={200: _XInternalMarkerSerializer}, extensions={"x-product": "core"})
    def retrieve(self, request: Request, id: str) -> Response:
        return Response({"ok": True})


_UUID_SCHEMA = {"type": "string", "format": "uuid"}


class _TypedPathViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "project"
    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this thing."),
        "number": int,
        "parent_id": UUID,
    }

    @extend_schema(responses={200: _XInternalMarkerSerializer})
    def list(self, request: Request, **kwargs: Any) -> Response:
        return Response({"ok": True})

    @extend_schema(responses={200: _XInternalMarkerSerializer})
    def retrieve(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        return Response({"ok": True})

    @extend_schema(responses={200: _XInternalMarkerSerializer})
    @action(detail=True, methods=["GET"], url_path=r"numbers/(?P<number>[^/]+)")
    def numbers(self, request: Request, pk: UUID, number: int, **kwargs: Any) -> Response:
        return Response({"ok": True})


def _ordered_viewset(docs_order: int | None) -> type[viewsets.ViewSet]:
    class OrderedViewSet(viewsets.ViewSet):
        scope_object = "project"
        schema_docs_order = docs_order

        @extend_schema(responses={200: _XInternalMarkerSerializer})
        def list(self, request: Request, **kwargs: Any) -> Response:
            return Response({"ok": True})

    return OrderedViewSet


def _swagger_tagged_viewset(swagger_tag: str | list[str]) -> type[viewsets.ViewSet]:
    @extend_schema(extensions={"x-swagger-tag": swagger_tag})
    class SwaggerTaggedViewSet(viewsets.ViewSet):
        scope_object = "project"

        @extend_schema(responses={200: _XInternalMarkerSerializer})
        def list(self, request: Request, **kwargs: Any) -> Response:
            return Response({"ok": True})

    return SwaggerTaggedViewSet


class TestAPIDocsSchema(APIBaseTest):
    def _served_schema(self) -> dict[str, Any]:
        response = self.client.get("/api/schema/?format=json")
        assert response.status_code == 200
        return response.json()

    @parameterized.expand([("duplicate", False, True), ("not_a_duplicate", True, False)])
    def test_org_path_sharing_a_project_suffix(self, _name: str, opted_out: bool, deprecated: bool) -> None:
        org_view = _thing_viewset("thing_list", org_paths_are_not_duplicates=opted_out)
        project_view = _thing_viewset("project_thing_list", org_paths_are_not_duplicates=False)
        patterns = [
            path("api/organizations/<str:parent_lookup_organization_id>/thing/", org_view.as_view({"get": "list"})),
            path("api/projects/<str:parent_lookup_team_id>/thing/", project_view.as_view({"get": "list"})),
        ]

        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)

        operation = schema["paths"]["/api/organizations/{organization_id}/thing/"]["get"]
        assert operation.get("deprecated", False) is deprecated
        assert operation["operationId"] == ("org_thing_list" if deprecated else "thing_list")

    def test_docs_order_sorts_operations_within_their_path_prefix(self) -> None:
        routes = [
            ("api/projects/<str:parent_lookup_team_id>/messages/", None),
            ("api/projects/<str:parent_lookup_team_id>/messaging/attachments/", 2),
            ("api/projects/<str:parent_lookup_team_id>/messaging/send/", 1),
            ("api/projects/<str:parent_lookup_team_id>/messaging_templates/", None),
        ]
        patterns = [path(route, _ordered_viewset(order).as_view({"get": "list"})) for route, order in routes]

        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)

        assert list(schema["paths"]) == [
            "/api/projects/{project_id}/messages/",
            "/api/projects/{project_id}/messaging/send/",
            "/api/projects/{project_id}/messaging/attachments/",
            "/api/projects/{project_id}/messaging_templates/",
        ]

    @parameterized.expand([("one_tag", "workflows"), ("tag_list", ["workflows", "broadcasts"])])
    def test_x_swagger_tag_replaces_the_path_tag(self, _name: str, swagger_tag: str | list[str]) -> None:
        view = _swagger_tagged_viewset(swagger_tag)
        patterns = [path("api/projects/<str:parent_lookup_team_id>/hog_flows/", view.as_view({"get": "list"}))]

        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)

        tags = schema["paths"]["/api/projects/{project_id}/hog_flows/"]["get"]["tags"]
        assert tags == (swagger_tag if isinstance(swagger_tag, list) else [swagger_tag])

    def test_retired_project_environments_route_is_not_in_schema(self) -> None:
        self.client.logout()

        paths = self._served_schema()["paths"]
        # The route 403s every request. Its viewset inherits every TeamViewSet action, so a hidden
        # viewset is the only thing keeping those actions out of the generated types and MCP tools
        assert not [p for p in paths if re.match(r"^/api/projects/[^/]+/environments/", p)]
        # The same action survives under the live project route
        assert any(p.endswith("/tracing_config/") for p in paths)

    @parameterized.expand(
        [
            (
                "method_annotation",
                [path("api/x_internal_marker/", _XInternalMarkerViewSet.as_view({"get": "list"}))],
            ),
            (
                "class_annotation_reaches_annotated_action",
                [
                    path("api/x_internal_class_marker/", _XInternalClassMarkerViewSet.as_view({"get": "list"})),
                    path(
                        "api/x_internal_class_marker/summary/",
                        _XInternalClassMarkerViewSet.as_view({"get": "summary"}),
                    ),
                ],
            ),
        ]
    )
    def test_x_internal_operations_are_only_in_the_codegen_schema(self, _name: str, patterns: list[URLPattern]) -> None:
        expected_paths = sorted(f"/{pattern.pattern}" for pattern in patterns)

        served_schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)
        assert sorted(served_schema["paths"]) == []

        codegen_env = {"OPENAPI_INCLUDE_INTERNAL": "1", "OPENAPI_MOCK_INTERNAL_API_SECRET": "1"}
        with mock.patch.dict(os.environ, codegen_env):
            codegen_schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)
        assert sorted(codegen_schema["paths"]) == expected_paths

    def test_request_dependent_scope_marker_covers_only_listed_actions(self) -> None:
        patterns = [
            path("api/request_dependent/", _RequestDependentScopesViewSet.as_view({"get": "list"})),
            path("api/request_dependent/<str:id>/", _RequestDependentScopesViewSet.as_view({"get": "retrieve"})),
        ]

        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)

        assert "x-request-dependent-scopes" not in schema["paths"]["/api/request_dependent/"]["get"]
        assert schema["paths"]["/api/request_dependent/{id}/"]["get"]["x-request-dependent-scopes"] is True

    @parameterized.expand(
        [
            ("collection_has_none", "/api/typed/", {}),
            ("described_id", "/api/typed/{id}/", {"id": (_UUID_SCHEMA, "A UUID string identifying this thing.")}),
            (
                "second_capture",
                "/api/typed/{id}/numbers/{number}/",
                {"id": (_UUID_SCHEMA, "A UUID string identifying this thing."), "number": ({"type": "integer"}, None)},
            ),
            ("parent_lookup", "/api/parents/{parent_id}/typed/", {"parent_id": (_UUID_SCHEMA, None)}),
        ]
    )
    def test_path_parameters_type_the_path_parameters(
        self, _name: str, path: str, expected: dict[str, tuple[dict, str | None]]
    ) -> None:
        patterns = [
            re_path(r"^api/typed/$", _TypedPathViewSet.as_view({"get": "list"})),
            re_path(r"^api/typed/(?P<pk>[^/.]+)/$", _TypedPathViewSet.as_view({"get": "retrieve"})),
            re_path(
                r"^api/typed/(?P<pk>[^/.]+)/numbers/(?P<number>[^/]+)/$",
                _TypedPathViewSet.as_view({"get": "numbers"}),
            ),
            re_path(
                r"^api/parents/(?P<parent_lookup_parent_id>[^/.]+)/typed/$", _TypedPathViewSet.as_view({"get": "list"})
            ),
        ]

        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)

        parameters = schema["paths"][path]["get"].get("parameters", [])
        assert {
            param["name"]: (param["schema"], param.get("description")) for param in parameters if param["in"] == "path"
        } == expected

    def test_can_generate_api_docs_schema(self) -> None:
        self.client.logout()

        schema_response = self.client.get("/api/schema/")

        assert schema_response.status_code == 200
        assert schema_response.headers.get("Content-Type") == "application/vnd.oai.openapi; charset=utf-8"
        assert int(str(schema_response.headers.get("Content-Length"))) > 0

        # A method-level extend_schema(extensions=...) replaces the class-level one, which silently drops x-swagger-tag.
        operations = {
            (method, route): operation
            for route, methods in self._served_schema()["paths"].items()
            for method, operation in methods.items()
        }
        for (method, route), operation in operations.items():
            if "/hog_flows/" in route:
                assert "workflows" in operation["tags"], (method, route)
            if "messaging" in operation["x-product"]:
                assert "subscriptions" not in operation["tags"], (method, route)
        for method, route in [
            ("get", "/api/projects/{project_id}/hog_flows/"),
            ("post", "/api/projects/{project_id}/hog_flows/{id}/publish/"),
            ("get", "/api/projects/{project_id}/hog_flows/{id}/schedules/"),
            ("post", "/api/projects/{project_id}/hog_flows/{id}/batch_jobs/{batch_job_id}/cancel/"),
        ]:
            assert operations[(method, route)]["tags"] == ["workflows", "broadcasts"]

    def test_llm_prompt_schema_includes_search_and_prompt_name_path_param(self) -> None:
        self.client.logout()

        paths = self._served_schema()["paths"]
        list_operation = paths["/api/projects/{project_id}/llm_prompts/"]["get"]
        list_params = list_operation.get("parameters", [])
        assert any(param.get("in") == "query" and param.get("name") == "search" for param in list_params)
        assert any(param.get("in") == "query" and param.get("name") == "content" for param in list_params)

        by_name_path = "/api/projects/{project_id}/llm_prompts/name/{prompt_name}/"
        assert by_name_path in paths

        for method in ("get", "patch"):
            method_params = paths[by_name_path][method].get("parameters", [])
            assert any(param.get("in") == "path" and param.get("name") == "prompt_name" for param in method_params)
            assert not any(param.get("name") == "name" for param in method_params)

    def test_served_schema_is_reused_whatever_the_query_or_caller(self) -> None:
        self.client.logout()
        first = self.client.get("/api/schema/?format=json")

        with mock.patch.object(SchemaGenerator, "get_schema", side_effect=AssertionError("schema regenerated")):
            again = self.client.get("/api/schema/?format=json&lang=de&version=v9")
            self.client.force_login(self.user)
            as_a_user = self.client.get("/api/schema/?format=json")

        assert [r.status_code for r in (first, again, as_a_user)] == [200, 200, 200]
        assert first.content == again.content == as_a_user.content

    @parameterized.expand([("one_client", False), ("a_new_forwarded_for_each_request", True)])
    def test_schema_downloads_are_throttled_per_ip_without_the_rate_limit_setting(
        self, _name: str, rotate_forwarded_for: bool
    ) -> None:
        self.client.logout()

        statuses = [
            self.client.get(
                "/api/schema/?format=json",
                **({"HTTP_X_FORWARDED_FOR": f"203.0.113.{i}"} if rotate_forwarded_for else {}),
            ).status_code
            for i in range(31)
        ]

        assert statuses == [200] * 30 + [429]
