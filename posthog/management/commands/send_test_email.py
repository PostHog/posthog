from django.core.management.base import BaseCommand, CommandError

from posthog.email import is_email_available
from posthog.tasks.email import send_canary_email


class Command(BaseCommand):
    help = "Send a test email to check the EMAIL_* env vars"

    def add_arguments(self, parser):
        parser.add_argument("to", help="Address to send the test email to")

    def handle(self, *args, **options):
        if not is_email_available(with_absolute_urls=True):
            raise CommandError("Email is off or not configured. Check EMAIL_ENABLED, EMAIL_HOST and SITE_URL.")
        send_canary_email(options["to"])
        self.stdout.write(f"Sent a test email to {options['to']}")
