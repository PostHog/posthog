import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from posthog.email import EmailDeliveryError, EmailMessage, is_email_available, raise_if_delivery_rejected


class Command(BaseCommand):
    help = "Send a test email to check the EMAIL_* env vars"

    def add_arguments(self, parser):
        parser.add_argument("to", help="Address to send the test email to")

    def handle(self, *args, **options):
        if not is_email_available(with_absolute_urls=True):
            raise CommandError("Email is off or not configured. Check EMAIL_ENABLED, EMAIL_HOST and SITE_URL.")

        campaign_key = f"canary_email_{uuid.uuid4()}"
        message = EmailMessage(
            campaign_key=campaign_key,
            subject="This is a test email of your PostHog instance",
            template_name="canary_email",
            template_context={"site_url": settings.SITE_URL},
        )
        message.add_recipient(email=options["to"])
        try:
            message.send(send_async=False, retry=False)
            raise_if_delivery_rejected(campaign_key, options["to"])
        except EmailDeliveryError as e:
            raise CommandError(f"The email provider rejected the test email: {e}")
        except Exception as e:
            raise CommandError(f"Could not send the test email: {e}")
        self.stdout.write(f"Sent a test email to {options['to']}")
