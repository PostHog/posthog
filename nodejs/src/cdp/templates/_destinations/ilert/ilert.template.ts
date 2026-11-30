import { HogFunctionTemplate } from '~/cdp/types'

export const template: HogFunctionTemplate = {
    free: true,
    status: 'beta',
    type: 'destination',
    id: 'template-ilert',
    name: 'ilert',
    description: 'Creates, accepts or resolves an alert in ilert',
    icon_url: '/static/services/ilert.png',
    category: ['Monitoring & Alerts'],
    code_language: 'hog',
    code: `
let eventType := inputs.event_type
if (not has(['ALERT', 'ACCEPT', 'RESOLVE'], eventType)) {
    throw Error(f'Unsupported event type "{eventType}". Use ALERT, ACCEPT or RESOLVE.')
}

if (eventType != 'ALERT' and empty(inputs.alert_key)) {
    throw Error(f'An alert key is required to {lower(eventType)} an alert.')
}

let summary := inputs.summary
if (empty(summary)) {
    summary := 'PostHog event'
}

let body := {
    'apiKey': inputs.api_key,
    'eventType': eventType,
    'summary': summary
}

if (notEmpty(inputs.alert_key)) {
    body['alertKey'] := inputs.alert_key
}

if (eventType == 'ALERT') {
    if (notEmpty(inputs.details)) {
        body['details'] := inputs.details
    }
    if (has(['HIGH', 'LOW'], inputs.priority)) {
        body['priority'] := inputs.priority
    }
    if (notEmpty(inputs.custom_details)) {
        body['customDetails'] := inputs.custom_details
    }
    if (notEmpty(inputs.links)) {
        body['links'] := inputs.links
    }
}

let res := fetch('https://api.ilert.com/api/events', {
    'method': 'POST',
    'headers': {
        'Content-Type': 'application/json'
    },
    'body': body
})

if (res.status >= 200 and res.status < 300) {
    return
}

// ilert answers 400 when there is no open alert for the key, or when the alert is already accepted.
// The alert is already in the state the event asks for, so this is not a delivery failure.
let code := typeof(res.body) == 'object' ? res.body.code : null
if (res.status == 400 and eventType != 'ALERT' and has(['NONE_OPEN_FOR_KEY', 'ALREADY_ACCEPTED', 'ALREADY_RESOLVED'], code)) {
    print(f'ilert has nothing to {lower(eventType)} for alert key {inputs.alert_key}: {code}')
    return
}

throw Error(f'ilert rejected the event: {res.status}: {res.body}')
`,
    inputs_schema: [
        {
            key: 'api_key',
            type: 'string',
            label: 'Alert source API key',
            description: 'The integration key of the ilert alert source that should receive the events.',
            secret: true,
            required: true,
        },
        {
            key: 'event_type',
            type: 'choice',
            label: 'Event type',
            description:
                'Alert opens an alert, or adds to the open alert with the same alert key. Accept and resolve update the open alert with the same alert key.',
            choices: [
                { label: 'Alert', value: 'ALERT' },
                { label: 'Accept', value: 'ACCEPT' },
                { label: 'Resolve', value: 'RESOLVE' },
            ],
            default: 'ALERT',
            secret: false,
            required: true,
        },
        {
            key: 'alert_key',
            type: 'string',
            label: 'Alert key',
            description:
                'Events with the same key update one alert. Accept and resolve need it. If you leave it empty, ilert opens a new alert for each event.',
            default: '',
            secret: false,
            required: false,
        },
        {
            key: 'summary',
            type: 'string',
            label: 'Summary',
            description: 'The alert title.',
            default: '{event.event} by {person.name}',
            secret: false,
            required: true,
        },
        {
            key: 'details',
            type: 'string',
            label: 'Details',
            description: 'The alert description.',
            default: '',
            secret: false,
            required: false,
        },
        {
            key: 'priority',
            type: 'choice',
            label: 'Priority',
            description: 'Alert source default uses the priority set on the alert source in ilert.',
            choices: [
                { label: 'Alert source default', value: 'DEFAULT' },
                { label: 'High', value: 'HIGH' },
                { label: 'Low', value: 'LOW' },
            ],
            default: 'DEFAULT',
            secret: false,
            required: true,
        },
        {
            key: 'custom_details',
            type: 'json',
            label: 'Custom details',
            description: 'Extra data that ilert shows on the alert and can use in alert source templates and rules.',
            default: { event: '{event}', person: '{person}' },
            secret: false,
            required: false,
        },
        {
            key: 'links',
            type: 'json',
            label: 'Links',
            description: 'A list of links with href and text that ilert shows on the alert.',
            default: [{ href: '{event.url}', text: 'View event in PostHog' }],
            secret: false,
            required: false,
        },
    ],
}
