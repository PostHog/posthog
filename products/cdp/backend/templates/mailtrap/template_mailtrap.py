from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC

# See https://api-docs.mailtrap.io/docs/mailtrap-api-docs/67f1d70aeb62c-send-email-including-templates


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

let res := fetch(f'https://{inputs.host}/api/send', {
    'method': 'POST',
    'headers': {
        'Authorization': f'Bearer {inputs.api_token}',
        'Content-Type': 'application/json'
    },
    'body': {
        'from': { 'email': inputs.template.from },
        'to': [{ 'email': inputs.template.to }],
        'subject': inputs.template.subject,
        'text': inputs.template.text,
        'html': inputs.template.html
    }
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
