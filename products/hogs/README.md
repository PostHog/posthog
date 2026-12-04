# Hogs in PostHog

Open **Hogs** in the Today navigation rail. **Needs you** gathers decisions from your Hogs. Select a Hog to chat, or use its **Overview** to open tasks, inbox reports, files, routines, mission and goals, facts, sources, or rules. Expand a section to jump to an item. On smaller screens, use **Show overview** in the Hog header.

Use the **New Hog** button beside Search to give a Hog a mission. You can rename a Hog, change its appearance, or archive it in **Hog settings**. Hog and detail links reopen in the same project.

Hogs starts empty for each project member. Creating a topic starts its mission in PostHog Tasks. The topic conversation can start up to three independent tasks at once per project member. Each task appears beside the message that started it and in the Tasks tab. Open a task to see its conversation, tool activity, and results, or send a follow-up. Results and questions return to the topic conversation. New topic conversations receive the delegation scope when they start.

## Local development

Enable the Tasks and MCP intents with `bin/hogli dev:setup`. From the repository root, start PostHog.

```sh
bin/hogli start -y -d
bin/hogli wait
```

Open Hogs in the Today navigation at `http://localhost:8010`.

### Custom views

Build the helper before editing or publishing desktop custom views and before running the backend suite that covers them.

```sh
pnpm --filter=@posthog/products-hogs domain:build
pytest products/hogs/backend/tests
```

Django uses `hogs-domain` to apply view commands, validate authored scripts and project topic rows for views.

## Desktop

Sign in with the same PostHog account and project to open your Hogs on macOS. The app stores its credentials in Keychain and its offline edits in a local SQLite replica. Reopening the app resumes synchronization.

With PostHog running locally, launch the desktop app from the repository root.

```sh
sh products/hogs/desktop/scripts/local.sh
```

Open a bundled app once to register `hogs://` links with macOS. **Copy link** in a page toolbar or item menu gives you a link to that destination. File and folder links use the workspace path, so moving a file changes its link.

```sh
sh products/hogs/desktop/scripts/bundle.sh
pnpm --filter=@posthog/products-hogs desktop:check
```

The [desktop guide](desktop/README.md) covers the gallery and native libraries. The [view scripting guide](packages/hogs-script/agent/SCRIPT.md#hogs-workspace-data) describes how views read replica data and request changes.
