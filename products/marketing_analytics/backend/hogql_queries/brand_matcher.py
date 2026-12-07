import re
import unicodedata
from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from enum import StrEnum

import tldextract

from posthog.dataclasses import frozen

PUNCTUATION = re.compile(r"[^\w\s]")
SITE_HOST = re.compile(r"^(?:sc-domain:|https?://)([a-z0-9.-]+)")
MIN_SITE_BRAND_LENGTH = 3
# How close a search must spell the brand to count as a misspelling of it, as a SequenceMatcher ratio.
MIN_MISSPELLING_SIMILARITY = 0.75
# Shorter names are one or two letters away from common words, so a near spelling says nothing.
MIN_MISSPELLING_NAME_LENGTH = 5
# The bundled public suffix snapshot, so parsing a site never fetches the list over the network.
DOMAIN_PARTS = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)


class BrandOrigin(StrEnum):
    SITE = "site"
    NAMED = "named"


@frozen
class Brand:
    name: str
    origin: BrandOrigin
    words: tuple[str, ...]

    @property
    def compact(self) -> str:
        return "".join(self.words)


def strip_accents(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def _normalize(text: str) -> str:
    # "Coca-Cola" and "McDonald's" are searched as separate or joined words, never with the punctuation.
    return " ".join(PUNCTUATION.sub(" ", strip_accents(text.lower())).split())


def _site_brand(site_url: str) -> Brand | None:
    match = SITE_HOST.match(site_url.lower())
    if not match:
        return None
    # A URL-prefix property can be app.example.com or blog.example.com, so the brand is the registrable label.
    name = DOMAIN_PARTS(match.group(1).strip(".")).domain
    return Brand(name=name, origin=BrandOrigin.SITE, words=(name,)) if len(name) >= MIN_SITE_BRAND_LENGTH else None


def _named_brand(name: str) -> Brand | None:
    words = tuple(_normalize(name).split())
    # The saved spelling is what the advertiser pastes as a negative keyword, so only matching is normalized.
    return Brand(name=" ".join(name.split()), origin=BrandOrigin.NAMED, words=words) if words else None


def _span(brand: Brand, words: Sequence[str]) -> str | None:
    # A named brand matches whole words, so "hub" does not match "github", however the search spaces them:
    # "post hog" and "posthog" both name either saved spelling.
    return next(
        (
            " ".join(words[start:end])
            for start in range(len(words))
            for end in range(start + 1, len(words) + 1)
            if "".join(words[start:end]) == brand.compact
        ),
        None,
    )


def _similarity(brand: str, compact_term: str) -> float:
    return SequenceMatcher(None, brand, compact_term).ratio()


EDGE_PUNCTUATION = re.compile(r"^\W+|\W+$")
# Google Ads rejects keywords holding these, so such a search falls back to its normalized spelling.
INVALID_KEYWORD_CHARACTER = re.compile(r"[^\w\s'&.+-]")


class BrandMatcher:
    def __init__(self, brands: Iterable[Brand]) -> None:
        self.brands = tuple(sorted({brand.name: brand for brand in brands}.values(), key=lambda brand: brand.name))
        self.compact_names = frozenset(brand.compact for brand in self.brands)

    @classmethod
    def resolve(cls, brand_names: Iterable[str] | None, site_urls: Iterable[str]) -> "BrandMatcher":
        # Saved names replace the site's domain, so a domain that is not the brand stops matching once corrected.
        if brand_names is not None:
            return cls(brand for name in brand_names if (brand := _named_brand(name)))
        return cls(brand for url in site_urls if (brand := _site_brand(url)))

    def spells(self, brand: Brand, term: str) -> bool:
        return self._spells(brand, term, _normalize(term).split())

    def _spells(self, brand: Brand, term: str, words: Sequence[str]) -> bool:
        if brand.origin == BrandOrigin.SITE:
            return brand.compact in term.replace(" ", "")
        return _span(brand, words) is not None

    def span_of(self, brand: Brand, term: str) -> str | None:
        if brand.origin == BrandOrigin.SITE:
            return None
        # The span is pasted as a negative keyword, which must keep the search's own apostrophes and accents.
        tokens = [token for raw in term.casefold().split() if (token := EDGE_PUNCTUATION.sub("", raw))]
        compacts = ["".join(_normalize(token).split()) for token in tokens]
        searched = next(
            (
                " ".join(tokens[start:end])
                for start in range(len(tokens))
                for end in range(start + 1, len(tokens) + 1)
                if "".join(compacts[start:end]) == brand.compact
            ),
            None,
        )
        if searched and not INVALID_KEYWORD_CHARACTER.search(searched):
            return searched
        return _span(brand, _normalize(term).split())

    def named_in(self, term: str) -> Brand | None:
        return self._named_in(term, _normalize(term).split())

    def _named_in(self, term: str, words: Sequence[str]) -> Brand | None:
        return next((brand for brand in self.brands if self._spells(brand, term, words)), None)

    def spelled_by(self, term: str) -> Brand | None:
        words = _normalize(term).split()
        if named := self._named_in(term, words):
            return named
        compact_term, compact_words = term.replace(" ", ""), "".join(words)
        scores = {
            brand: _similarity(brand.compact, compact_term if brand.origin == BrandOrigin.SITE else compact_words)
            for brand in self.brands
            if brand.origin == BrandOrigin.SITE or len(brand.compact) >= MIN_MISSPELLING_NAME_LENGTH
        }
        closest = max(scores, key=lambda brand: scores[brand], default=None)
        return closest if closest and scores[closest] >= MIN_MISSPELLING_SIMILARITY else None

    def by_name(self, name: str) -> Brand | None:
        return next((brand for brand in self.brands if brand.name == name), None)
