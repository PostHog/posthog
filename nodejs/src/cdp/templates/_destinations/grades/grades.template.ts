import { HogFunctionTemplate } from '~/cdp/types'

export const template: HogFunctionTemplate = {
    status: 'alpha',
    free: false,
    type: 'destination',
    id: 'template-grades',
    name: 'Grades.com',
    description:
        'Send a Grades.com review request when an event happens, such as a completed order. Each run emails a real customer of the business a request to leave a review. Ask every customer the same way: do not filter who gets a request by rating or sentiment, and do not offer anything in return for a review.',
    icon_url: '/static/services/grades.png',
    category: ['Customer Success'],
    code_language: 'hog',
    code: `
if (empty(inputs.email)) {
    print('No email address for this person. Skipping the review request.')
    return
}

let contact := {'email': inputs.email}
if (not empty(inputs.name)) {
    contact.name := inputs.name
}

let body := {
    'contact': contact,
    'channels': ['email']
}
if (not empty(inputs.external_ref)) {
    body.external_ref := inputs.external_ref
}
if (inputs.delay_minutes) {
    body.delay_minutes := inputs.delay_minutes
}

let businessId := encodeURLComponent(inputs.business_id)
let res := fetch(f'https://app.grades.com/api/v1/companies/{businessId}/review-requests', {
    'method': 'POST',
    'headers': {
        'Authorization': f'Bearer {inputs.api_key}',
        'Content-Type': 'application/json',
        'Accept': 'application/json'
    },
    'body': body
})

if (res.status >= 400) {
    throw Error(f'Error from app.grades.com (status {res.status}): {res.body}')
}

print(f'Grades.com accepted the review request (status {res.status})')
`,
    inputs_schema: [
        {
            key: 'api_key',
            type: 'string',
            label: 'API key',
            description: 'Create an API key in Grades.com at https://my.grades.com/connect.',
            secret: true,
            required: true,
        },
        {
            key: 'business_id',
            type: 'string',
            label: 'Business ID',
            description:
                'The uuid of the business location that asks for the review. GET https://app.grades.com/api/v1/companies lists the uuids your key can use.',
            secret: false,
            required: true,
        },
        {
            key: 'email',
            type: 'string',
            label: 'Customer email',
            description: 'Email address of the customer who gets the review request.',
            default: '{person.properties.email}',
            secret: false,
            required: true,
        },
        {
            key: 'name',
            type: 'string',
            label: 'Customer name',
            description: 'Name used to greet the customer in the email. Leave empty to send without a name.',
            default: '{person.properties.name ?? person.properties.first_name}',
            secret: false,
            required: false,
        },
        {
            key: 'external_ref',
            type: 'string',
            label: 'Reference',
            description:
                'A stable reference, at most 100 characters. Grades.com never sends twice for the same reference, so a retried event does not email the customer again. Use an order number, such as {event.properties.order_id}, to send once per order.',
            default: '{event.uuid}',
            secret: false,
            required: false,
        },
        {
            key: 'delay_minutes',
            type: 'number',
            label: 'Wait before sending (minutes)',
            description: 'Minutes to wait before the email goes out, from 0 to 43200 (30 days).',
            default: 0,
            secret: false,
            required: false,
        },
    ],
    filters: {
        events: [{ id: 'order completed', name: 'order completed', type: 'events', order: 0 }],
        actions: [],
        filter_test_accounts: true,
    },
}
