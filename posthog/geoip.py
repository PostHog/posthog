import ipaddress
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, TypedDict

from django.conf import settings
from django.contrib.gis.geoip2 import GeoIP2

import structlog

from posthog.exceptions_capture import capture_exception

logger = structlog.get_logger(__name__)

geoip: Optional[GeoIP2] = None
# The connector gateway worker looks up no locations, so it does not load the database into each process.
if not settings.CONNECTOR_GATEWAY_WORKER:
    try:
        geoip = GeoIP2(cache=8)
        # Cache setting corresponds to MODE_MEMORY: Load database into memory. Pure Python.
        # Provides faster performance but uses more memory.
    except Exception as e:
        # Inform error tracking, but don't bring down the app
        capture_exception(e)

VALID_GEOIP_PROPERTIES = [
    "city_name",
    "country_name",
    "country_code",
    "continent_name",
    "continent_code",
    "postal_code",
    "time_zone",
]

# GeoIP2 returns the city name as 'city', but we want to map it to 'city_name'
GEOIP_KEY_MAPPING = {"city": "city_name"}

# Distinct addresses whose location we keep per process. A MaxMind lookup costs ~75us even with the
# database in memory, and the risk middleware does one per authenticated request, so the working set
# of active client addresses is worth holding onto. Each entry is a few hundred bytes.
GEOIP_LOCATION_CACHE_SIZE = 4096


def _is_non_public_ip(ip_address: str) -> bool:
    """True for addresses geoip can't usefully locate — private/reserved ranges (incl. IPv6) and
    malformed input. Without this, RFC1918 (10/8, 172.16/12), loopback (::1), link-local, etc. would
    fall through to geoip.city() and raise "not in the database" on every such request."""
    try:
        parsed = ipaddress.ip_address(ip_address)
    except ValueError:
        return True
    return (
        parsed.is_private or parsed.is_loopback or parsed.is_link_local or parsed.is_reserved or parsed.is_unspecified
    )


def get_geoip_properties(ip_address: Optional[str]) -> dict[str, str]:
    """
    Returns a dictionary of geoip properties for the given ip address.

    Contains the following:
        $geoip_city_name
        $geoip_country_name
        $geoip_country_code
        $geoip_continent_name
        $geoip_continent_code
        $geoip_postal_code
        $geoip_time_zone
    """
    if not ip_address or not geoip or _is_non_public_ip(ip_address):
        return {}

    try:
        geoip_properties = geoip.city(ip_address)
    except Exception as e:
        logger.exception(f"geoIP computation error: {e}")
        return {}

    properties: dict[str, str] = {}
    for key, value in geoip_properties.items():
        if isinstance(value, str) and value:
            mapped_key = GEOIP_KEY_MAPPING.get(key, key)
            if mapped_key in VALID_GEOIP_PROPERTIES:
                properties[f"$geoip_{mapped_key}"] = value
    return properties


class GeoLocation(TypedDict, total=False):
    latitude: float
    longitude: float
    country_code: str


@dataclass(frozen=True, kw_only=True)
class CachedLocation:
    """One memoized geoip result. Keyword-only because latitude and longitude share a type and would
    otherwise be swappable at the call site."""

    latitude: Optional[float]
    longitude: Optional[float]
    country_code: Optional[str]


@lru_cache(maxsize=GEOIP_LOCATION_CACHE_SIZE)
def _lookup_location(ip_address: str) -> CachedLocation:
    """Cached lookup behind get_geoip_location, which runs on every authenticated request.

    The database is opened once at import and never written, so the mapping from address to location
    cannot change under a running process — a deploy shipping a new database restarts it. Frozen, so a
    cached entry can't be mutated through one caller and observed by the next. lru_cache doesn't store
    exceptions, so a failed lookup is retried rather than pinned for the life of the process.
    """
    assert geoip is not None  # caller checks; keeps the cached path free of the None branch
    city = geoip.city(ip_address)
    latitude = city.get("latitude")
    longitude = city.get("longitude")
    country_code = city.get("country_code")
    return CachedLocation(
        latitude=float(latitude) if isinstance(latitude, int | float) else None,
        longitude=float(longitude) if isinstance(longitude, int | float) else None,
        country_code=country_code if isinstance(country_code, str) else None,
    )


def get_geoip_location(ip_address: Optional[str]) -> GeoLocation:
    """Latitude/longitude/country_code for risk scoring. Unlike get_geoip_properties this keeps floats."""
    if not ip_address or not geoip or _is_non_public_ip(ip_address):
        return {}
    try:
        location = _lookup_location(ip_address)
    except Exception:
        logger.exception("geoIP location error")
        return {}
    out: GeoLocation = {}
    if location.latitude is not None:
        out["latitude"] = location.latitude
    if location.longitude is not None:
        out["longitude"] = location.longitude
    if location.country_code is not None:
        out["country_code"] = location.country_code
    return out
