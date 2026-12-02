---
name: verifying-dashboards-v2
description: >
  Proves a dashboards v2 change works in the local dev stack by opening real boards in a browser, not by unit tests
  or API status codes. Use before reporting done on a change under products/dashboards_v2 that a person would see:
  board rendering, tiles and panels, tabs and sections, filters, saving, or importing a Grafana or New Relic export.
  Covers getting real data into a board through the boards API, what to look at on the rendered board, and cleanup.
---

# Verifying dashboards v2

Start the stack with `/run-posthog` and pick checks with `/verifying-changes`. This skill adds what dashboards v2 needs on top.

A green test run or a `201` from the boards API is not proof. Converters and panels can produce a document that passes `validateDashboard` and still renders wrong, for example an empty text tile that shows the editor placeholder. Look at the rendered board.

## Before you drive

- **The stack serves one checkout.** Django and Vite read the checkout `hogli up` ran in. Code in another worktree is invisible to it: the footer bar of any page reads `Current branch: <name>`. If it isn't the branch under test, either run the stack from that checkout or use recipe B below. Don't stash or switch someone else's checkout without asking.
- **Flags.** `/dashboard-v2` needs the `dashboard-v2` and `dashboard-v2-users` flags for the user. Importing also needs live queries: without them the import menu item is disabled with "Importing needs live queries, which are not on for you yet".
- **Logged in.** In the page, `fetch('/api/users/@me/')` returns 200.
- **Fresh code.** If a change doesn't show, check Vite is serving it: fetch `http://localhost:8234/@fs/<absolute file path>` and search for an identifier from your change.

## Drive

Use whatever browser tool you have (a browser MCP, or headless Playwright from the repo's `node_modules`).

**A. Through the UI** when the stack serves your code. Follow the journeys in [references/features.md](references/features.md).

**B. Real data through the API** when only the document logic changed, or the code isn't served:

1. Get source JSON from the running app in the page: a v1 dashboard from `/api/environments/@current/dashboards/<id>/`, or an export from `frontend/import/service/importDashboard.fixtures.ts`.
2. Run your logic on it with a throwaway Jest test next to the code (`pnpm --filter=@posthog/frontend exec jest <path>`), passing the result through `checkedImport` or `validateDashboard`, and write the document to a file. Delete the test afterwards.
3. Create the board from the page so the session's auth and CSRF apply:

   ```js
   const csrf = document.cookie.match(/posthog_csrftoken=([^;]+)/)?.[1]
   const r = await fetch('/api/projects/<project id>/dashboard_v2/boards/', {
     method: 'POST',
     headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
     body: JSON.stringify({ spec }),
   })
   ;(await r.json()).uid
   ```

   Boards live on the root project, so use the project id, not an environment id.

4. Open `/project/<project id>/dashboard-v2/<uid>` and look at it.

## What to look at

- Every tile, not the first screenful: take a full-page screenshot.
- Charts draw axes or a real empty state, never a spinner that doesn't end or an error.
- Text tiles show text, not the "Write something, or type '/' for commands" placeholder.
- For a conversion or import, put the source dashboard and the new board side by side: positions, sizes, titles, tab and section grouping.
- For an import, the per-tile report's `partial` and `unsupported` tiles match what the board shows as notes.

## Cleanup

Delete the boards you created (`DELETE /api/projects/<project id>/dashboard_v2/boards/<uid>/` with the same CSRF header) and any scratch files. Don't stop a stack you didn't start. List the board uids you kept, if any, in your report.
