from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC

# See https://docs.mailtrap.io/api-docs/email-sending/transactional/send-transactional-email.md


template_mailtrap_send_email: HogFunctionTemplateDC = HogFunctionTemplateDC(
    status="stable",
    free=False,
    type="destination",
    id="template-mailtrap-send-email",
    name="Mailtrap",
    description="Send emails using the Mailtrap Email API",
    icon_url="/static/services/mailtrap.png",
    category=["Email Marketing"],
    code_language="hog",
    code="""
if (empty(inputs.template.to)) {
    return false
}

fun parseAddress(address) {
    let email := extractRegex(address, '<([^>]+)>')
    if (empty(email)) {
        return { 'email': trim(address) }
    }
    let name := trim(extractRegex(address, '^([^<]*)<'))
    if (empty(name)) {
        return { 'email': email }
    }
    return { 'email': email, 'name': name }
}

let recipients := arrayFilter(address -> not empty(trim(address)), splitByString(',', inputs.template.to))

let body := {
    'from': parseAddress(inputs.template.from),
    'to': arrayMap(address -> parseAddress(address), recipients),
    'subject': inputs.template.subject
}

// Mailtrap rejects an empty text or html part, so send only the parts the template fills
if (not empty(inputs.template.text)) {
    body.text := inputs.template.text
}
if (not empty(inputs.template.html)) {
    body.html := inputs.template.html
}

let res := fetch(f'https://{inputs.host}/api/send', {
    'method': 'POST',
    'headers': {
        'Authorization': f'Bearer {inputs.api_token}',
        'Content-Type': 'application/json'
    },
    'body': body
})

if (res.status >= 400) {
    throw Error(f'Error from Mailtrap API (status {res.status}): {res.body}')
}
""".strip(),
    inputs_schema=[
        {
            "key": "api_token",
            "type": "string",
            "label": "Mailtrap API token",
            "description": "A Mailtrap API token with access to your sending domain",
            "secret": True,
            "required": True,
        },
        {
            "key": "host",
            "type": "choice",
            "choices": [
                {
                    "label": "Transactional (send.api.mailtrap.io)",
                    "value": "send.api.mailtrap.io",
                },
                {
                    "label": "Bulk (bulk.api.mailtrap.io)",
                    "value": "bulk.api.mailtrap.io",
                },
            ],
            "label": "Sending stream",
            "default": "send.api.mailtrap.io",
            "secret": False,
            "required": True,
        },
        {
            "key": "template",
            "type": "email",
            "label": "Email template",
            "default": {
                "to": "{person.properties.email}",
            },
            "secret": False,
            "required": True,
        },
    ],
    filters={
        "events": [{"id": "", "name": "<email trigger event>", "type": "events", "order": 0}],
        "actions": [],
        "filter_test_accounts": True,
    },
)
