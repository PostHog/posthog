from products.messaging.backend.provider_imports.base import ImportProvider
from products.messaging.backend.provider_imports.customerio import CustomerIOImportProvider
from products.messaging.backend.provider_imports.loops import LoopsImportProvider
from products.messaging.backend.provider_imports.mailchimp import MailchimpImportProvider
from products.messaging.backend.provider_imports.mailgun import MailgunImportProvider
from products.messaging.backend.provider_imports.mailtrap import MailtrapImportProvider
from products.messaging.backend.provider_imports.postmark import PostmarkImportProvider
from products.messaging.backend.provider_imports.resend import ResendImportProvider
from products.messaging.backend.provider_imports.sendgrid import SendGridImportProvider

# Add a provider here, and its key to ImportProviderKey, to make it importable.
PROVIDERS: dict[str, ImportProvider] = {
    provider.key: provider
    for provider in (
        CustomerIOImportProvider(),
        ResendImportProvider(),
        PostmarkImportProvider(),
        SendGridImportProvider(),
        MailgunImportProvider(),
        MailchimpImportProvider(),
        LoopsImportProvider(),
        MailtrapImportProvider(),
    )
}


class UnknownImportProvider(Exception):
    pass


def get_provider(key: str) -> ImportProvider:
    provider = PROVIDERS.get(key)
    if provider is None:
        raise UnknownImportProvider(key)
    return provider
