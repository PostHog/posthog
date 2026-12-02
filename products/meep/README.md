# Meep in PostHog

Meep is available in the PostHog web app and as a native desktop client with an offline SQLite replica. The Meep Django product stores each member's topics, files, views and command receipts in their PostHog project. Topic chat uses PostHog Tasks. The desktop signs in through the browser and keeps its credentials in the macOS Keychain. The stateless `meep-domain` executable applies the same rules as the desktop replica.

Open **Meep** in the Today navigation rail. **Needs you** gathers decisions from your Hogs. Select a Hog to chat, or use its **Overview** to open tasks, inbox reports, files, routines, mission and goals, facts, sources, or rules. Expand a section to jump to an item. On smaller screens, use **Show overview** in the Hog header.

Use the **New Hog** button beside Search to give a Hog a mission. You can rename a Hog, change its appearance, or archive it in **Hog settings**. Hog and detail links reopen in the same project. Sign in to the same project and account on desktop to continue working with the same Hog.

## Local development

From the main PostHog checkout in its development environment, enable the Tasks and MCP intents once with `bin/hogli dev:setup` if needed. Start the stack and open the native app.

```sh
bin/hogli start -y -d
bin/hogli wait
sh products/meep/desktop/scripts/local.sh
```

Stack startup initializes the Postgres tables. The launcher builds the stateless domain helper. The native app uses Django at port 8010 and PostHog MCP at port 8787 for local reads. Set `POSTHOG_MCP_URL` for a different MCP endpoint.

Select the local account in the browser. Opening the app again reuses the Keychain session. The region, project and user determine the replica filename. To connect to a deployed version in another region, run `cargo run --locked -p meep -- --posthog us` or `--posthog eu` from `products/meep/desktop`.

Meep starts empty for each project member. Creating a topic starts its mission in PostHog Tasks. The topic conversation can start up to three independent board tasks at once per project member. Each task appears beside the message that started it and in the Tasks tab. Open a task to see its conversation, tool activity, and results, or send a follow-up. Results and questions return to the topic conversation even while the desktop is closed. New topic conversations receive the delegation scope when they start.

Views can read Meep workspace data from the desktop replica, including topics, boards, inbox threads and routines. A View can offer topic and board controls that Meep confirms before queuing the change. The desktop also reads project data and approved read-only tools from installed MCP servers. [View scripting guide](desktop/crates/meep-render/meep-script/agent/SCRIPT.md#meep-workspace-data)

PostHog Tasks handles chat, board work and view authoring. Ask in topic chat for a Scout to investigate something regularly. Its findings are available in chat and its details appear under Routines. Scheduled workflows, external webhook and SaaS delivery, and full run artifact handling are tracked in the [MCP architecture and feature plan](MCP.md).

## Desktop links

Use **Copy link** in a page toolbar or item menu to return to that destination in Meep. File and folder links use the workspace path, so moving one changes its link. Project links open under the signed-in project’s existing access rules.

On macOS, run `sh products/meep/desktop/scripts/bundle.sh` to build the app bundle at `products/meep/desktop/.local/Meep.app`. Open the bundle once to register `meep://` links with macOS.

## Verification

```sh
cargo build --locked --manifest-path products/meep/domain/Cargo.toml
pytest products/meep/backend/tests
sh products/meep/desktop/scripts/check.sh
```
