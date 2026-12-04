from typing import Any, cast

import pytest

from products.warehouse_sources.sources.kommo._config import KommoSourceConfig
from products.warehouse_sources.sources.kommo.kommo import (
    KommoResumeConfig,
    get_resource,
    normalize_subdomain,
    validate_credentials,
)
from products.warehouse_sources.sources.kommo.settings import ENDPOINT_CONFIG, ENDPOINTS
from products.warehouse_sources.sources.kommo.source import KommoSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _leads_page(ids: list[int], page: int, page_count: int) -> dict[str, Any]:
    return {
        "_page": page,
        "_page_count": page_count,
        "_embedded": {"leads": [{"id": lead_id, "updated_at": 1700000000 + lead_id} for lead_id in ids]},
    }


class TestNormalizeSubdomain:
    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "acme.amocrm.ru",
            "evil.example.com",
            "acme.kommo.com.evil.example.com",
            "acme..kommo.com",
            "-acme",
            "acme-",
            "acme_corp",
            "acme:8080",
            "10.0.0.1",
            "acme kommo",
        ],
    )
    def test_rejects_anything_that_is_not_a_single_kommo_label(self, raw: str) -> None:
        # The subdomain picks the host the access token is sent to, so a value that
        # smuggles another host through must be rejected rather than normalized.
        assert normalize_subdomain(raw) is None


class TestGetResource:
    def test_every_declared_endpoint_builds_a_resource(self) -> None:
        for name in ENDPOINTS:
            resource = get_resource(name, should_use_incremental_field=False)
            endpoint = cast(dict[str, Any], resource["endpoint"])

            assert resource["name"] == name
            assert resource["primary_key"] == ENDPOINT_CONFIG[name].primary_key
            assert endpoint["path"].startswith("/api/v4/")
            assert endpoint["data_selector"].startswith("_embedded.")

    @pytest.mark.parametrize("name", ["Leads", "Contacts", "Companies", "LeadNotes", "ContactNotes", "CompanyNotes"])
    def test_incremental_endpoints_bind_the_updated_at_filter_and_merge(self, name: str) -> None:
        resource = get_resource(name, should_use_incremental_field=True)
        params = cast(dict[str, Any], resource["endpoint"])["params"]

        assert params["filter[updated_at][from]"] == {
            "type": "incremental",
            "cursor_path": "updated_at",
            "initial_value": 0,
        }
        assert params["order[updated_at]"] == "asc"
        assert resource["write_disposition"] == {"disposition": "merge", "strategy": "upsert"}

    @pytest.mark.parametrize("name", ["Tasks", "Events", "Pipelines", "Users", "Catalogs", "LeadTags", "IncomingLeads"])
    def test_full_refresh_endpoints_never_bind_a_filter_even_when_asked(self, name: str) -> None:
        # Tasks and Events do expose a server-side timestamp filter but no ordering parameter for
        # it, so they must stay full refresh: an unordered incremental sync corrupts the watermark.
        resource = get_resource(name, should_use_incremental_field=True)
        params = cast(dict[str, Any], resource["endpoint"])["params"]

        assert not any(key.startswith("filter[") for key in params)
        assert resource["write_disposition"] == "replace"


class TestKommoSourceTransport:
    @staticmethod
    def _driver() -> SourceDriver:
        return SourceDriver(KommoSource(), KommoSourceConfig(subdomain="acme", api_key="test-token"))

    def test_full_refresh_run_checkpoints_the_next_page_after_each_batch(self) -> None:
        result = self._driver().run(
            "Leads",
            [
                ScriptedResponse(json=_leads_page([1], page=1, page_count=3)),
                ScriptedResponse(json=_leads_page([2], page=2, page_count=3)),
                ScriptedResponse(json=_leads_page([3], page=3, page_count=3)),
            ],
        )

        assert result.raised is None
        assert result.params("page") == ["1", "2", "3"]
        assert result.params("limit") == ["250", "250", "250"]
        assert [row["id"] for row in result.rows] == [1, 2, 3]
        assert result.saved_states == [KommoResumeConfig(page=2), KommoResumeConfig(page=3)]
        assert result.committed_states == result.saved_states
        assert result.response is not None
        assert result.response.name == "Leads"
        assert result.response.primary_keys == ["id"]
        assert result.response.sort_mode == "asc"

    def test_full_refresh_run_resumes_from_the_saved_page(self) -> None:
        result = self._driver().run(
            "Leads",
            [ScriptedResponse(json=_leads_page([9], page=7, page_count=7))],
            resume_state=KommoResumeConfig(page=7),
        )

        assert result.raised is None
        assert result.params("page") == ["7"]
        assert [row["id"] for row in result.rows] == [9]

    def test_incoming_leads_walk_pages_without_a_page_count_until_kommo_answers_204(self) -> None:
        # The incoming leads envelope documents no `_page_count`, so only the 204 past the last
        # page ends the walk.
        def page(uids: list[str], number: int) -> ScriptedResponse:
            return ScriptedResponse(
                json={
                    "_page": number,
                    "_embedded": {
                        "unsorted": [{"uid": uid, "category": "forms", "created_at": 1700000000} for uid in uids]
                    },
                }
            )

        result = self._driver().run(
            "IncomingLeads",
            [page(["a1", "a2"], 1), page(["b1"], 2), ScriptedResponse(status=204)],
        )

        assert result.raised is None
        assert result.paths == ["/api/v4/leads/unsorted"] * 3
        assert result.params("page") == ["1", "2", "3"]
        assert result.params("order[created_at]") == ["asc", "asc", "asc"]
        assert [row["uid"] for row in result.rows] == ["a1", "a2", "b1"]
        assert result.response is not None
        assert result.response.primary_keys == ["uid"]

    @pytest.mark.parametrize(
        ("name", "selector", "id_field", "path", "expected_limit", "extra_params"),
        [
            ("Conversations", "talks", "talk_id", "/api/v4/talks", "250", {}),
            ("Salesbots", "items", "id", "/api/v4/bots", "250", {}),
            # Kommo caps chat templates at 50 per page, below the 250 of the other lists.
            ("ChatTemplates", "chat_templates", "id", "/api/v4/chats/templates", "50", {"with": "reviews"}),
        ],
    )
    def test_full_refresh_lists_walk_pages_until_kommo_answers_204(
        self, name: str, selector: str, id_field: str, path: str, expected_limit: str, extra_params: dict[str, str]
    ) -> None:
        def page(ids: list[int], number: int) -> ScriptedResponse:
            return ScriptedResponse(
                json={
                    "_page": number,
                    "_embedded": {selector: [{id_field: row_id, "created_at": 1700000000} for row_id in ids]},
                }
            )

        result = self._driver().run(name, [page([1, 2], 1), page([3], 2), ScriptedResponse(status=204)])

        assert result.raised is None
        assert result.paths == [path] * 3
        assert result.params("page") == ["1", "2", "3"]
        assert result.params("limit") == [expected_limit] * 3
        for key, value in extra_params.items():
            assert result.params(key) == [value] * 3
        assert not any(key.startswith("filter[") for query in result.queries for key in query)
        assert [row[id_field] for row in result.rows] == [1, 2, 3]
        assert result.response is not None
        assert result.response.primary_keys == [id_field]

    def test_event_types_are_read_in_one_english_request(self) -> None:
        result = self._driver().run(
            "EventTypes",
            [
                ScriptedResponse(
                    json={
                        "_total_items": 2,
                        "_embedded": {
                            "events_types": [
                                {"key": "lead_added", "type": 1, "lang": "New lead"},
                                {"key": "lead_deleted", "type": 7, "lang": "Lead deleted"},
                            ]
                        },
                    }
                )
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v4/events/types"]
        assert result.params("language_code") == ["en"]
        assert result.params("page") == [None]
        assert [row["key"] for row in result.rows] == ["lead_added", "lead_deleted"]
        assert result.response is not None
        assert result.response.primary_keys == ["key"]

    @staticmethod
    def _catalogs_page(ids: list[int]) -> ScriptedResponse:
        return ScriptedResponse(
            json={"_page": 1, "_page_count": 1, "_embedded": {"catalogs": [{"id": cid} for cid in ids]}}
        )

    @staticmethod
    def _elements_page(ids: list[int], page: int, page_count: int) -> ScriptedResponse:
        return ScriptedResponse(
            json={
                "_page": page,
                "_page_count": page_count,
                "_embedded": {"elements": [{"id": element_id, "name": f"Item {element_id}"} for element_id in ids]},
            }
        )

    def test_catalog_elements_fan_out_over_every_catalog_and_tag_rows_with_it(self) -> None:
        result = self._driver().run(
            "CatalogElements",
            [
                self._catalogs_page([11, 22, 33]),
                self._elements_page([1], page=1, page_count=2),
                self._elements_page([2], page=2, page_count=2),
                # Kommo answers an empty catalog with 204 No Content.
                ScriptedResponse(status=204),
                # A catalog deleted after the listing must not fail the whole fan-out.
                ScriptedResponse(status=404, json={"title": "Not found"}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v4/catalogs",
            "/api/v4/catalogs/11/elements",
            "/api/v4/catalogs/11/elements",
            "/api/v4/catalogs/22/elements",
            "/api/v4/catalogs/33/elements",
        ]
        assert result.params("page") == ["1", "1", "2", "1", "1"]
        assert [(row["catalog_id"], row["id"]) for row in result.rows] == [(11, 1), (11, 2)]
        assert all("_catalogs_id" not in row for row in result.rows)
        assert result.final_state == KommoResumeConfig(
            fanout_state={
                "completed": [
                    "/api/v4/catalogs/11/elements",
                    "/api/v4/catalogs/22/elements",
                    "/api/v4/catalogs/33/elements",
                ],
                "current": None,
                "child_state": None,
            }
        )
        assert result.response is not None
        assert result.response.primary_keys == ["catalog_id", "id"]

    def test_catalog_fan_out_resumes_mid_catalog_and_skips_finished_ones(self) -> None:
        result = self._driver().run(
            "CatalogCustomFields",
            [
                self._catalogs_page([11, 22, 33]),
                ScriptedResponse(
                    json={"_page": 3, "_page_count": 3, "_embedded": {"custom_fields": [{"id": 7, "type": "text"}]}}
                ),
                ScriptedResponse(status=204),
            ],
            resume_state=KommoResumeConfig(
                fanout_state={
                    "completed": ["/api/v4/catalogs/11/custom_fields"],
                    "current": "/api/v4/catalogs/22/custom_fields",
                    "child_state": {"page": 3},
                }
            ),
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v4/catalogs",
            "/api/v4/catalogs/22/custom_fields",
            "/api/v4/catalogs/33/custom_fields",
        ]
        assert result.params("page") == ["1", "3", "1"]
        assert [(row["catalog_id"], row["id"]) for row in result.rows] == [(22, 7)]


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status_code", "expected_ok", "expected_message_fragment"),
        [
            (402, False, "not paid up"),
            (404, False, "acme.kommo.com"),
        ],
    )
    def test_maps_status_codes_to_actionable_results(
        self, status_code: int, expected_ok: bool, expected_message_fragment: str | None
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code, json={}))) as network:
            is_valid, message = validate_credentials("test-token", "acme")

        assert is_valid is expected_ok
        assert network.requests_log[0].path == "/api/v4/account"
        assert network.requests_log[0].headers["authorization"] == "Bearer test-token"
        if expected_message_fragment is None:
            assert message is None
        else:
            assert message is not None and expected_message_fragment in message
