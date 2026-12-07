import { describeDestination, destinationUrlError } from './errorTrackingAlertDestinations'

it.each([
    ['webhook', 'http://example.com/alerts', true],
    ['webhook', 'https://user:password@example.com/alerts', true],
    ['webhook', 'https://example.com:8443/alerts', false],
    ['discord', 'https://discord.com/api/webhooks/fake-id/fake-token', false],
    ['discord', 'https://discord.com:8443/api/webhooks/fake-id/fake-token', true],
    ['discord', 'https://discord.com.example.com/api/webhooks/fake-id/fake-token', true],
    ['teams', 'https://example.webhook.office.com/webhookb2/fake-id/IncomingWebhook/fake-token', false],
    ['teams', 'https://example.webhook.office.com/not-a-webhook', true],
] as const)('validates %s webhook %s before queuing it', (type, url, invalid) => {
    expect(!!destinationUrlError(type, url)).toBe(invalid)
})

it.each(['webhook', 'teams', 'discord'] as const)(
    'redacts unsaved %s credentials in the destination overview',
    (type) => {
        expect(
            describeDestination({ type, webhook_url: 'https://example.com/private/fake-token?secret=fake-value' })
                .detail
        ).toBe('https://example.com')
    }
)
