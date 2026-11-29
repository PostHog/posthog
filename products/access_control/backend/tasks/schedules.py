"""Celery beat schedules for access_control."""

from celery.schedules import crontab

# Daily backstop for GitHub team -> PostHog role reconciliation (webhooks handle real-time edits).
GITHUB_ROLE_SYNC_CRONTAB = crontab(minute="23", hour="3")
