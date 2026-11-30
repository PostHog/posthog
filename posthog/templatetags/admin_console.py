from django import template
from django.db.models import Model

from posthog.admin.console.records import console_url_for

register = template.Library()

CONSOLE_HOME = "/admin/console/"
DJANGO_ADMIN_PREFIX = "/admin/"


@register.simple_tag
def admin_console_url(original: object = None) -> str:
    """Where the Django admin banner's "Open PostHog Admin" link goes: the console page of the record a change
    form shows, or the console home."""
    # Outside a change form `original` is not set, and the template passes an empty string.
    if not isinstance(original, Model):
        return CONSOLE_HOME
    return console_url_for(original) or CONSOLE_HOME


@register.filter
def opens_django_admin(href: object) -> bool:
    """Whether a console link leaves the console for Django admin. The shell marks those links, so a staff member
    knows before the click that the page has no reasons, audit or undo hints."""
    return isinstance(href, str) and href.startswith(DJANGO_ADMIN_PREFIX) and not href.startswith(CONSOLE_HOME)
