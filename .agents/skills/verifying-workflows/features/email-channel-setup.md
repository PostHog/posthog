# Email channel setup

The user verifies a sending domain and adds senders, in a wizard or from the Channels tab.

## Sub-features

- `domain-wizard`: "Which domain should your emails come from?"
- `dns-records`: Domain Connect, or records added by hand.
- `verification`: "Checking your settings…", then "Your records are in place".
- `add-sender`: "Add your own sender".
- `test-sender-row`: see [test-sender.md](test-sender.md).

## How to get to it

- UI: `/workflows/channels` and `/workflows/channels/email/:id` (`frontend/Channels/EmailDomain/EmailDomainScene.tsx`, `emailDomainWizardLogic.ts`).
- API, under `/api/environments/:id/integrations/`: `POST` with `kind=email`, `POST :id/email/verify`, `GET :id/email/status`, `PATCH :id/email`, `GET domain-connect/check`, `POST domain-connect/apply-url`.
- Flag: `messaging-ses` (provider select).
- Code: `posthog/models/integration/email.py`, `backend/providers/ses.py`, `backend/providers/maildev.py`.

## Driving it with control

Unproven.
On this stack the wizard offers the maildev provider, which is created verified and sends to the same maildev inbox `control check` reads.
That inbox exists only under `control launch`: the `workflows` intent alone starts no maildev, so the sender looks verified while every send fails.

## Gotchas

- The maildev provider is accepted only with `DEBUG` on, and Node sends to it only in dev or test.
- `control launch` points every Django SES v2 client at the SES stand-in (`AWS_ENDPOINT_URL_SESV2`). The stand-in answers only `SendEmail` and `GetTenant`, so SES domain calls fail with `UnknownOperationException`, as they would without AWS credentials.
