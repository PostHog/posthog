from django.http import HttpRequest

from posthog.session.dbsc.protocol import parse_sf_string

_PLATFORM_HINT_HEADER = "Sec-CH-UA-Platform"
_KNOWN_PLATFORMS = frozenset({"Android", "Chrome OS", "Linux", "macOS", "Windows"})


def client_platform(request: HttpRequest) -> str | None:
    hint = parse_sf_string(request.headers.get(_PLATFORM_HINT_HEADER))
    if hint in _KNOWN_PLATFORMS:
        return hint
    user_agent = request.headers.get("User-Agent", "")
    if "Macintosh" in user_agent:
        return "macOS"
    if "Windows NT" in user_agent:
        return "Windows"
    return None
