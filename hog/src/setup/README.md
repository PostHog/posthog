# `hog setup`

`run.ts` runs the steps in order. Each step has its own file under `steps/`, numbered in that order.
A step is either done, does its work, or stops with the next action: what you or the agent do before the next `hog setup`.
`hog setup` keeps going until a step stops, and `hog setup status` only describes the current step.

Before any step, `commands/setup.ts` checks that this is the latest hog with `requireLatestForSetup` in `src/updates/check.ts`. A newer release, even one patch newer, stops setup with `hog_outdated`, and the hint names the update command for how hog was installed. For an install that a package manager updates, setup stops only once the release is a day old, because Homebrew and npm get a release after the manifest names it. The check reads the release manifest fresh, accepting an answer up to 10 minutes old. It lets setup go on when the manifest can't be read, and skips runs from source and local builds. The result carries `hog: { version, channel, latest, updateAvailable, command }`.

The sources step is the one place hog looks at the code for what a project uses. It matches PostHog's tool catalog, the same one the Wizard downloads, and only for data warehouse sources. It reads package names, `.env*` key names and the hosts `<script>` tags load from, and never a `.env` value. With telemetry on, it records what it found with `POST /api/projects/:id/wizard/discovery/`, as the Wizard does, and `sources/fingerprint.ts` gives the folder the same workspace hash the Wizard gives it. A failed record changes nothing about setup.

The rule for every step: an option counts as an answer as soon as it is given, and a prompt at a terminal asks only for the answers the options left out.
The install step has no option, so it ends only on a `hog setup` that started on it, which means the agent always reads its instructions first.

| File                   | Holds                                                                                         |
| ---------------------- | --------------------------------------------------------------------------------------------- |
| `run.ts`               | The step order, the loop, and the summary of a connected folder                               |
| `setup-run.ts`         | `SetupRun`, what one call knows: the folder, its login, the products                          |
| `result.ts`            | The result types, which the agent reads as JSON                                               |
| `state.ts`             | The state file each folder keeps in `~/.posthog/setup/`                                       |
| `products.ts`          | The product table that `--products` picks from                                                |
| `agents-md.ts`         | The PostHog section in `AGENTS.md` and `CLAUDE.md`                                            |
| `add-products.ts`      | `--products` in a folder that is already set up                                               |
| `sources/`             | The sources step's folder walk, manifest parsers and catalog match, ported from the Wizard    |
| `steps/<nn>-<step>.ts` | One step each, in the order of `STEP_IDS` in `state.ts`: `01-purpose.ts` to `11-connected.ts` |

In a folder that is already set up, whoever set it up, `--products` skips the steps. The first `hog setup` logs in to the project in `posthog.json` if needed, records the products and returns their skills. The agent checks that the app's token is for that project, sets the products up, and runs `hog setup` again, which turns them on.

The diagrams show who talks to whom in each step. The numbers match the files in `steps/`.

## You at a terminal

You run every command, and `hog` asks its questions as prompts.

```mermaid
sequenceDiagram
    actor You
    participant hog as hog CLI
    participant PH as PostHog

    Note over You,PH: 1. purpose
    You->>hog: hog setup
    hog->>You: What do you want to use PostHog for? Which products? Which region?
    You->>hog: Your answers

    Note over You,PH: 2. login
    hog->>PH: Start a device login
    hog->>You: Open the browser with a code
    You->>PH: Log in or sign up, then approve
    PH-->>hog: Token for one project

    Note over You,PH: 3. project, 4. agents-md
    hog->>PH: Record the products you picked
    hog->>hog: Write posthog.json and the PostHog section in AGENTS.md

    Note over You,PH: 5. install
    hog->>You: Read the install skill with two hog skills read commands
    You->>hog: hog skills read posthog:instrument-integration (and its COMMANDMENTS.md)
    You->>You: Install PostHog in the app
    You->>hog: hog setup

    Note over You,PH: 6. review
    hog->>You: Do your changes follow every install rule?
    You->>hog: Yes

    Note over You,PH: 7. verify
    hog->>PH: Any events since setup started? (for up to 30 seconds)
    PH-->>hog: The event count, or none yet

    Note over You,PH: 8. sources
    hog->>PH: Get the tool catalog
    hog->>hog: Look for tools in manifests, .env key names and templates
    hog->>PH: Record the scan, with telemetry on
    hog->>PH: Get the connect links for up to 6 sources

    Note over You,PH: 9. products, 10. mcp, 11. connected
    hog->>hog: Check whether your agent has PostHog's MCP server
    hog->>hog: Write the final PostHog section in AGENTS.md
    hog->>You: The event count, a link to connect each data source found, what else PostHog can do, the skills you can add, and hog mcp add
```

## You with a coding agent

The agent runs every command. It works out what PostHog is for from your conversation and code, and picks session replay only when you asked for it or say yes when it asks. With telemetry on, it tells you the reason it passes and that hog sends it to PostHog. You approve the login, and it tells you what else PostHog can do at the end of its turn.

```mermaid
sequenceDiagram
    actor You
    participant Agent
    participant hog as hog CLI
    participant PH as PostHog

    Note over You,PH: 1. purpose
    Agent->>hog: hog setup
    hog-->>Agent: run, with the product list
    Agent->>Agent: Work out what PostHog is for from the conversation and the code
    opt The code or the conversation points to session replay, and you didn't ask for it
        Agent->>You: Do you want session replay? It records what people do in the app
        You->>Agent: Your answer
    end
    opt Telemetry is on
        Agent->>You: The reason it passes, which hog sends to PostHog
    end
    Agent->>hog: hog setup --reason "..." --products a,b

    Note over You,PH: 2. login
    hog->>PH: Start a device login
    hog-->>Agent: wait, with the link, the code and next.message
    Agent->>You: next.message: open the link, check the code, approve. This is US Cloud, tell me instead if you want the EU
    opt You want the other region
        You->>Agent: Use the EU
        Agent->>hog: hog setup --region eu
        hog-->>Agent: wait, with a new link and code
    end
    loop Until approved, at most 7 runs (about 10 minutes)
        Agent->>hog: hog setup, right away (waits up to 90 seconds for the approval)
    end
    opt Still not approved after 7 runs
        Agent->>You: At the end of its turn, ask you to say once you've approved
    end
    You->>PH: Log in or sign up, then approve
    PH-->>hog: Token for one project

    Note over You,PH: 3. project, 4. agents-md
    hog->>PH: Record the products you picked, and turn on session recording or exception capture if picked
    hog->>hog: Write posthog.json and the PostHog section in AGENTS.md

    Note over You,PH: 5. install
    hog-->>Agent: read, with the install skill, its rules, and the skill of each other product picked
    Agent->>hog: hog skills read posthog:instrument-integration (and its COMMANDMENTS.md, and the product skills)
    Agent->>Agent: Install PostHog in the app, then set up the other products
    Agent->>hog: hog setup

    Note over You,PH: 6. review
    hog-->>Agent: read, to check the changes against the install rules
    Agent->>Agent: Fix any change that breaks a rule
    Agent->>hog: hog setup --reviewed

    Note over You,PH: 7. verify
    hog->>PH: Any events since setup started? (for up to 30 seconds)
    PH-->>hog: The event count, or none yet

    Note over You,PH: 8. sources
    hog->>PH: Get the tool catalog
    hog->>hog: Look for tools in manifests, .env key names and templates
    hog->>PH: Record the scan, with telemetry on
    hog->>PH: Get the connect links for up to 6 sources

    Note over You,PH: 9. products, 10. mcp, 11. connected
    hog->>hog: Check whether the agent has PostHog's MCP server
    hog->>hog: Write the final PostHog section in AGENTS.md
    hog-->>Agent: done, with the event count, the data sources, the products, the skills and the MCP check
    opt The agent already has a source's credentials and the user agreed
        Agent->>hog: hog skills read instrument-data-warehouse
        Agent->>hog: hog api call external-data-sources-create -
    end
    Agent->>You: At the end of its turn, next.message: a link to connect each data source found, what else PostHog can do, skills, and the MCP server when it is missing, plus a reverse proxy for a posthog-js app without one, each as something to ask the agent for
```
