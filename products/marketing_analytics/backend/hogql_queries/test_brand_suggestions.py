from django.test import SimpleTestCase

from parameterized import parameterized

from products.marketing_analytics.backend.hogql_queries.brand_suggestions import (
    BrandSuggestionSource,
    SearchTermSpend,
    suggest_brand_names,
)

TERMS = (
    SearchTermSpend(term="acme", campaign_id="b", cost=300),
    SearchTermSpend(term="acme pricing", campaign_id="g", cost=200),
    SearchTermSpend(term="crm software", campaign_id="g", cost=500),
)


class TestBrandSuggestions(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "site_domain_with_its_spend_share",
                "sc-domain:acme.io",
                "Brand | Search",
                TERMS,
                [],
                [("acme", BrandSuggestionSource.SEARCH_CONSOLE, 0.5)],
            ),
            ("saved_names_are_not_suggested_again", "sc-domain:acme.io", "Brand | Search", TERMS, ["Acme"], []),
            (
                "brand_search_that_names_a_suggested_brand",
                "sc-domain:acme.io",
                "Brand | Search",
                (
                    *TERMS,
                    SearchTermSpend(term="acme pricing", campaign_id="b", cost=1000),
                    SearchTermSpend(term="ac me", campaign_id="b", cost=500),
                ),
                [],
                [("acme", BrandSuggestionSource.SEARCH_CONSOLE, 0.6)],
            ),
            (
                "brand_campaign_search_when_the_domain_is_not_the_brand",
                "sc-domain:useacme.com",
                "brand_campaign",
                TERMS,
                [],
                [("acme", BrandSuggestionSource.BRAND_CAMPAIGN, 0.5)],
            ),
            *(
                (
                    f"{kind}_campaign_is_not_a_brand_campaign_{campaign_name}",
                    "sc-domain:useacme.com",
                    campaign_name,
                    TERMS,
                    [],
                    [],
                )
                for kind, campaign_name in (
                    ("competitor", "Marca competencia"),
                    ("non_brand", "Non-brand"),
                    ("non_brand", "Non Brand"),
                    ("non_brand", "Non_brand"),
                    ("non_brand", "Sin marca"),
                )
            ),
            (
                "brand_search_spelled_apart_from_an_unsearched_domain",
                "sc-domain:acme.io",
                "Brand | Search",
                (
                    SearchTermSpend(term="ac me", campaign_id="b", cost=500),
                    SearchTermSpend(term="crm software", campaign_id="g", cost=500),
                ),
                [],
                [("ac me", BrandSuggestionSource.BRAND_CAMPAIGN, 0.5)],
            ),
            (
                "brand_search_longer_than_a_saved_name_is_not_suggested",
                "sc-domain:useacme.com",
                "Brand | Search",
                (
                    SearchTermSpend(term="acme " + "x" * 80, campaign_id="b", cost=500),
                    SearchTermSpend(term="crm software", campaign_id="g", cost=500),
                ),
                [],
                [],
            ),
            (
                "shorter_brand_search_wins_over_one_that_names_it",
                "sc-domain:useacme.com",
                "Brand | Search",
                (SearchTermSpend(term="acme login", campaign_id="b", cost=600), *TERMS),
                [],
                [("acme", BrandSuggestionSource.BRAND_CAMPAIGN, 0.6875)],
            ),
            (
                "campaign_named_like_brand_is_not_a_brand_campaign",
                "sc-domain:useacme.com",
                "Brandenburg launch",
                TERMS,
                [],
                [],
            ),
            (
                "without_search_spend_every_candidate_stays",
                "sc-domain:acme.io",
                "Brand | Search",
                (),
                [],
                [
                    ("acme", BrandSuggestionSource.SEARCH_CONSOLE, None),
                    ("Default project", BrandSuggestionSource.PROJECT_NAME, None),
                ],
            ),
        ]
    )
    def test_suggestions(
        self,
        _name: str,
        site_url: str,
        brand_campaign_name: str,
        terms: tuple[SearchTermSpend, ...],
        saved: list[str],
        expected: list[tuple[str, BrandSuggestionSource, float | None]],
    ) -> None:
        suggestions = suggest_brand_names(
            site_urls=[site_url],
            campaign_names={"b": brand_campaign_name, "g": "Generic"},
            terms=terms,
            project_name="Default project",
            saved=saved,
        )

        assert [(s.name, s.origin, s.search_spend_share) for s in suggestions] == expected
