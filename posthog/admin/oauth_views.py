from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.html import json_script


def admin_auth_check(request: HttpRequest) -> JsonResponse:
    """
    Returns 200 only for a staff user who passed AdminOAuth2Middleware. The middleware answers 403 for
    an unverified staff user, and lets other users through to this view.
    """
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"authenticated": False}, status=403)
    return JsonResponse({"authenticated": True})


def admin_oauth_success(request: HttpRequest) -> HttpResponse:
    nonce = getattr(request, "csp_nonce", "")
    attempt = json_script(request.GET.get("attempt", ""), "admin-oauth2-attempt")
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Authentication Complete</title>
    </head>
    <body>
        <h1>Authentication Successful</h1>
        <p>This window will close automatically.</p>
        {attempt}
        <script nonce="{nonce}">
            // Anyone can open this page, so the opener only accepts the attempt ID it generated.
            const attempt = JSON.parse(document.getElementById('admin-oauth2-attempt').textContent);
            if (window.opener && !window.opener.closed) {{
                window.opener.postMessage({{ type: 'oauth2_complete', attempt }}, window.location.origin);
            }}
            // Cross-Origin-Opener-Policy removes window.opener after the redirect through Google,
            // so also post on a same-origin channel. adminLoginAs.ts listens on this channel name.
            if ('BroadcastChannel' in window) {{
                const channel = new BroadcastChannel('posthog_admin_oauth2');
                channel.postMessage({{ type: 'oauth2_complete', attempt }});
                channel.close();
            }}

            window.close();
        </script>
    </body>
    </html>
    """
    return HttpResponse(html)
