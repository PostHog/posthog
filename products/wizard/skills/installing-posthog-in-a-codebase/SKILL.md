---
name: installing-posthog-in-a-codebase
metadata:
  audience: customer
description: >-
  Installs and configures PostHog in a repository the agent can read and edit. Use when a user working in
  their codebase asks to add, install, or set up PostHog, product analytics, session replay, or a PostHog
  SDK. Leads with `hog setup` from hog, PostHog's command line, when the agent can run shell commands: it
  logs the user in, returns the project token, host and install steps, and checks that events arrive.
  Without hog, covers finding the right docs page, installing the latest package, getting the project token
  and ingestion host from project-get, keeping them in the env file, server-side setup, identifying users,
  and verifying the change. If the agent can't access the user's code, as is common in ChatGPT on the web or
  Claude on the web, use installing-posthog-from-chat instead.
---

# Installing PostHog in a codebase

Use this skill when you can read and edit the user's code.
If you can't access their code, as is common in ChatGPT on the web or Claude on the web, use `installing-posthog-from-chat`.

## Set up with hog when you can run commands

`hog setup`, from PostHog's command line, takes a project from signup to events arriving.
The [hog README](https://github.com/PostHog/posthog/blob/master/hog/README.md#setup) describes each step.

1. Run `hog --version`. If hog is missing, install it with `npm install -g hog`, or with another method from the [README's install section](https://github.com/PostHog/posthog/blob/master/hog/README.md#install). If no method can install it, for example because the sandbox blocks downloads, follow sections 1 to 7 below instead.
2. If you have PostHog's MCP tools, call `posthog:project-get`. Its `api_host` is on `us.i.posthog.com` for an account on US Cloud and on `eu.i.posthog.com` for EU Cloud.
3. In the app's folder, run `hog setup`. When it asks for its answers, pass `--reason` and `--products`. Add `--region us` or `--region eu` only when you know the account's region, from `posthog:project-get` or because the user said so. Otherwise leave it out, and hog's login message offers the user the other region.
4. Follow the `next` instructions in each result, and run `hog setup` again after each step until setup is done.
5. Send the user the login message that hog returns. Only the user approves the login.
   - If the user rejects it, follow hog's instructions: install nothing and end your turn.
   - If no one approves it within the time hog gives, and you have PostHog's MCP tools, don't end your turn. Finish with sections 1 to 7 below, which take the token and host from `posthog:project-get`. Without those tools, end your turn as hog says.
6. When setup is done, do section 7 below.

When hog can't run where you work, for example without network access to install it, follow sections 1 to 7 below instead.

## 1. Find the framework and read its docs

PostHog's docs are the source of truth for each SDK's setup.
Init options, file locations and recommended settings change between SDK releases, so read the docs page for the framework before you write code, and follow it rather than what you remember.

Detect the framework from the manifest files (`package.json`, `pyproject.toml`, `requirements.txt`, `Gemfile`, `composer.json`, `go.mod`, and so on) and the app's entry points.
A web app with its own backend usually needs a client SDK and a server SDK, so read both pages.

| Framework                      | Docs page                                            |
| ------------------------------ | ---------------------------------------------------- |
| JavaScript web (any framework) | https://posthog.com/docs/libraries/js.md             |
| React, including Vite apps     | https://posthog.com/docs/libraries/react.md          |
| Next.js                        | https://posthog.com/docs/libraries/next-js.md        |
| Vue.js                         | https://posthog.com/docs/libraries/vue-js.md         |
| Nuxt                           | https://posthog.com/docs/libraries/nuxt-js.md        |
| Svelte and SvelteKit           | https://posthog.com/docs/libraries/svelte.md         |
| Angular                        | https://posthog.com/docs/libraries/angular.md        |
| Astro                          | https://posthog.com/docs/libraries/astro.md          |
| Remix                          | https://posthog.com/docs/libraries/remix.md          |
| React Router                   | https://posthog.com/docs/libraries/react-router.md   |
| TanStack Start                 | https://posthog.com/docs/libraries/tanstack-start.md |
| Node.js, including Express     | https://posthog.com/docs/libraries/node.md           |
| Python, including FastAPI      | https://posthog.com/docs/libraries/python.md         |
| Django                         | https://posthog.com/docs/libraries/django.md         |
| Flask                          | https://posthog.com/docs/libraries/flask.md          |
| Ruby                           | https://posthog.com/docs/libraries/ruby.md           |
| Ruby on Rails                  | https://posthog.com/docs/libraries/ruby-on-rails.md  |
| PHP                            | https://posthog.com/docs/libraries/php.md            |
| Laravel                        | https://posthog.com/docs/libraries/laravel.md        |
| Go                             | https://posthog.com/docs/libraries/go.md             |
| Java                           | https://posthog.com/docs/libraries/java.md           |
| .NET                           | https://posthog.com/docs/libraries/dotnet.md         |
| Elixir                         | https://posthog.com/docs/libraries/elixir.md         |
| Rust                           | https://posthog.com/docs/libraries/rust.md           |
| React Native                   | https://posthog.com/docs/libraries/react-native.md   |
| Flutter                        | https://posthog.com/docs/libraries/flutter.md        |
| iOS                            | https://posthog.com/docs/libraries/ios.md            |
| Android                        | https://posthog.com/docs/libraries/android.md        |

For a framework that isn't listed, call `docs-search` with the framework name.

## 2. Install the latest SDK

Add each package with the project's own package manager and no version, for example `npm install posthog-js`, `pnpm add posthog-node`, `uv add posthog` or `bundle add posthog-ruby`.
That resolves the newest release.
Don't type a version into the manifest from memory, because that pins an old release.

In a monorepo, install into the package that runs the app, not the workspace root.

If the sandbox blocks package installs, don't stop.
For a website, use the JavaScript snippet from the [JavaScript docs](https://posthog.com/docs/libraries/js.md), which loads posthog-js from PostHog's servers instead of from a package.
For server code, send events with the [capture API](https://posthog.com/docs/api/capture.md) over HTTP.

## 3. Get the token and host

Call `project-get` without an ID.
Use `api_token` as the project token and `api_host` as the SDK's host option.

- Read both from environment variables in code, using the names the docs page uses (for example `NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN` and `NEXT_PUBLIC_POSTHOG_HOST`).
- Write the real values to the env file the framework loads, such as `.env.local` or `.env`. If the project has an example env file, add the variable names there with empty values.
- Never hard-code the token or the host in source files, and never use them as fallback defaults in code.

## 4. Initialize as the docs show

- Initialize the SDK once, in the place the docs page names. Don't add a second initialization elsewhere.
- For `posthog-js`, set `defaults` to the date the docs page shows. It selects the newest set of recommended settings, so don't take a date from memory.
- For a backend SDK in a long-running server, create one client for the process, reuse it, and shut it down when the process exits. Don't create a client per request.
- In serverless or edge handlers (for example Next.js route handlers on Vercel, or AWS Lambda), the runtime can freeze as soon as the response is sent, so queued events are lost. Flush before the handler returns: await `flush()` on a reused client, or use the platform's `waitUntil`, as the docs page describes.
- For a server-rendered app (Django, Rails, Laravel and similar), add the server SDK as well as the browser snippet.

## 5. Identify users

If the app has login, call `identify` after login with a stable user ID from the auth system, such as the database ID, not an email address or display name.
Call `reset()` on logout.
Send server-side events with the same distinct ID, so client and server events land on the same person.

## 6. Verify

Run the project's build, type check or tests, and fix anything your change broke.
If you can run the app, load a page and check that events arrive with `read-data-schema` or `execute-sql`.
Tell the user which environment variables to add in their hosting provider before they deploy.

## 7. Check if the app sends email

If the app's server code sends email, such as password resets, sign-in codes or receipts, read `references/transactional-emails.md` after setup. A manifest with an email sending package, such as `resend`, `@sendgrid/mail`, `postmark`, `mailgun.js`, `@aws-sdk/client-ses`, `@aws-sdk/client-sesv2`, `nodemailer`, `sendgrid`, or `boto3` code that calls SES, is one sign.
If the app does not send email, skip this step.
