import gc
import threading
from collections.abc import Iterator
from dataclasses import replace

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from asgiref.sync import sync_to_async
from parameterized import parameterized
from rest_framework import status
from rest_framework.throttling import BaseThrottle

from posthog.constants import AvailableFeature
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.rate_limit import AIBlobBurstThrottle, AIBlobSustainedThrottle
from posthog.storage.object_storage import ObjectStorageError, ObjectStorageRangeNotSatisfiable, StoredObjectStream

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.ai_observability.backend.api.ai_blob import _StreamSlots
from products.event_definitions.backend.models import PropertyDefinition

HASH = "a" * 64


class TestAIBlobRouting(SimpleTestCase):
    @parameterized.expand([("non_hex", "zz" * 32), ("too_short", "abc")])
    def test_bad_hash_is_404_via_routing(self, _name: str, hash: str) -> None:
        with patch("posthog.rate_limit.is_rate_limit_enabled", return_value=False):
            response = self.client.get(f"/api/projects/1/ai_blob/v1/sha256/{hash}")
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestAIBlobStreamSlots(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{limit}_{lock}", per_process, per_project, lock_held)
            for limit, per_process, per_project in (("process_limit", 1, 16), ("project_limit", 64, 1))
            for lock, lock_held in (("lock_free", False), ("lock_held", True))
        ]
    )
    def test_garbage_collected_slot_frees_its_reservation(
        self, _name: str, per_process: int, per_project: int, lock_held: bool
    ) -> None:
        with override_settings(
            AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS=per_process,
            AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROJECT=per_project,
        ):
            slots = _StreamSlots()
            slot = slots.try_reserve(team_id=1)
            assert slot is not None
            assert slots.try_reserve(team_id=1) is None

            if lock_held:
                with slots.lock:
                    del slot
                    gc.collect()
            else:
                del slot
                gc.collect()

            assert slots.try_reserve(team_id=1) is not None


def _stream(
    content_type: str | None, body: bytes = b"blob-bytes", content_range: str | None = None
) -> StoredObjectStream:
    return StoredObjectStream(
        chunks=iter([body]),
        close=MagicMock(),
        content_type=content_type,
        content_length=len(body),
        content_range=content_range,
    )


async def _read_body(response) -> bytes:
    return b"".join([chunk async for chunk in response.streaming_content])


def _assert_bodiless_headers(response) -> None:
    assert "Content-Type" not in response
    assert response["Content-Security-Policy"] == "default-src 'none'"


patch_open_object = patch("products.ai_observability.backend.api.ai_blob.object_storage.open_object")
patch_head_object = patch("products.ai_observability.backend.api.ai_blob.object_storage.head_object_strict")


class TestAIBlobEndpoint(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        slots_patch = patch("products.ai_observability.backend.api.ai_blob._stream_slots", _StreamSlots())
        slots_patch.start()
        self.addCleanup(slots_patch.stop)

    def _url(self, team_id: int | None = None, hash: str = HASH) -> str:
        return f"/api/projects/{team_id or self.team.pk}/ai_blob/v1/sha256/{hash}"

    def _restrict(self, property_name: str) -> None:
        reader = self._create_user("restricted-reader@example.com")
        self.client.force_login(reader)
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name=property_name, type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=definition,
            organization_member=reader.organization_memberships.get(organization=self.organization),
            access_level=PropertyAccessLevel.NONE.value,
        )

    def _use_api_key(self, scopes: list[str], scoped_teams: list[int] | None = None, user: User | None = None) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="ai-blob",
            user=user or self.user,
            secure_value=hash_key_value(key_value),
            scopes=scopes,
            scoped_teams=scoped_teams,
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

    @parameterized.expand(
        [
            (name,)
            for name in (
                "$ai_input",
                "$ai_output",
                "$ai_output_choices",
                "$ai_input_state",
                "$ai_output_state",
                "$ai_tools",
                "$ai_input.content",
            )
        ]
    )
    @patch_open_object
    def test_restricted_ai_content_is_denied_before_storage(self, property_name: str, mock_open) -> None:
        self._restrict(property_name)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_open.assert_not_called()

    @patch_open_object
    def test_restricted_user_gets_403_not_304(self, mock_open) -> None:
        self._restrict("$ai_input")
        response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=f'"{HASH}"')
        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_open.assert_not_called()

    @patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True)
    @patch_open_object
    def test_object_grant_without_resource_access_is_denied(self, mock_open, _mock_flag) -> None:
        mock_open.return_value = _stream("image/png")
        self.organization.available_product_features = [
            {"name": AvailableFeature.ACCESS_CONTROL, "key": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        reader = self._create_user("object-grant-reader@example.com")
        membership = reader.organization_memberships.get(organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="llm_analytics",
            resource_id=None,
            access_level="none",
            organization_member=membership,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="llm_analytics",
            resource_id="1",
            access_level="viewer",
            organization_member=membership,
        )
        self.client.force_login(reader)

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_open.assert_not_called()

    @patch_open_object
    def test_restriction_on_other_property_still_serves(self, mock_open) -> None:
        mock_open.return_value = _stream("image/png")
        self._restrict("$current_url")
        assert self.client.get(self._url()).status_code == status.HTTP_200_OK

    @patch_open_object
    async def test_serves_inline_image_streamed_with_immutable_caching(self, mock_open) -> None:
        mock_open.return_value = _stream("image/png", body=b"png-bytes")
        await self.async_client.aforce_login(self.user)
        response = await self.async_client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert await _read_body(response) == b"png-bytes"
        assert response["Content-Length"] == "9"
        assert mock_open.call_args.args[0] == f"aio/{self.team.pk}/sha256/{HASH}"
        assert mock_open.call_args.kwargs["bucket"] == "ai-blobs"
        assert mock_open.call_args.kwargs["byte_range"] is None
        mock_open.return_value.close.assert_called_once()

    @override_settings(AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS=0)
    @patch_head_object
    @patch_open_object
    def test_head_returns_headers_from_metadata_without_a_stream(self, mock_open, mock_head) -> None:
        mock_head.return_value = {"ContentType": "image/png", "ContentLength": 9}
        response = self.client.head(self._url(), HTTP_RANGE="bytes=0-3")
        assert response.status_code == status.HTTP_200_OK
        assert response.content == b""
        assert response["Content-Type"] == "image/png"
        assert response["Content-Length"] == "9"
        assert response["ETag"] == f'"{HASH}"'
        assert response["Accept-Ranges"] == "bytes"
        assert mock_head.call_args.args[0] == f"aio/{self.team.pk}/sha256/{HASH}"
        mock_open.assert_not_called()

    @patch_head_object
    def test_head_of_missing_object_is_404(self, mock_head) -> None:
        mock_head.return_value = None
        response = self.client.head(self._url())
        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_bodiless_headers(response)

    @override_settings(AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS=1)
    @patch_open_object
    async def test_streams_over_the_cap_get_503_until_a_stream_is_read(self, mock_open) -> None:
        mock_open.side_effect = lambda *args, **kwargs: _stream("image/png")
        await self.async_client.aforce_login(self.user)
        streaming = await self.async_client.get(self._url())

        rejected = await self.async_client.get(self._url())

        assert rejected.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert rejected["Retry-After"] == "5"
        _assert_bodiless_headers(rejected)
        assert mock_open.call_count == 1
        await _read_body(streaming)
        assert (await self.async_client.get(self._url())).status_code == status.HTTP_200_OK

    @override_settings(AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROJECT=1)
    @patch_open_object
    async def test_project_over_its_stream_limit_gets_503_while_another_project_streams(self, mock_open) -> None:
        mock_open.side_effect = lambda *args, **kwargs: _stream("image/png")
        other_team = await sync_to_async(self.create_team_with_organization)(self.organization)
        await self.async_client.aforce_login(self.user)
        streaming = await self.async_client.get(self._url())

        rejected = await self.async_client.get(self._url())
        other_project = await self.async_client.get(self._url(team_id=other_team.pk))

        assert rejected.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert rejected["Retry-After"] == "5"
        assert other_project.status_code == status.HTTP_200_OK
        await _read_body(streaming)
        assert (await self.async_client.get(self._url())).status_code == status.HTTP_200_OK

    @patch_open_object
    async def test_chunks_are_read_on_the_blob_io_threads(self, mock_open) -> None:
        reader_threads: list[str] = []

        def chunks() -> Iterator[bytes]:
            reader_threads.append(threading.current_thread().name)
            yield b"png-bytes"

        mock_open.return_value = replace(_stream("image/png"), chunks=chunks())
        await self.async_client.aforce_login(self.user)

        assert await _read_body(await self.async_client.get(self._url())) == b"png-bytes"
        assert reader_threads and all(name.startswith("ai-blob-io") for name in reader_threads)

    @override_settings(AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS=1)
    @patch_open_object
    def test_storage_failure_releases_the_stream_slot(self, mock_open) -> None:
        mock_open.side_effect = [ObjectStorageError("open failed"), _stream("image/png")]
        assert self.client.get(self._url()).status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert self.client.get(self._url()).status_code == status.HTTP_200_OK

    @parameterized.expand(
        [("get_burst", "get", AIBlobBurstThrottle), ("head_sustained", "head", AIBlobSustainedThrottle)]
    )
    @patch("posthog.rate_limit.team_is_allowed_to_bypass_throttle", return_value=False)
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch_head_object
    @patch_open_object
    def test_session_requests_over_the_blob_budget_get_429_before_storage(
        self, _name: str, method: str, throttle: type[BaseThrottle], mock_open, mock_head, *_mocks
    ) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        mock_open.side_effect = lambda *args, **kwargs: _stream("image/png")
        mock_head.return_value = {"ContentType": "image/png", "ContentLength": 10}
        request = getattr(self.client, method)

        with patch.object(throttle, "rate", "1/minute"):
            assert request(self._url()).status_code == status.HTTP_200_OK
            response = request(self._url())

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert mock_open.call_count + mock_head.call_count == 1

    @patch_open_object
    def test_unknown_length_omits_content_length(self, mock_open) -> None:
        mock_open.return_value = replace(_stream("image/png"), content_length=None)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert "Content-Length" not in response

    @parameterized.expand(
        [
            ("image/png", "image/png", None),
            ("image/avif", "image/avif", None),
            ("audio/mpeg", "audio/mpeg", None),
            ("Audio/MPEG; codecs=x", "audio/mpeg", None),
            ("video/mp4", "video/mp4", None),
            ("application/pdf", "application/pdf", None),
            ("image/heic", "image/heic", None),
            ("image/svg+xml", "application/octet-stream", "attachment"),
            ("image/x+xml", "application/octet-stream", "attachment"),
            ("video/x+xml", "application/octet-stream", "attachment"),
            ("audio/x-unknown", "application/octet-stream", "attachment"),
            ("application/octet-stream", "application/octet-stream", "attachment"),
            ("text/html", "application/octet-stream", "attachment"),
            (None, "application/octet-stream", "attachment"),
        ]
    )
    @patch_open_object
    def test_disposition_follows_stored_mime(
        self, stored_mime: str | None, expected_content_type: str, expected_disposition: str | None, mock_open
    ) -> None:
        mock_open.return_value = _stream(stored_mime)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == expected_content_type
        assert response.headers.get("Content-Disposition") == expected_disposition
        assert response["Cache-Control"] == "private, max-age=86400, immutable"
        assert response["ETag"] == f'"{HASH}"'
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Accept-Ranges"] == "bytes"
        assert response["Content-Length"] == "10"

    @patch_open_object
    async def test_range_returns_206_with_content_range(self, mock_open) -> None:
        mock_open.return_value = _stream("video/mp4", body=b"blob", content_range="bytes 0-3/10")
        await self.async_client.aforce_login(self.user)
        response = await self.async_client.get(self._url(), headers={"Range": "bytes=0-3"})
        assert mock_open.call_args.kwargs["byte_range"] == "bytes=0-3"
        assert response.status_code == status.HTTP_206_PARTIAL_CONTENT
        assert await _read_body(response) == b"blob"
        assert response["Content-Range"] == "bytes 0-3/10"
        assert response["Content-Length"] == "4"

    @parameterized.expand(
        [
            ("suffix", "bytes=-5", None, "bytes=-5"),
            ("open_ended", "bytes=5-", None, "bytes=5-"),
            ("multi_range", "bytes=0-1,4-5", None, None),
            ("malformed", "bytes=abc", None, None),
            ("other_unit", "items=0-1", None, None),
            ("if_range_matches", "bytes=5-", f'"{HASH}"', "bytes=5-"),
            ("if_range_other_etag", "bytes=5-", '"other"', None),
            ("if_range_weak_etag", "bytes=5-", f'W/"{HASH}"', None),
            ("if_range_date", "bytes=5-", "Wed, 21 Oct 2015 07:28:00 GMT", None),
        ]
    )
    @patch_open_object
    def test_range_header_handling(
        self, _name: str, header: str, if_range: str | None, forwarded: str | None, mock_open
    ) -> None:
        mock_open.return_value = _stream("video/mp4", content_range="bytes 5-9/10" if forwarded else None)
        headers = {"Range": header, **({"If-Range": if_range} if if_range else {})}
        response = self.client.get(self._url(), headers=headers)
        assert mock_open.call_args.kwargs["byte_range"] == forwarded
        assert response.status_code == (status.HTTP_206_PARTIAL_CONTENT if forwarded else status.HTTP_200_OK)

    @parameterized.expand([("size_known", 10, "bytes */10"), ("size_unknown", None, None)])
    @patch_open_object
    def test_unsatisfiable_range_is_416(
        self, _name: str, object_size: int | None, expected_content_range: str | None, mock_open
    ) -> None:
        mock_open.side_effect = ObjectStorageRangeNotSatisfiable(object_size)
        response = self.client.get(self._url(), HTTP_RANGE="bytes=99-")
        assert response.status_code == status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE
        assert response["Accept-Ranges"] == "bytes"
        assert response.headers.get("Content-Range") == expected_content_range
        _assert_bodiless_headers(response)

    @parameterized.expand(
        [
            ("exact", f'"{HASH}"'),
            ("weak", f'W/"{HASH}"'),
            ("in_list", f'"other", "{HASH}"'),
            ("wildcard", "*"),
        ]
    )
    @patch_head_object
    @patch_open_object
    def test_matching_if_none_match_is_304_without_opening_the_body(
        self, _name: str, header: str, mock_open, mock_head
    ) -> None:
        mock_head.return_value = {"ContentType": "image/png", "ContentLength": 9}
        response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=header)
        assert response.status_code == status.HTTP_304_NOT_MODIFIED
        assert response["ETag"] == f'"{HASH}"'
        assert response["Cache-Control"] == "private, max-age=86400, immutable"
        _assert_bodiless_headers(response)
        assert mock_head.call_count == 1
        mock_open.assert_not_called()

    @patch_head_object
    @patch_open_object
    def test_matching_if_none_match_on_a_deleted_blob_is_404(self, mock_open, mock_head) -> None:
        mock_head.return_value = None
        response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=f'"{HASH}"')
        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_bodiless_headers(response)
        mock_open.assert_not_called()

    @patch_open_object
    def test_mismatched_if_match_is_412_without_storage(self, mock_open) -> None:
        response = self.client.get(self._url(), HTTP_IF_MATCH='"other"')
        assert response.status_code == status.HTTP_412_PRECONDITION_FAILED
        _assert_bodiless_headers(response)
        mock_open.assert_not_called()

    @parameterized.expand(
        [
            ("if_none_match_other", "If-None-Match", '"other"'),
            ("if_unmodified_since_past", "If-Unmodified-Since", "Wed, 21 Oct 2015 07:28:00 GMT"),
            ("if_unmodified_since_future", "If-Unmodified-Since", "Fri, 01 Jan 2100 00:00:00 GMT"),
        ]
    )
    @patch_open_object
    def test_precondition_that_does_not_apply_serves_the_blob(
        self, _name: str, header: str, value: str, mock_open
    ) -> None:
        mock_open.return_value = _stream("image/png")
        response = self.client.get(self._url(), headers={header: value})
        assert response.status_code == status.HTTP_200_OK

    @patch_open_object
    def test_missing_object_is_404(self, mock_open) -> None:
        mock_open.return_value = None
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_bodiless_headers(response)

    def test_other_team_is_denied(self) -> None:
        other_team = self.create_team_with_organization(organization=self.create_organization_with_features([]))
        response = self.client.get(self._url(team_id=other_team.pk))
        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    def test_unauthenticated_is_denied(self) -> None:
        self.client.logout()
        response = self.client.get(self._url())
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    @patch_open_object
    def test_api_key_with_llm_analytics_read_is_served(self, mock_open) -> None:
        mock_open.return_value = _stream("image/png")
        self._use_api_key(["llm_analytics:read"])
        assert self.client.get(self._url()).status_code == status.HTTP_200_OK
        assert mock_open.call_args.args[0] == f"aio/{self.team.pk}/sha256/{HASH}"

    @patch_open_object
    def test_api_key_without_scope_is_denied(self, mock_open) -> None:
        self._use_api_key(["insight:read"])
        assert self.client.get(self._url()).status_code == status.HTTP_403_FORBIDDEN
        mock_open.assert_not_called()

    @patch_open_object
    def test_api_key_scoped_to_other_team_is_denied(self, mock_open) -> None:
        other_team = self.create_team_with_organization(organization=self.organization)
        self._use_api_key(["llm_analytics:read"], scoped_teams=[other_team.pk])
        response = self.client.get(self._url())
        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        mock_open.assert_not_called()

    @patch_open_object
    def test_api_key_user_with_restricted_content_is_denied(self, mock_open) -> None:
        self._restrict("$ai_input")
        reader = User.objects.get(email="restricted-reader@example.com")
        self._use_api_key(["llm_analytics:read"], user=reader)
        assert self.client.get(self._url()).status_code == status.HTTP_403_FORBIDDEN
        mock_open.assert_not_called()
