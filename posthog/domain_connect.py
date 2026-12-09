"""Domain Connect protocol support for automated DNS configuration.

Implements the synchronous Domain Connect flow (with request signing) so that
users can configure DNS records at supported providers with a single click
instead of manually copy-pasting records.

See https://www.domainconnect.org/ for the protocol specification.
"""

import re
import base64
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache

import requests
import tldextract
import dns.resolver
import dns.exception
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from dns.rdtypes.txtbase import TXTBase

from posthog.schema import DomainConnectProviderName

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.integrations import IntegrationRecord

from posthog.cloud_utils import is_cloud
from posthog.security.oob_domains import matched_oob_domain

logger = logging.getLogger(__name__)
_DMARC_RECORD = re.compile(r"[vV]\s*=\s*DMARC1(\s|;|\Z)")
_DOMAIN_PARTS = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)

# Maps _domainconnect TXT record values (provider endpoints) to display names.
# Display names must match DomainConnectProviderName in schema-general.ts — run
# `hogli build:schema` after adding a new provider to keep frontend types in sync.
# A provider is added here only AFTER our templates are accepted in their store.
# To add a provider: submit templates to github.com/Domain-Connect/Templates,
# contact the provider, and add their endpoint here once confirmed.
#
DOMAIN_CONNECT_PROVIDERS: dict[str, DomainConnectProviderName] = {
    "api.cloudflare.com/client/v4/dns/domainconnect": DomainConnectProviderName.CLOUDFLARE,
    "domainconnect.vercel.com": DomainConnectProviderName.VERCEL,
}

# Providers that reject unsigned apply requests.  When a provider is in this
# set, generate_apply_url() will refuse to build a URL unless
# DOMAIN_CONNECT_PRIVATE_KEY is configured — surfacing a clear error instead
# of silently redirecting the user to a page that will fail at the provider.
PROVIDERS_REQUIRING_SIGNING: set[str] = {
    "api.cloudflare.com/client/v4/dns/domainconnect",
    "domainconnect.vercel.com",
}


class DomainConnectSigningKeyMissing(Exception):
    """Raised when a provider requires request signing but no key is configured."""

    pass


TRANSIENT_HTTP_STATUSES = frozenset({408, 429})


class _ProviderUnreachable(Exception):
    """The discovery record or the provider settings could not be read this time, so the answer is unknown."""


def discover_domain_connect(domain: str) -> dict | None:
    """Discover whether a domain's DNS provider supports Domain Connect.

    Performs a TXT lookup for _domainconnect.{domain}, checks the result against
    our provider allowlist, then fetches provider settings to get the sync URL.

    Returns a dict with provider_name, endpoint, and url_sync_ux on success,
    or None if the domain's provider is not supported.
    Results are cached for 1 hour per domain.
    """
    cache_key = f"domain_connect:discovery:{domain}"
    cached = cache.get(cache_key)
    if cached is not None:
        # We cache both hits (dict) and misses (False) to avoid repeated lookups
        return cached if cached is not False else None

    try:
        endpoint = _lookup_domain_connect_endpoint(domain)
        if not endpoint or endpoint not in DOMAIN_CONNECT_PROVIDERS:
            cache.set(cache_key, False, 60 * 60)
            return None
        provider_settings = _fetch_provider_settings(endpoint, domain)
    except _ProviderUnreachable:
        return None

    provider_name = DOMAIN_CONNECT_PROVIDERS[endpoint]
    if not provider_settings:
        cache.set(cache_key, False, 60 * 60)
        return None

    result = {
        "provider_name": provider_name,
        "endpoint": endpoint,
        "url_sync_ux": provider_settings["urlSyncUX"],
    }
    cache.set(cache_key, result, 60 * 60)
    return result


def build_sync_apply_url(
    url_sync_ux: str,
    provider_id: str,
    service_id: str,
    domain: str,
    variables: dict[str, str],
    host: str | None = None,
    redirect_uri: str | None = None,
    private_key: RSAPrivateKey | None = None,
    key_id: str | None = None,
    group_ids: tuple[str, ...] = (),
) -> str:
    """Build a Domain Connect synchronous apply URL.

    Constructs the URL that the user's browser is redirected to in order to
    approve DNS record changes at their provider.

    If host is provided, it is included as a protocol-level parameter. The provider
    prefixes it to the host of each template record, which scopes the template to a
    subdomain. Templates that set hostRequired must get one.

    If group_ids is set, the provider applies only those template groups instead of all of them.

    If private_key is provided, the query string is signed with RS256 and
    sig= / key= parameters are appended (required by providers like Cloudflare).
    """
    base = f"{url_sync_ux}/v2/domainTemplates/providers/{provider_id}/services/{service_id}/apply"

    params: dict[str, str] = {"domain": domain}
    if host:
        params["host"] = host
    params.update(variables)
    if group_ids:
        params["groupId"] = ",".join(group_ids)
    if redirect_uri:
        params["redirect_uri"] = redirect_uri

    query_string = urlencode(params)

    if private_key and key_id:
        signature = sign_query_string(query_string, private_key)
        query_string += "&" + urlencode({"sig": signature, "key": key_id})

    return f"{base}?{query_string}"


def sign_query_string(query_string: str, private_key: RSAPrivateKey) -> str:
    """RSA-SHA256 sign a query string and return the base64-encoded signature."""
    signature_bytes = private_key.sign(
        query_string.encode("utf-8"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return base64.b64encode(signature_bytes).decode("ascii")


def get_signing_key() -> RSAPrivateKey | None:
    """Load the Domain Connect signing key from settings.

    Returns None if DOMAIN_CONNECT_PRIVATE_KEY is not configured.
    """
    pem = getattr(settings, "DOMAIN_CONNECT_PRIVATE_KEY", None)
    if not pem:
        return None
    key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    if not isinstance(key, RSAPrivateKey):
        raise ValueError("DOMAIN_CONNECT_PRIVATE_KEY must be an RSA private key")
    return key


def get_key_id() -> str:
    """Return the key identifier used for DNS-based public key publication."""
    return getattr(settings, "DOMAIN_CONNECT_KEY_ID", "_dcpubkeyv1")


@frozen
class DomainParts:
    root_domain: str
    host: str


def extract_root_domain_and_host(full_domain: str, *, include_private_suffixes: bool = False) -> DomainParts:
    """Split a full domain into its root domain and host prefix.

    Examples:
        "ph.example.com"            → ("example.com", "ph")
        "track.sub.example.co.uk"   → ("example.co.uk", "track.sub")
        "example.com"               → ("example.com", "")

    Uses the Public Suffix List via tldextract for correct TLD handling.
    """
    full_domain = full_domain.rstrip(".")
    ext = tldextract.extract(full_domain, include_psl_private_domains=include_private_suffixes)
    if ext.suffix:
        root = f"{ext.domain}.{ext.suffix}"
    else:
        root = ext.domain or full_domain
    return DomainParts(root_domain=root, host=ext.subdomain)


def get_service_id_for_region(service_prefix: str) -> str:
    """Return the service ID suffix based on the current cloud deployment region."""
    region = getattr(settings, "CLOUD_DEPLOYMENT", None)
    if region and region.upper() == "EU":
        return f"{service_prefix}-eu"
    return f"{service_prefix}-us"


def get_available_providers() -> list[dict[str, str]]:
    """Return the list of supported Domain Connect providers for UI display.

    Used when auto-detection fails so the user can manually select their provider.
    """
    return [{"endpoint": endpoint, "name": str(name)} for endpoint, name in DOMAIN_CONNECT_PROVIDERS.items()]


# --- Context resolvers ---


@frozen
class DomainConnectContext:
    """The Domain Connect parameters for one use case.

    Discovery and provider settings are always keyed on `root_domain`, because the
    `_domainconnect` TXT record lives at the registrable domain and never at a
    subdomain. `host` is the subdomain prefix, which scopes the template records to
    the part of the zone the user configured. Keep the two apart, or a subdomain
    fails discovery at its DNS provider.
    """

    root_domain: str
    host: str
    service_id: str
    variables: dict[str, str]
    group_ids: tuple[str, ...] = ()


# Cloudflare ignores TXT conflict matching and would publish a second, invalidating DMARC record.
EMAIL_TEMPLATE_GROUPS_WITHOUT_DMARC: tuple[str, ...] = ("verification", "dkim", "spf", "mailfrom")


def resolve_email_context(
    integration_id: int,
    team_id: int,
    *,
    on_domain_verified: Callable[["IntegrationRecord"], None] | None = None,
) -> DomainConnectContext:
    """Resolve Domain Connect parameters for an email integration.

    Triggers SES verification to get current tokens, then extracts the
    template variables needed for the email-verification template.

    Raises `IntegrationNotFound` before any SES call when the team has no email
    integration with this id.
    """
    from posthog.integrations import IntegrationManager
    from posthog.models.integration import EmailIntegration
    from posthog.models.integration.email import is_valid_mail_from_subdomain

    instance = IntegrationManager.email.credentials.get(team_id, integration_id)

    email_integration = EmailIntegration(instance)
    verification_result = email_integration.verify(
        on_domain_verified=(lambda: on_domain_verified(instance)) if on_domain_verified else None
    )

    dns_records = verification_result.get("dnsRecords", [])
    domain_parts = extract_root_domain_and_host(instance.config.get("domain", ""))
    mail_from_subdomain = instance.config.get("mail_from_subdomain", "feedback")
    if not is_valid_mail_from_subdomain(mail_from_subdomain):
        raise ValueError("The stored MAIL FROM subdomain is not a DNS name, so it cannot be a record host.")

    verify_token = ""
    dkim_tokens: list[str] = []
    ses_region = getattr(settings, "SES_REGION", "us-east-1")

    for record in dns_records:
        if record.get("type") == "verification" and record.get("recordType") == "TXT":
            if record.get("recordHostname", "").startswith("_amazonses"):
                verify_token = record.get("recordValue", "")
        elif record.get("type") == "dkim":
            hostname = record.get("recordHostname", "")
            token = hostname.split("._domainkey.")[0] if "._domainkey." in hostname else ""
            if token:
                dkim_tokens.append(token)

    if not verify_token or len(dkim_tokens) < 3:
        raise ValueError("Could not extract all required SES tokens. Please retry domain verification first.")

    service_id = get_service_id_for_region("email-verification")
    variables = {
        "verifyToken": verify_token,
        "dkim1": dkim_tokens[0],
        "dkim2": dkim_tokens[1],
        "dkim3": dkim_tokens[2],
        "mailFromSub": mail_from_subdomain,
        "sesRegion": ses_region,
    }
    group_ids = (
        () if _dmarc_absence_confirmed(instance.config.get("domain", "")) else EMAIL_TEMPLATE_GROUPS_WITHOUT_DMARC
    )
    # The template variables are bare SES tokens and a subdomain label, so they stay
    # the same when the records move from the full sender domain to root plus host.
    return DomainConnectContext(
        root_domain=domain_parts.root_domain,
        host=domain_parts.host,
        service_id=service_id,
        variables=variables,
        group_ids=group_ids,
    )


def resolve_proxy_context(proxy_record_id: str, organization_id: str) -> DomainConnectContext:
    """Resolve Domain Connect parameters for a proxy record.

    Extracts the root domain and host from the proxy record's full domain.
    """
    from posthog.models import ProxyRecord

    record = ProxyRecord.objects.get(id=proxy_record_id, organization_id=organization_id)
    domain_parts = extract_root_domain_and_host(record.domain)

    service_id = get_service_id_for_region("reverse-proxy")
    variables = {
        "target": record.target_cname,
    }
    return DomainConnectContext(
        root_domain=domain_parts.root_domain,
        host=domain_parts.host,
        service_id=service_id,
        variables=variables,
    )


def generate_apply_url(
    domain: str,
    service_id: str,
    variables: dict[str, str],
    host: str | None = None,
    provider_endpoint: str | None = None,
    redirect_uri: str | None = None,
    group_ids: tuple[str, ...] = (),
) -> str:
    """Generate a Domain Connect apply URL, either via auto-discovery or a specific provider.

    Handles signing automatically if a private key is configured.
    """
    # 1. Resolve the provider endpoint
    if provider_endpoint:
        endpoint = provider_endpoint
    else:
        discovery = discover_domain_connect(domain)
        if not discovery:
            raise ValueError("Domain Connect is not available for this domain's DNS provider")
        endpoint = discovery["endpoint"]

    if endpoint not in DOMAIN_CONNECT_PROVIDERS:
        raise ValueError(f"Unsupported provider endpoint: {endpoint}")

    # 2. Check signing requirements
    signing_key = get_signing_key()
    key_id = get_key_id() if signing_key else None

    if endpoint in PROVIDERS_REQUIRING_SIGNING and not signing_key:
        raise DomainConnectSigningKeyMissing(
            f"Provider {DOMAIN_CONNECT_PROVIDERS.get(endpoint, endpoint)} "
            "requires request signing but DOMAIN_CONNECT_PRIVATE_KEY is not configured"
        )

    # 3. Fetch provider settings to get urlSyncUX (cached by _fetch_provider_settings)
    try:
        provider_settings = _fetch_provider_settings(endpoint, domain)
    except _ProviderUnreachable as error:
        raise ValueError(f"Could not reach provider: {endpoint}") from error
    if not provider_settings:
        raise ValueError(f"Could not fetch settings from provider: {endpoint}")

    return build_sync_apply_url(
        url_sync_ux=provider_settings["urlSyncUX"],
        provider_id="posthog.com",
        service_id=service_id,
        domain=domain,
        variables=variables,
        host=host,
        redirect_uri=redirect_uri,
        private_key=signing_key,
        key_id=key_id,
        group_ids=group_ids,
    )


def _txt_value(rdata: TXTBase) -> str:
    return "".join(s.decode("utf-8") if isinstance(s, bytes) else s for s in rdata.strings).strip()


def _dmarc_absence_confirmed(domain: str) -> bool:
    if is_cloud() and (oob_domain := matched_oob_domain(domain)) is not None:
        logger.info("security.oob_domain_seen domain=%s guard=domain_connect", oob_domain)
        # Same answer as a lookup that failed: absence is not confirmed, so no caller claims it.
        return False
    return all(_no_dmarc_record_at(name) for name in dict.fromkeys((domain, organizational_domain(domain))))


def organizational_domain(domain: str) -> str:
    return _DOMAIN_PARTS(domain).top_domain_under_public_suffix or domain


def _no_dmarc_record_at(domain: str) -> bool:
    try:
        answers = dns.resolver.resolve(f"_dmarc.{domain}", "TXT", lifetime=5)
        return not any(_DMARC_RECORD.match(_txt_value(rdata)) for rdata in answers)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return True
    except Exception:
        logger.warning("DMARC lookup failed for %s", domain, exc_info=True)
        return False


def _lookup_domain_connect_endpoint(domain: str) -> str | None:
    """DNS TXT lookup for _domainconnect.{domain}.

    Returns the first TXT record value or None if not found.
    """
    if is_cloud() and (oob_domain := matched_oob_domain(domain)) is not None:
        logger.info("security.oob_domain_seen domain=%s guard=domain_connect", oob_domain)
        return None
    try:
        answers = dns.resolver.resolve(f"_domainconnect.{domain}", "TXT")
        for rdata in answers:
            txt_value = _txt_value(rdata)
            if txt_value:
                return txt_value
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        pass
    except dns.exception.DNSException as error:
        raise _ProviderUnreachable(f"No DNS answer for _domainconnect.{domain}") from error
    except Exception:
        logger.exception("Unexpected error during Domain Connect DNS lookup for %s", domain)
    return None


def _fetch_provider_settings(endpoint: str, domain: str) -> dict | None:
    """Fetch Domain Connect settings from a provider.

    GET https://{endpoint}/v2/{domain}/settings
    Returns the parsed JSON or None on failure.
    """
    cache_key = f"domain_connect:settings:{endpoint}:{domain}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached if cached is not False else None

    url = f"https://{endpoint}/v2/{domain}/settings"
    try:
        resp = requests.get(url, timeout=10)
    except requests.RequestException as error:
        logger.warning("Failed to fetch Domain Connect settings from %s", url)
        raise _ProviderUnreachable(f"Could not reach {url}") from error
    # A 4xx means the provider does not serve this domain. A timeout, a rate limit, a 5xx or a garbled
    # body says nothing about it.
    if resp.status_code in TRANSIENT_HTTP_STATUSES or resp.status_code >= 500:
        logger.warning("Domain Connect settings at %s answered %s", url, resp.status_code)
        raise _ProviderUnreachable(f"{url} answered {resp.status_code}")
    if not resp.ok:
        cache.set(cache_key, False, 60 * 60)
        return None
    try:
        data = resp.json()
    except ValueError as error:
        logger.warning("Domain Connect settings at %s are not JSON", url)
        raise _ProviderUnreachable(f"{url} answered malformed JSON") from error
    if not isinstance(data, dict) or "urlSyncUX" not in data:
        cache.set(cache_key, False, 60 * 60)
        return None
    cache.set(cache_key, data, 60 * 60)
    return data
