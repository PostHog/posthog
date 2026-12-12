import { HogFunctionTemplate } from '~/cdp/types'

export const template: HogFunctionTemplate = {
    status: 'beta',
    free: false,
    type: 'destination',
    id: 'template-sequenzy',
    name: 'Sequenzy',
    description:
        'Trigger Sequenzy email sequences from selected PostHog events. Filter for users who consented to receive email.',
    icon_url: '/static/services/sequenzy.png',
    category: ['User Engagement Platforms'],
    code_language: 'hog',
    code: `
if (empty(inputs.email)) {
    return
}
if (not match(inputs.companyId, '^[a-zA-Z0-9_-]+$')) {
    throw Error('Enter only the company ID from the Sequenzy webhook URL')
}

let properties := inputs.properties ?? {}
properties.email := inputs.email

let res := fetch(f'https://api.sequenzy.com/api/webhooks/posthog/{inputs.companyId}', {
    'method': 'POST',
    'headers': {
        'X-Webhook-Secret': inputs.webhookSecret,
        'Content-Type': 'application/json'
    },
    'body': {
        'event': {
            'event': event.event,
            'uuid': event.uuid,
            'timestamp': event.timestamp,
            'distinct_id': event.distinct_id,
            'properties': properties
        },
    }
})

if (res.status >= 400) {
    throw Error(f'Sequenzy webhook failed (status {res.status})')
}
`,
    inputs_schema: [
        {
            key: 'companyId',
            type: 'string',
            label: 'Sequenzy company ID',
            description:
                'In Sequenzy, open Settings → Integrations → PostHog. Copy only the final segment of the webhook URL.',
            required: true,
            secret: false,
        },
        {
            key: 'webhookSecret',
            type: 'string',
            label: 'Webhook secret',
            description: 'Copy the webhook secret from the same PostHog integration in Sequenzy.',
            required: true,
            secret: true,
        },
        {
            key: 'email',
            type: 'string',
            label: 'Subscriber email',
            description: 'Events without an email address are skipped. New addresses can create subscribers.',
            default: '{person.properties.email}',
            required: true,
            secret: false,
        },
        {
            key: 'properties',
            type: 'dictionary',
            label: 'Event properties',
            description: 'Only these mapped properties are sent alongside the event identifiers, timestamp and email.',
            default: {},
            required: false,
            secret: false,
        },
    ],
    filters: { events: [], actions: [], filter_test_accounts: true },
}
