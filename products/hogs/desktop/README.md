# Hogs

Hogs is a collection of Rust libraries for native desktop applications. A host can compose the shell and renderer with its own storage, agents and connectors, or use the supplied PostHog adapters.

## Run the desktop examples

```sh
cargo run --locked -p hogs-examples
cargo run --locked -p hogs-examples -- --open tools --standalone
```

The gallery includes the native shell, settings, appearance, personalization, a task discussion, a rendered reading list, an editable Markdown document, MCP setup, local notes and a workflow. It starts with isolated state and needs no account. [Examples and composition guide](examples/desktop/)

An agent-authored workflow can supply the data for a view through a host-selected backend. [Workflow composition and PostHog bindings](docs/workflows.md)

## Choose the pieces your host needs

| Package                                                  | Responsibility                                                                                                                                        | First-party dependencies                                                               |
| -------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| [hogs-ui](crates/hogs-ui/)                                | Semantic theme, typography, controls, settings forms, composer and layouts. Disable default features for headless theme tokens.                       | hogs-design                                                                            |
| [hogs-shell](crates/hogs-shell/)                         | Native glass window, workspace and Settings navigation, palette picker, View session pane, topic chat transcript and composer, and agent/model picker | hogs-ui, hogs-protocol                                                                 |
| [hogs-script](../packages/hogs-script/)                  | JavaScript engine, validation, datasets, scene models and authoring contract                                                                          | hogs-design                                                                            |
| [hogs-render](crates/hogs-render/)                       | Mount a script in a GPUI window. The host implements the operations scripts can request.                                                              | hogs-ui, hogs-script, hogs-workflows, hogs-workflow-ui (feature-dependent)             |
| [hogs-workflows](crates/hogs-render/hogs-workflows/)     | Workflow definitions and an optional interpreter. The host supplies persistence and external effects.                                                 | None                                                                                   |
| [hogs-workflow-ui](crates/hogs-render/hogs-workflow-ui/) | Native step outline, timings, visual form and JSON or expression editor                                                                               | hogs-ui, hogs-workflows (native editor)                                                |
| [hogs-ingest](crates/hogs-ingest/)                       | Normalize connector events, group messages, route watches and deduplicate replays                                                                     | hogs-topic, hogs-store                                                                 |
| [hogs-engine](crates/hogs-engine/)                       | Run topic inboxes, task workers and workflows, persist changes and search across topics                                                               | hogs-ai, hogs-topic, hogs-ingest, hogs-policy, hogs-wire, hogs-connections, hogs-store |
| [hogs-store](crates/hogs-store/)                         | Typed, revisioned SQLite records and atomic transactions on a host-owned connection                                                                   | None                                                                                   |
| [hogs-protocol](../packages/hogs-protocol/)              | Serializable agent session and transcript records                                                                                                     | None                                                                                   |
| [hogs-notifications](crates/hogs-notifications/)         | Scoped system notification delivery, scheduling, cancellation and an in-memory backend                                                                | None                                                                                   |
| [hogs-posthog](crates/hogs-posthog/)                     | Project-scoped HTTP (`api`, always available) with optional `oauth`, `tasks`, `chat`, `mcp` and `workflows` features                                  | hogs-protocol (`chat`)                                                                 |

Use a Cargo path dependency or pin a Git dependency to a commit in this repository. When copying files, keep each package's path dependency layout. Copying `crates/hogs-render/` includes its workflow runner, widgets and assets. Keep the shared packages, including `hogs-design`, under `../packages/` alongside the desktop workspace. For the shell, copy its dependency directories too. The PostHog adapters can run in a headless host.

```toml
[dependencies]
hogs-ui = { path = "../hogs/desktop/crates/hogs-ui" }
hogs-posthog = { path = "../hogs/desktop/crates/hogs-posthog", features = ["tasks"] }

```

**Agent chat.** Use `hogs_posthog::chat` for incremental session-log decoding without GPUI. It exposes turns, tool and thinking blocks, outstanding permissions, turn boundaries and the runtime’s configuration choices. A desktop host can render those records with `hogs-shell` and send commands through `hogs_posthog::tasks`. To reuse View’s composer picker, supply agent groups and acknowledged model and effort values to `hogs_shell::model_picker::ModelPicker`. The widget emits model, effort and refresh events. The host owns the catalogue and execution backend.

**Generated views.** Supply `hogs_render::sdk::ViewHost` and mount a validated script in a GPUI window. The host maps permitted requests to its chosen connectors. For PostHog-connected servers, use the installation ID, upstream tool name and argument schema returned by the MCP adapter. The server evaluates the signed-in user's grants on every call. A different renderer can consume script output directly. A host that builds its UI in Rust can use just the widgets.

**Settings and offline data.** UI controls edit application-owned values. The host can persist settings, drafts and metadata transactionally with `hogs-store`. Each application owns its schema and decisions about remote conflicts and deletions. Offline synchronization still requires a server API, an outbox and a conflict policy.

## Development

Run `sh scripts/check.sh` to check formatting, run Clippy and execute the workspace tests. Use `sh scripts/clean.sh` to clear disposable files in `.scratch/` or `sh scripts/clean.sh --build` to also remove compiled Cargo profiles.

The design system, desktop components and renderer are copied from [View at 49510b5](https://github.com/puemos/view/tree/49510b5a6a3573c404fb49e09acab466baa0b73d). Third-party assets and GPUI packages retain their upstream names and notices. See the [asset notices](notices/).
