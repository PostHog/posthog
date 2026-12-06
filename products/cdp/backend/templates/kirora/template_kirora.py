from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC

# Kirora answers 200 with what became of each call: a call it refuses (an invalid email,
# properties over its size limit) is listed under `refused`, not sent as an HTTP error.
RESPONSE_CHECK = """
if (res.status >= 400) {
    throw Error(f'Error from api.kirora.io (status {res.status}): {res.body}')
}

if (not empty(res.body.data.refused)) {
    let refusal := res.body.data.refused[1]
    throw Error(f'Kirora refused the call ({refusal.code}): {refusal.message}')
}

if (not empty(res.body.data.skipped)) {
    print(f'Kirora skipped the call: {res.body.data.skipped[1].reason}')
}
"""

API_KEY_INPUT = {
    "key": "apiKey",
    "type": "string",
    "label": "Kirora API key",
    "description": "Create it in Kirora under Integrations → PostHog. It needs the contacts:write and events:write scopes.",
    "default": "",
    "secret": True,
    "required": True,
}

USER_ID_INPUT = {
    "key": "userId",
    "type": "string",
    "label": "User ID",
    "description": "Your own ID for the user (what you pass to posthog.identify()). It becomes the contact's external ID in Kirora.",
    "default": "{event.distinct_id}",
    "secret": False,
    "required": False,
}

EMAIL_INPUT = {
    "key": "email",
    "type": "string",
    "label": "Email of the user",
    "description": "Finds a contact you imported into Kirora by email, rather than creating a second one.",
    "default": "{person.properties.email}",
    "secret": False,
    "required": False,
}

# Kirora keeps no anonymous contacts. An anonymous user still has a distinct ID, so only
# people with an email are sent unless the filter is changed.
PEOPLE_WITH_EMAIL = [
    {"key": "email", "value": "is_set", "operator": "is_set", "type": "person"},
]

template: HogFunctionTemplateDC = HogFunctionTemplateDC(
    status="beta",
    free=False,
    type="destination",
    id="template-kirora",
    name="Kirora",
    description="Create and update contacts in Kirora",
    icon_url="/static/services/kirora.png",
    category=["Email Marketing"],
    code_language="hog",
    code=(
        """
if (empty(inputs.userId) and empty(inputs.email)) {
    print('No user ID or email set. Skipping...')
    return
}

let traits := {}

if (inputs.include_all_properties) {
    for (let key, value in person.properties) {
        if (not empty(value) and not key like '$%') {
            traits[key] := value
        }
    }
}

for (let key, value in inputs.properties) {
    if (not empty(value)) {
        traits[key] := value
    }
}

if (not empty(inputs.email)) {
    traits['email'] := inputs.email
}

let payload := {
    'type': 'identify',
    'messageId': event.uuid,
    'timestamp': event.timestamp,
    'traits': traits,
}

if (not empty(inputs.userId)) {
    payload['userId'] := inputs.userId
}

let res := fetch('https://api.kirora.io/segment/v1/identify', {
    'method': 'POST',
    'headers': {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {inputs.apiKey}',
    },
    'body': payload
})
"""
        + RESPONSE_CHECK
    ).strip(),
    inputs_schema=[
        API_KEY_INPUT,
        USER_ID_INPUT,
        EMAIL_INPUT,
        {
            "key": "include_all_properties",
            "type": "boolean",
            "label": "Include all person properties",
            "description": "Sends every non-empty person property whose name does not start with $. Values in the mapping below override them.",
            "default": False,
            "secret": False,
            "required": True,
        },
        {
            "key": "properties",
            "type": "dictionary",
            "label": "Contact properties",
            "description": "firstName, lastName and phone fill the contact's fields in Kirora; other keys become contact attributes.",
            "default": {
                "firstName": "{person.properties.firstname}",
                "lastName": "{person.properties.lastname}",
            },
            "secret": False,
            "required": False,
        },
    ],
    filters={
        "events": [
            {"id": "$identify", "name": "$identify", "type": "events", "order": 0},
            {"id": "$set", "name": "$set", "type": "events", "order": 1},
        ],
        "properties": PEOPLE_WITH_EMAIL,
        "actions": [],
        "filter_test_accounts": True,
    },
)

template_send_event: HogFunctionTemplateDC = HogFunctionTemplateDC(
    status="beta",
    free=False,
    type="destination",
    id="template-kirora-event",
    name="Kirora",
    description="Send events to Kirora",
    icon_url="/static/services/kirora.png",
    category=["Email Marketing"],
    code_language="hog",
    code=(
        """
if (empty(inputs.userId) and empty(inputs.email)) {
    print('No user ID or email set. Skipping...')
    return
}

// PostHog's own events ($autocapture, $feature_flag_called, ...) would fill the
// workspace's event names; page and screen views go as Kirora's page and screen calls.
let type := 'track'
if (event.event == '$pageview') {
    type := 'page'
} else if (event.event == '$screen') {
    type := 'screen'
} else if (event.event like '$%') {
    print(f'{event.event} is a PostHog event. Skipping...')
    return
}

let properties := {}

if (inputs.include_all_properties) {
    for (let key, value in event.properties) {
        if (not empty(value) and not key like '$%') {
            properties[key] := value
        }
    }
}

for (let key, value in inputs.properties) {
    if (not empty(value)) {
        properties[key] := value
    }
}

let payload := {
    'type': type,
    'messageId': event.uuid,
    'timestamp': event.timestamp,
    'properties': properties,
}

if (type == 'track') {
    payload['event'] := event.event
}

if (not empty(inputs.userId)) {
    payload['userId'] := inputs.userId
}

if (not empty(inputs.email)) {
    payload['context'] := {'traits': {'email': inputs.email}}
}

let res := fetch(f'https://api.kirora.io/segment/v1/{type}', {
    'method': 'POST',
    'headers': {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {inputs.apiKey}',
    },
    'body': payload
})
"""
        + RESPONSE_CHECK
    ).strip(),
    inputs_schema=[
        API_KEY_INPUT,
        USER_ID_INPUT,
        EMAIL_INPUT,
        {
            "key": "include_all_properties",
            "type": "boolean",
            "label": "Include all event properties",
            "description": "Sends every non-empty event property whose name does not start with $. Values in the mapping below override them.",
            "default": False,
            "secret": False,
            "required": True,
        },
        {
            "key": "properties",
            "type": "dictionary",
            "label": "Event properties",
            "description": "Properties to send with the event, and their values. A page view is a Page Viewed event in Kirora, a screen view a Screen Viewed event.",
            "default": {
                "url": "{event.properties.$current_url}",
            },
            "secret": False,
            "required": False,
        },
    ],
    filters={
        "events": [],
        "properties": PEOPLE_WITH_EMAIL,
        "actions": [],
        "filter_test_accounts": True,
    },
)
