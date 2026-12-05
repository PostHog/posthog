---
covers:
  api_routes:
    - projects:messaging/send
    - root:messaging/send
    - projects:messaging/emails
    - root:messaging/emails
    - projects:messaging/attachments
    - root:messaging/attachments
    - projects:transactional_email_log
    - projects:transactional_code_emails
    - projects:messaging_supabase_auth_emails
  webhooks:
    - '^supabase/(?P<team_id>\d+)/send-email/?$'
  scenes:
    - Transactional
    - TransactionalEmailLogEntry
    - TransactionalCodeEmail
---

# Transactional email

The user sends email from code with one API call, from a template or from emails defined in code.

## Sub-features

- `transactional-list` and `new-transactional-wizard` ("New transactional email").
- `send-from-code`: snippets and the first-send status.
- `email-log`: the log and one entry.
- `metrics` and `impact`.
- `code-emails`: emails defined in code.
- `delivery-webhooks`.
- `supabase-auth-emails`.
- `make-transactional`: turn a template into a transactional email.

## How to get to it

- UI: `/transactional`, `/transactional/new`, `/transactional/log`, `/transactional/log/:id`, `/transactional/metrics`, `/transactional/webhooks`, `/transactional/code-emails/:id` (`frontend/Transactional/TransactionalScene.tsx`).
- API: `messaging/send` and `messaging/emails` with a project secret API key; `transactional_email_log` (`activity`, `stats`, `stats_over_time`, `results`, `impact`), `transactional_code_emails`, `messaging_supabase_auth_emails`.
- Node: `hog_flows/:id/transactional_email`, `.../send`, `.../batch`, and `transactional_emails/:id/cancel` and `reschedule` (`nodejs/src/cdp/cdp-api.ts`, `nodejs/src/cdp/services/hogflows/transactional-sends.ts`).
- MCP: `workflows-send-email`, `workflows-send-email-template`, `workflows-make-email-template-transactional`, `workflows-transactional-emails-*`, `supabase-auth-emails-*`.
- Flags: `workflows-email-delivery-webhooks`, `workflows-email-impact`, `workflows-email-impact-replay-vision`, `workflows-email-send-timeline`, `workflows-transactional-email-wizard`, `workflows-code-email-source-detection`, `workflows-supabase-auth-emails`.

## Driving it with control

Unproven.

## Gotchas

- A send needs a project secret API key, which `control seed` does not create.
