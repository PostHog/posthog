import re
from ipaddress import ip_address
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit, urlunsplit

from django.conf import settings

_REPLY_URL = re.compile(r"""https?://[^\s<>()\[\]"']+""")


def connection_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "server"


def _origin(parts: SplitResult) -> tuple[str, str, int]:
    return parts.scheme, (parts.hostname or "").rstrip("."), parts.port or (443 if parts.scheme == "https" else 80)


def _local_host(host: str) -> bool:
    if host in {"host.docker.internal", "localhost", "localhost.localdomain", "0.0.0.0"} or host.endswith(".localhost"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _saved_app_path(parts: SplitResult) -> bool:
    path = unquote(parts.path)
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return False
    segments = path.strip("/").split("/")
    if segments[:1] == ["project"] and len(segments) >= 2 and segments[1].isdigit():
        segments = segments[2:]
    if any(segment in {"", ".", ".."} for segment in segments):
        return False
    if segments == ["sql"]:
        query = parse_qs(parts.query)
        return bool(query.get("open_insight") or query.get("open_view"))
    if segments[:1] in (["data-management"], ["data-warehouse"]):
        segments = segments[1:]
    return len(segments) >= 2 and segments[1] not in {"new", "list", "home", "all"}


def normalize_source_url(url: str) -> str:
    if "\\" in url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        return ""
    try:
        parts = urlsplit(url)
        if parts.scheme or parts.netloc:
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
                return ""
            origin = _origin(parts)
            app_origins = {
                _origin(urlsplit(value))
                for value in (settings.SITE_URL, getattr(settings, "SANDBOX_API_URL", None))
                if value
            }
            if origin not in app_origins and not _local_host(origin[1]):
                return url
        if _saved_app_path(parts):
            return urlunsplit(("", "", parts.path, parts.query, parts.fragment))
    except ValueError:
        return ""
    return ""


def normalize_reply_links(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        url = match.group()
        link = url.rstrip(".,;:!?")
        return (normalize_source_url(link) or link) + url[len(link) :]

    return _REPLY_URL.sub(replace, text)
