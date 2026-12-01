"""Set the `email_providers` organization property for organizations scanned before the property existed.

A one-off, safe to run again: each send carries the full list.

Usage:
    python manage.py fill_organization_email_providers
    python manage.py fill_organization_email_providers --apply --limit 5
    python manage.py fill_organization_email_providers --apply
"""

from argparse import ArgumentParser
from collections import Counter
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

import posthoganalytics

from posthog.ph_client import self_hosted_capture_reaches_posthog

from products.wizard.backend.facade.api import (
    organization_email_providers,
    organization_ids_with_email_providers,
    send_organization_email_providers,
)


class Command(BaseCommand):
    help = "Set the email_providers organization property from the email providers that wizard scans already found."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--apply", action="store_true", help="Send the property. Without it, only counts.")
        parser.add_argument("--limit", type=int, help="Stop after this many organizations.")
        parser.add_argument("--organization-id", type=UUID, help="Only this organization.")

    def handle(self, *args: Any, **options: Any) -> None:
        limit: int | None = options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1")

        errors: list[Exception] = []
        client = self._client(errors) if options["apply"] else None
        organizations = 0
        organizations_per_provider: Counter[str] = Counter()
        try:
            for batch in organization_ids_with_email_providers(limit=limit, organization_id=options["organization_id"]):
                queued: dict[str, list[str]] = {}
                for organization_id in batch:
                    providers = organization_email_providers(organization_id)
                    if not providers:
                        # The replica can still list rows that the writer has deleted.
                        continue
                    if client:
                        self._send(client, organization_id, providers)
                    queued[organization_id] = providers
                    organizations += 1
                    organizations_per_provider.update(providers)
                if client:
                    self._flush(client, errors, organizations)
                    # A scan between the read and the flush sends a newer list that this batch can overwrite.
                    # Sending the current list again after the flush leaves the newer list last.
                    changed = {
                        organization_id: current
                        for organization_id, providers in queued.items()
                        if (current := organization_email_providers(organization_id)) != providers
                    }
                    for organization_id, providers in changed.items():
                        self._send(client, organization_id, providers)
                    if changed:
                        self._flush(client, errors, organizations)
                        self.stdout.write(f"Sent {len(changed)} organizations again, a scan changed their list")
                self.stdout.write(f"{'Sent' if client else 'Counted'} {organizations} organizations so far")
        finally:
            if client:
                client.shutdown()

        for provider, count in sorted(organizations_per_provider.items()):
            self.stdout.write(f"{provider}: {count}")
        self.stdout.write(
            f"{'Sent' if client else 'Dry run, nothing sent. Would send'} email_providers "
            f"for {organizations} organizations"
        )

    @staticmethod
    def _send(client: posthoganalytics.Client, organization_id: str, providers: list[str]) -> None:
        if send_organization_email_providers(organization_id, providers, client=client) is None:
            raise CommandError("An event was not queued. Run again to resend everything.")

    @staticmethod
    def _flush(client: posthoganalytics.Client, errors: list[Exception], organizations: int) -> None:
        client.flush(timeout_seconds=None)
        if errors:
            raise CommandError(
                f"Sending failed after at most {organizations} organizations: {errors[0]}. "
                "Run again to resend everything."
            )

    @staticmethod
    def _client(errors: list[Exception]) -> posthoganalytics.Client:
        api_key = posthoganalytics.api_key
        if api_key is None or posthoganalytics.disabled or self_hosted_capture_reaches_posthog():
            raise CommandError("Analytics capture is off in this process, or this is a self-hosted instance.")
        # The shared client cannot report failed sends. Its key and host are reused, so the events land in the
        # project that scans send to.
        return posthoganalytics.Client(
            api_key,
            host=posthoganalytics.host,
            super_properties=posthoganalytics.super_properties,
            on_error=lambda error, _batch: errors.append(error),
        )
