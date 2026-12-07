import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests
import responses

from posthog.llm.gateway_client import AIGatewayConfig

from products.aeo.backend.check_brands import BrandMatcher, brand_identity
from products.aeo.backend.dataforseo import ENDPOINTS, build_engine
from products.aeo.backend.engines import (
    CitationEngine,
    ClaudeWebSearchEngine,
    OpenAIWebSearchEngine,
    build_check_fields,
)
from products.aeo.backend.models import AEOCitationCheck

# The DataForSEO host the transport pins; the tests assert the exact URL that goes out.
DATAFORSEO_API_URL = "https://api.dataforseo.com"

FIXTURES = sorted((Path(__file__).parent / "answer_fixtures").glob("*.json"))
GATEWAY = AIGatewayConfig(url="http://fake-gateway.test/v1", api_key="phs_fake")
OWN_DOMAINS = ["hedgebox.net"]
CATALOG = {
    "Hedgebox": ("hedgebox.net", []),
    "Nestvault": ("nestvault.com", []),
    "Sparrowsync": ("sparrowsync.io", []),
    "Tundrabox": ("tundrabox.net", ["Tundra Box"]),
    "Storagebench": ("storagebench.org", []),
}
BRAND_IDS = {name: uuid.uuid5(uuid.NAMESPACE_DNS, domain) for name, (domain, _) in CATALOG.items()}
ENGINES: dict[str, Callable[[], CitationEngine]] = {
    "claude-web-search": ClaudeWebSearchEngine,
    "openai-web-search": OpenAIWebSearchEngine,
    **{engine: partial(build_engine, engine) for engine in ENDPOINTS},
}


def _answering(body: dict[str, Any]):
    encoded = json.dumps(body).encode()

    def post(self: Any, url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: Any) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = encoded
        return response

    return post


@contextmanager
def _answering_from_dataforseo(engine: str, body: dict[str, Any]) -> Iterator[None]:
    with (
        override_settings(
            DATAFORSEO_LOGIN="login",
            DATAFORSEO_PASSWORD="password",
            DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1_000_000,
            DATAFORSEO_EGRESS_HOURLY_BUDGET=1_000_000,
        ),
        responses.RequestsMock() as dataforseo,
    ):
        dataforseo.add(responses.POST, f"{DATAFORSEO_API_URL}{ENDPOINTS[engine].path}", json=body)
        yield


@contextmanager
def _answering_from_the_gateway(body: dict[str, Any]) -> Iterator[None]:
    with (
        patch("products.aeo.backend.engines.resolve_ai_gateway_config", return_value=GATEWAY),
        patch("products.aeo.backend.engines.GATEWAY_BACKOFF", MagicMock()),
        patch("products.aeo.backend.engines.requests.Session.post", _answering(body)),
    ):
        yield


def _brand_rows(fields: dict[str, Any]) -> list[dict[str, Any]]:
    matcher = BrandMatcher(
        brand_identity(BRAND_IDS[name], name=name, aliases=aliases, domain=domain)
        for name, (domain, aliases) in CATALOG.items()
    )
    names = {brand_id: name for name, brand_id in BRAND_IDS.items()}
    matches = matcher.match(AEOCitationCheck(**fields))
    matches.sort(key=lambda match: (match.first_position is None, match.first_position or 0, names[match.brand_id]))
    return [
        {
            "brand": names[match.brand_id],
            "mentions": [[mention.surface, mention.kind.value] for mention in match.mentions],
            "cited": match.cited,
            "retrieved": match.retrieved,
            "citation_position": match.citation_position,
            "matched_by": match.matched_by.value,
        }
        for match in matches
    ]


@pytest.mark.parametrize("fixture", FIXTURES, ids=[path.stem for path in FIXTURES])
def test_recorded_answers_parse_into_the_stored_check_and_brand_rows(fixture: Path) -> None:
    case = json.loads(fixture.read_text())
    expected = case["expected"]
    engine = case["engine"]
    answering = (
        _answering_from_dataforseo(engine, case["body"])
        if engine in ENDPOINTS
        else _answering_from_the_gateway(case["body"])
    )
    with answering:
        check = ENGINES[engine]().run(
            case["prompt"], trace_id="trace-fixture", custom_properties={"team_id": str(uuid.uuid4())}
        )

    fields = build_check_fields(
        check=check,
        run_id=str(uuid.uuid4()),
        prompt_id=str(uuid.uuid4()),
        prompt_text=case["prompt"],
        prompt_source="manual",
        prompt_hash="fixture",
        target_domains=OWN_DOMAINS,
    )

    assert {
        "error": fields["error"],
        "answer_text": fields["answer_text"] or "",
        "cited_urls": fields["cited_urls"],
        "retrieved_urls": fields["retrieved_urls"],
        "search_queries": fields["search_queries"],
        "top_cited_domains": fields["top_cited_domains"],
        "cited": fields["cited"],
        "target_urls": fields["target_urls"],
        "target_best_position": fields["target_best_position"],
        "names_brand": fields["names_brand"],
        "brands": _brand_rows(fields),
        **({"cost_usd": fields["cost_usd"]} if "cost_usd" in expected else {}),
    } == expected
