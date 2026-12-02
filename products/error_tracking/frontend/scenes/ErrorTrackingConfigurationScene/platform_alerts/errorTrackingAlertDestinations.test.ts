import { describeDestination, destinationUrlError, recipientSelectionError } from './errorTrackingAlertDestinations'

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

it.each([
    [[], [], 'Choose at least one project member or organization role.'],
    [[10], ['0192a5b0-0000-7000-8000-000000000001'], undefined],
    [
        Array.from({ length: 20 }, (_, i) => i + 1),
        ['0192a5b0-0000-7000-8000-000000000001'],
        'Choose at most 20 members and roles in total.',
    ],
] as const)('validates the combined recipient selection %j %j', (userIds, roleIds, error) => {
    expect(recipientSelectionError({ userIds: [...userIds], roleIds: [...roleIds] })).toBe(error)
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
