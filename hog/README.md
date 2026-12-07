# hog

`hog` is the PostHog command line.
It replaces `posthog-cli` (in `cli/`), which keeps working until `hog` covers everything it does.

`hog` is written in TypeScript and compiles to a single binary with [Bun](https://bun.sh).

## Install

```bash
curl -fsSL https://releases.posthog.com/hog/install.sh | sh   # macOS and Linux
irm https://releases.posthog.com/hog/install.ps1 | iex        # Windows PowerShell
brew install posthog/tap/hog                                  # Homebrew
npm install -g hog                                            # or pnpm add -g, bun add -g
npx hog setup                                                 # run once without installing
```

- The install script picks the build for your OS, processor and C library (glibc or musl), checks it against `SHA256SUMS`, and puts `hog` in `~/.local/bin`, with `hog-worker`, the program hog runs for `hog error-tracking`, next to it. It tells you when that folder isn't on your `PATH`.
- `--version <version>` (or `HOG_VERSION`) installs another version, and `--dir <folder>` (or `HOG_INSTALL_DIR`) installs somewhere else: `curl -fsSL https://releases.posthog.com/hog/install.sh | sh -s -- --version 1.0.0`.
- Builds exist for macOS (Apple silicon and Intel), Linux (x64 and arm64, glibc and musl) and Windows (x64 and arm64).
- On Alpine and other musl systems, hog needs `libstdc++` and `libgcc`. Install them first, as in `apk add libstdc++ libgcc`.
- The npm package `hog` is a small launcher. npm, pnpm and bun install only the `@posthog/hog-<platform>` package with `hog` and `hog-worker` for your machine.

### Shell completion

`hog completion <shell>` prints a script that completes commands, options and their values when you press Tab, in bash, zsh and fish.
Homebrew installs it for you. Otherwise, save it once:

```bash
echo 'eval "$(hog completion bash)"' >> ~/.bashrc                 # bash
hog completion zsh > "${fpath[1]}/_hog"                          # zsh, or eval it in ~/.zshrc after compinit
hog completion fish > ~/.config/fish/completions/hog.fish        # fish
```

The script asks hog for the suggestions on each Tab, so it stays current when hog updates.

### Updates

`hog upgrade` updates hog, and `hog upgrade --check` only says whether a newer version is out. hog never updates itself on its own.

| Installed with                 | `hog upgrade`                                                                                                         |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| The install script, or by hand | Downloads the new build, checks its SHA-256, and replaces `hog` and `hog-worker` together                             |
| Homebrew, npm, pnpm or bun     | Shows the package manager's command, such as `brew upgrade hog`, and runs it once you say yes. Agents get the command |
| npx, or a project dependency   | Changes nothing, and says which copy runs and how to update it                                                        |

`--version <version>` installs that version instead of the latest one, except for Homebrew, which installs only the latest.

hog follows stable releases. `hog upgrade --channel beta` follows prereleases too, such as `1.2.0-beta.1`, and every stable release newer than them. `--channel stable` goes back.

- hog remembers the channel in `channel.json` in hog's folder, for every later upgrade and update check. It's not a `posthog.json` setting, because one copy of hog serves every folder.
- Going back to stable never installs an older version. hog stays on the prerelease until a newer stable release is out, or until you run `hog upgrade --version <version>`.
- Homebrew gets only stable releases, so a Homebrew copy follows stable whatever the channel is.
- On beta, npm, pnpm and bun install the exact version the beta manifest names, because npm's `beta` tag stays on the last prerelease when a newer stable release comes out.
  `hog upgrade` refuses to run with `--skip-ssl-verification` or `HOG_SKIP_SSL_VERIFICATION`, because the manifest is the only check on what it installs.
  It downloads only over HTTPS, from `releases.posthog.com/hog/` (or the folder `HOG_RELEASES_URL` names) and PostHog's GitHub releases, and checks the size and checksum of each file against the manifest.
  On Windows, the running `hog.exe` can't be replaced, so hog renames it to `hog.old.exe` and the next run deletes it.

hog reads the latest release from `https://releases.posthog.com/hog/latest/manifest.json`, or `hog/beta/manifest.json` on beta, at most once a day, alongside the command it runs, and keeps the answer in hog's folder. After a failed request it waits an hour before it asks again. With TLS verification off it doesn't check at all.

- A person at a terminal sees one line on stderr after the output when hog is a minor version or more behind, when the latest release came out more than 30 days after this build, or when this build is a prerelease and any newer release is out. A few patch releases within a month show nothing.
- Agents, pipes, `-o json`, CI, npx and runs from source never see that line.
- `HOG_NO_UPDATE_CHECK=1` or `"cli": { "updateCheck": false }` in `posthog.json` stops every update request: no manifest, no notice and no `minimumVersion` warning. `hog setup` still checks, because setup needs the latest version.
- `hog auth status` and `hog setup` give agents `hog: { version, channel, latest, updateAvailable, command }`.
- When a release has a problem bad enough to retire it, the manifest names a `minimumVersion`. Every hog below it warns on stderr on every command, for people and agents, unless update checks are off.
- `hog setup` and `hog setup status` stop with `hog_outdated` when a newer release exists, even one patch newer, and the hint names the command for your install. Package managers can take a while to pick up a release, so for Homebrew, npm, pnpm and bun installs setup stops only once the release is a day old. They read the manifest fresh, accepting an answer up to 10 minutes old, and carry on when it can't be read.

### Notices

A notice is a message the team sends to hogs that are already installed, such as "hog 1 gets no more fixes after June 1, 2027".
`CLI_NOTICES` in `posthog/cli_notices.py` is the only list of notices, and it reaches hogs two ways. A notice that comes both ways shows once.

- **The PostHog API** adds an `X-PostHog-CLI-Notice` header to its answers for the hog versions a notice names. hog reads it on every command that talks to PostHog, also with update checks off, as in CI with `PostHog/setup-hog`. A notice goes out once the change deploys to PostHog Cloud, and once a self-hosted instance updates.
- **The release manifest.** `hogli build:projections` writes the list to `release/notices.generated.json`, and every hog release copies that file into its manifest. hog reads the manifest only when update checks are on.

| Who runs hog                | What they see, on stderr after the output                                                                                               |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| A person at a terminal      | One line that starts with `Warning:`, or `Notice:` for an info notice, and ends with the update command and the link                    |
| Agents, pipes and `-o json` | One JSON line: `{"notice":{"id","level","message","url","command"}}`                                                                    |
| A GitHub Actions job        | The JSON line, plus a `::warning` or `::notice` annotation that shows on the run summary and the pull request. Agents get no annotation |

```console
$ hog config schema > schema.json
Warning: hog 1 gets no more fixes after June 1, 2027. Move to hog 2. Run `brew upgrade hog`. https://posthog.com/docs/cli/migrating
```

- A `warning` shows on every command. An `info` notice shows at most once a day, because hog keeps the time it showed one in `~/.posthog/notices-shown.json`. A CI job starts without that file, so it sees an info notice on every run.
- With `upgrade=True`, the line adds the update command for that install, the same one `hog upgrade` names.
- hog turns control, bidirectional and zero-width characters into spaces, takes links only to `https://` pages on `posthog.com` written in printable ASCII, and skips a notice it can't read, such as one with a level a newer hog adds. A notice can't hold `##[`, which GitHub Actions reads as a command.
- hog reads the header only from PostHog API answers, never from object storage, GitHub or an answer redirected to another origin.
- hog sends `cli notice shown` with the notice ID each time it shows one.

To send a notice, add it to `CLI_NOTICES` and run `hogli build:projections`:

```python
CLI_NOTICES: tuple[CliNotice, ...] = (
    CliNotice(
        id="hog-1-retiring",
        level="warning",
        message="hog 1 gets no more fixes after June 1, 2027. Move to hog 2.",
        url="https://posthog.com/docs/cli/migrating",
        below="2.0.0",
        until=datetime(2027, 6, 1, tzinfo=UTC),
        upgrade=True,
    ),
)
```

| Field                   | Means                                                                     |
| ----------------------- | ------------------------------------------------------------------------- |
| `id`                    | Lowercase letters, digits and dashes, unique in the list                  |
| `level`                 | `"warning"` for every command, `"info"` for once a day                    |
| `message`               | Up to 300 printable characters                                            |
| `url`                   | Optional. An `https://` page on `posthog.com`                             |
| `from_version`, `below` | Optional. The versions it's for: `from_version` and up, and below `below` |
| `until`                 | Optional. A time with a timezone, when the notice stops showing           |
| `installs`              | Optional. Only these install kinds, such as `("homebrew", "npm-global")`  |
| `upgrade`               | Optional. Adds the update command for the install                         |

A notice hog would skip fails at import, so its pull request fails CI, and so does a stale `release/notices.generated.json`. `release/release.test.ts` checks the generated file with hog's own rules, and the release stops on a notice hog would skip. To remove a notice, delete it from `CLI_NOTICES`, or let `until` pass.

## Commands

`hog` alone shows a person the commands most people start with, and `hog help` lists every command and option.
Agents and pipes get the full help, with the exit codes.

`hog` has no `exp` namespace.
The commands `posthog-cli` keeps under `exp` (`query`, `endpoints`, `logs`, `tasks`, `schema`) are top-level commands in `hog`.

| Command                                   | Status                                                                                                                                      |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `hog setup`, `hog setup status`           | Takes this folder from nothing to PostHog installed and events arriving, one step at a time. See [Setup](#setup).                           |
| `hog auth login`                          | Logs in through the browser to one project, and names it in `posthog.json`. Agents finish with `hog auth login --wait`.                     |
| `hog auth add <scope...>`                 | Adds scopes to your login, approved in the browser. Agents finish with `hog auth add --wait`.                                               |
| `hog auth status`, `hog whoami`           | Shows whether hog is logged in, whose key it is, which login it picked and why. Exits with code 1 without a working key.                    |
| `hog auth logout`                         | Removes the login commands in this folder use. `--all` removes every login.                                                                 |
| `hog auth migrate`                        | Moves the key `posthog-cli login` saved into hog's store, so you don't have to log in again.                                                |
| `hog ci setup`                            | Asks an admin to trust this repository's CI jobs, so they use their OIDC token instead of a stored key.                                     |
| `hog query run <query>`                   | Runs a HogQL query. `-` reads the query from stdin. Agents get one JSON object with the columns, the rows and `hasMore`.                    |
| `hog query run --wait <query-id>`         | Waits for a query that ran past the minute agents and pipes wait. See [Slow queries](#slow-queries).                                        |
| `hog query check <query>`                 | Checks a query without running it. Exits with code 1 when the query has errors.                                                             |
| `hog api groups`, `hog api tools [group]` | List the PostHog MCP tools by group, with the scopes the key is missing for each.                                                           |
| `hog api search`, `info`, `schema`        | Find a tool, see what it does and the input it takes.                                                                                       |
| `hog api call <tool> [input]`             | Calls a tool with JSON input. `--dry-run` only checks the input, and destructive tools need `--confirm`.                                    |
| `hog api access`                          | Shows the key's scopes and the missing scopes that block the most tools.                                                                    |
| `hog api refresh`                         | Downloads the newest API tool catalog now. See [API tool catalog](#api-tool-catalog).                                                       |
| `hog skills list`, `read`, `add`          | List the PostHog agent skills hog serves, read one, or add skills to this repository in the folder your agent reads. See [Skills](#skills). |
| `hog mcp add`                             | Connects PostHog's MCP server to your agent, with OAuth and no key in the file. See [MCP server](#mcp-server).                              |
| `hog error-tracking inject [paths...]`    | Adds chunk IDs to JavaScript bundles and their sourcemaps. `hog et` is an alias for `hog error-tracking`.                                   |
| `hog error-tracking clone <from> <to>`    | Copies the chunk ID from Metro's map to the map Hermes composed, for React Native.                                                          |
| `hog error-tracking bundle [paths...]`    | Bundles Java and Kotlin source files, so PostHog can show the code around each JVM stack frame.                                             |
| `hog error-tracking upload [paths...]`    | Uploads symbols for readable stack traces: JavaScript sourcemaps, Hermes maps, ProGuard mappings, dSYMs, ELF files and JVM bundles.         |
| `hog error-tracking process [paths...]`   | Runs `inject` and `bundle`, then `upload`. Use it in CI after the build.                                                                    |
| `hog error-tracking release`              | Finds or creates the release for this build. `-o text` prints just its ID.                                                                  |
| `hog error-tracking download <id/ref>`    | Downloads a symbol set from PostHog and unpacks it.                                                                                         |
| `hog error-tracking extract <file>`       | Unpacks a symbol set file.                                                                                                                  |
| `hog endpoints list`, `get`, `open`       | List your endpoints a page at a time, show one, or open it in PostHog.                                                                      |
| `hog endpoints run [name]`                | Runs an endpoint, or the query in a local file with `--file`. `--var name=value` sets variables.                                            |
| `hog endpoints pull`, `diff`, `push`      | Keep endpoints as YAML files: pull them, see how they differ, and push changes. `diff` exits with code 1 on drift.                          |
| `hog schema pull`                         | Generates a typed SDK (TypeScript, Go or Python) from your event definitions, and records it in `posthog.json`.                             |
| `hog schema status`                       | Checks each generated SDK against PostHog. Exits with code 1 when one is missing or out of date.                                            |
| `hog config check`, `hog config schema`   | Check `posthog.json` against its schema, or print the schema.                                                                               |
| `hog commands`                            | Lists every command, its arguments, options and scopes.                                                                                     |
| `hog completion <shell>`                  | Prints the Tab completion script for bash, zsh or fish. See [Shell completion](#shell-completion).                                          |
| `hog upgrade`                             | Updates hog. `--check` only reports, `--version` picks a version, and `--channel` picks stable or beta. See [Updates](#updates).            |
| `hog feedback [message]`                  | Sends feedback about hog or PostHog to the PostHog team. `-` reads it from stdin. See [Feedback](#feedback).                                |

## What's left

The plan to replace posthog-cli with hog, and its calendar, is in the [posthog-cli deprecation RFC](https://github.com/PostHog/requests-for-comments-internal/pull/1378), which is internal to PostHog.
The [migration guide](https://posthog.com/docs/cli/migrating) moves a repository from posthog-cli to hog, and lists the posthog-cli commands that don't come to hog.

## Agents, people and pipes

`hog` detects an agent from the env vars agents set for the commands they run, such as `CLAUDECODE`, `CODEX_SANDBOX`, `CURSOR_AGENT`, `GEMINI_CLI` and the generic `AI_AGENT`.
`HOG_AGENT=1` forces agent mode, and `HOG_AGENT=0` turns detection off.

| Caller                 | Default output                            | Errors                                                                      |
| ---------------------- | ----------------------------------------- | --------------------------------------------------------------------------- |
| A person at a terminal | Text, with color unless `NO_COLOR` is set | Text on stderr                                                              |
| An agent               | JSON                                      | One JSON object on stderr: `{"error":{"code","message","hint","feedback"}}` |
| A pipe or a script     | JSON                                      | Same as an agent                                                            |

`-o text` or `-o json` overrides the default, and `--raw` prints a command's full result as JSON.

A person at a terminal with color also sees PostHog's colors:

- `hog --version` starts with the logo's four colors. Scripts and pipes still get the version alone.
- The spinners use them too: the colors rotate while hog waits for an approval, and a tiny bar chart moves while a query runs.
- `hog` alone and the end of `hog setup` draw the logomark, 5 lines tall. It needs a terminal with millions of colors (`COLORTERM=truecolor`), and hog asks the terminal whether its background is dark or light (OSC 11, or `COLORFGBG` when it's set). A light terminal gets the full-color logomark, a dark one a cream version. A terminal that doesn't answer gets no logo.
- `NO_COLOR` turns all of it off.
  Every error ends with the `hog feedback` command to report it, with `--area` set to the command that failed. Agents get it as `feedback` in the error JSON. Errors from `hog feedback` itself and a cancelled prompt don't have it.

The exit code says what happened, so a script or an agent can branch without reading stderr:

| Code | Meaning                                                                                                                                                                                       |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | The command worked                                                                                                                                                                            |
| 1    | The command failed, or a check found problems: errors from `hog query check`, drift from `hog endpoints diff`, a stale SDK from `hog schema status`, or no working key from `hog auth status` |
| 2    | A usage error, such as an unknown command or a missing or invalid option. Input an agent can pass as an option counts here                                                                    |
| 3    | A person has to act before the command can go on: log in, approve in the browser, add a scope, let hog through a proxy, or answer a question only they can. The hint or the output says what  |
| 4    | The work started and is still running. The output names the `--wait` command that resumes it                                                                                                  |
| 130  | Cancelled with Ctrl-C at a prompt                                                                                                                                                             |

`hog auth login`, `hog auth add` and `hog ci setup` exit with 3 when they return a link for a person to approve, and `hog setup` does when setup waits for an answer or an approval from the person.
`--no-fail` turns 1, 3 and 4 into 0, so a build never breaks on hog. Usage errors and Ctrl-C keep their codes. `hog commands -o json` lists the codes under `exitCodes`.

## Slow queries

`hog query run` asks PostHog to run the query in the background, then checks on it until it finishes.

- A person at a terminal, and a CI job that no agent runs, wait until the query finishes. At a terminal, the wait shows the query ID, so after Ctrl-C `hog query run --wait <query-id>` picks the query up again.
- Agents and pipes wait up to a minute. Agent shells often stop a command after about two minutes, so the minute leaves room for the rest of the call.
- A query still running after that minute returns `{ status: "running", queryId, next, hint }` and exits with code 4. `next` is `hog query run --wait <query-id>` with the query's ID.
- `hog query run --wait <query-id>` waits for that query again, and prints its results or the same answer with exit code 4. hog stores nothing between the two runs, so an agent can run several slow queries at once and resume each by its ID.
- hog prints a query ID, and takes one back with `--wait`, only when it has nothing but letters, digits, `_` and `-`, as every ID PostHog makes does. A query can join a run that another caller named with its own ID. hog then waits until the query finishes, also for an agent, and never prints that ID, because no quoting makes a command safe in every shell.
- PostHog keeps a query's status for a limited time. After that, `--wait` fails with `query_expired`, and the query has to run again.

## Setup

`hog setup` does the current step, keeps going through every step that needs nobody, and stops at the first one that needs the person or the agent.
`hog setup status` shows where the setup of this folder is, and changes nothing.
The setup is built for a coding agent: it works out what the project uses PostHog for, and runs `hog setup` itself after each step.
A person at a terminal gets prompts for any answer the options leave out.
Agents get JSON: `{ step, status, code, next: { kind, command, read, instructions }, done, context }`, where `next.kind` is `run`, `read`, `wait` or `done`. The outcome comes before `context`, so an agent that sees only the start of the output still knows where setup stands. `context.skills` lists skill names only, as `hog skills list` does, and `hog skills search` describes them.
[src/setup/README.md](src/setup/README.md) draws the steps for a person alone and for a person with an agent.
Setup runs only on the latest hog: it stops with `hog_outdated` and the update command when a newer release exists. See [Updates](#updates).

| Step        | `hog setup`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Done when                                    |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------- |
| `purpose`   | The agent works out what the project uses PostHog for from the conversation and the code, without asking, and passes it as `--reason` and the matching product ids as `--products a,b`. Without `--region`, setup uses the region of the latest hog login, or US Cloud.                                                                                                                                                                                                                                                                                                                                                                                                        | The answers are stored                       |
| `login`     | Starts a browser login to the chosen host, where new users can sign up, and returns `next.message` for the agent to send the person. The agent runs `hog setup` again without waiting for a reply, which waits up to 90 seconds (`next.waitSeconds`) for the approval and returns the same link while it is pending. `next.maxRunSeconds` is how long to give a run so it can save an approved login, and `next.maxRuns` how many runs in a row the agent makes before it hands the turn back. When hog picked the region, the message offers the other one, and `--region` moves the login there before it is approved.                                                       | A login for this folder's host and project   |
| `project`   | Names the project in `posthog.json`, tells PostHog which products were picked, and turns on session recording or exception capture when those were picked. A failure there only warns.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Always, once it ran                          |
| `agents-md` | Adds a note to `AGENTS.md`, and to `CLAUDE.md` when it doesn't import `AGENTS.md`, so a later session continues the setup.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | Always, once it ran                          |
| `install`   | Returns the project token and host, and the `hog skills read` commands for the install skill, its rules and the skill of each other product picked.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Both files were read, and setup ran after it |
| `review`    | Asks the agent to check its changes against the rules. `--reviewed` counts only on a run that starts at this step, so passing it with the install doesn't skip the check.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | `--reviewed`, or yes at the terminal         |
| `verify`    | Waits up to 30 seconds for events PostHog received since the setup started, and goes on without them. `context.events.status` is `found` or `none` when a count got an answer, and `failed`, with an `error`, when every count failed for a reason that can pass, such as a timeout. `hog setup status` at this step doesn't count, and gives `not_checked`.                                                                                                                                                                                                                                                                                                                   | Always, once it ran                          |
| `sources`   | Looks in the folder's manifests, `.env*` key names (never their values) and templates for tools whose data PostHog can import, such as Stripe or Supabase, using the tool catalog PostHog serves at `/api/wizard/tool_catalog/`. Puts `{ kind, label, mode, signal, url }` for each in `context.sources`, where `url` opens the source's connect page, and the page that lists them all in `context.sourcesIndexUrl`. PostHog builds both links. When it can't, as an older self-hosted PostHog, `url` opens the new-source page. A catalog that can't load only warns. A self-hosted PostHog's catalog comes only from that instance, and without one the step finds nothing. | Never stops                                  |
| `products`  | Lists the other products and the command that starts each, and the PostHog skills that could help later, which `hog skills add <skill...>` adds.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | `--products-ack`, or shown at the terminal   |
| `mcp`       | Checks whether the agent running setup has PostHog's MCP server, and puts `{ agent, configured, command }` in `context.mcp`. Changes nothing.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Never stops                                  |
| `connected` | Rewrites the note in `AGENTS.md` with the commands for later PostHog work. An agent gets the wrap-up to send the person as `next.message`, in plain words, with a link for each data source in `context.sources`, and the commands behind each offer in `context`. From then on `hog setup` shows a summary.                                                                                                                                                                                                                                                                                                                                                                   | Always                                       |

The setup belongs to the folder of the closest `posthog.json`, or to the working folder when there is none, so each app in a monorepo has its own.
The answers, the start time, the skill files `hog skills read` served in that folder and the finished steps live in `~/.posthog/setup/`, one file per folder. Everything else is checked on each run.
Without that file, as in a fresh clone, the setup starts at the first step it can't prove done, and a clone whose `AGENTS.md` has the final note counts as set up.
The note sits between `<!-- posthog:setup:start -->` and `<!-- posthog:setup:end -->`, and nothing outside the markers changes.

## API tool catalog

`hog api` runs the tools the PostHog MCP server offers, and calls the PostHog API directly with your login.
Each PostHog serves those tools as data at `/api/cli/catalog.json`, built from the code it runs, so new tools reach hog without a new release.

- hog downloads the catalog from the host it sends API calls to: `us.posthog.com` or `eu.posthog.com` for PostHog Cloud, or your own instance when it's self-hosted.
- hog downloads it when a `hog api` command runs and the saved copy is more than a day old. `hog api refresh` downloads it at once.
- The copy lives in `api-catalog.json` in hog's folder, one per host. When a download fails, hog keeps that copy, and without one it runs the tools built into it. Either way it waits an hour before it tries again.
- A host that answers 404, such as a self-hosted instance from before the catalog existed, gets the tools built into hog.
- Each tool in the catalog is a request plan: method, path, where each parameter goes, and how the response is trimmed. hog runs no code from it. Tools that need code, such as response redaction, name a module built into hog and its version, and a plan that names one hog lacks, or another version of it, uses the built-in tool.
- hog drops any tool whose plan has a field, a parameter place or a step it doesn't know, and keeps its built-in version of that tool. `hog api refresh` lists them, and so does `--debug` on any `hog api` command.
- A catalog in a format this hog can't read, or one that needs a newer hog, is ignored whole.
- `HOG_API_CATALOG=bundled` keeps the built-in tools, for a run that must not change between days.
- With `--skip-ssl-verification` or `NODE_TLS_REJECT_UNAUTHORIZED` set to `0`, hog neither downloads a catalog nor uses the saved one, because anyone on the network could have answered.
- A host on plain http gets the built-in tools for the same reason. A PostHog on this computer, such as `http://localhost:8000`, is the exception.
- A call that PostHog refuses for an unknown or invalid field, or that reaches a missing endpoint, says the tool definitions may be out of date, and how to get newer ones.

To work on the catalog locally, run hog against your dev stack with `--host http://localhost:8010`. `bin/start-backend` builds the catalog of your checkout when the backend starts, and `pnpm --filter=@posthog/mcp run build:cli:catalog` builds it again after you change a tool.

## Skills

PostHog's agent skills are the step-by-step guides agents follow for PostHog tasks. `hog skills` alone shows the commands, and none of them needs a login.

```bash
hog skills list                                   # every skill hog serves
hog skills search session replay                  # find skills by keywords
hog skills read instrument-integration            # read a skill and list its files
hog skills read instrument-integration --file references/COMMANDMENTS.md
hog skills read instrument-integration --file references/django.md --lines 1:40
hog skills add instrument-integration             # copy it into this repository
```

Each `hog skills read` reads one skill, or one file in it with `--file`. A file too large to show whole comes back as an outline of its headings with line numbers, to read in parts with `--lines`. A skill name works with or without its `posthog:` prefix, and commands in the skill text name the hog commands.
hog downloads the latest PostHog product skills and the latest context-mill release, the same assets the MCP server serves, every time it runs.
hog serves a product skill or a context-mill skill whose header sets `metadata.audience` to `customer`. It leaves out the rest, such as `scout` and `internal` skills.
hog reads each header from the bundle it downloads, so a newly published skill shows up without a hog upgrade.
hog can't evaluate feature flags, so it leaves out skills that need one, and skills limited to one consumer.
It saves them in `~/.posthog/skills/` (`HOG_HOME` moves the folder), and serves that copy only when a download fails, saying when the copy was saved. Project skills are only available through the MCP server.

`hog skills add <skill...>` copies skills into the repository, so later agent sessions find them without hog.

- The list splits the skills into two kinds: skills for using PostHog, such as analyzing a funnel, from the PostHog product skills, and skills for adding PostHog to code, such as an SDK for one framework, from context-mill.
- Agents get the names only, grouped by kind, as `{ learning: [...], implementation: [...] }`. `hog skills search` returns descriptions.
- The output starts with the result, then the folders written, then any notes.
- They go in the closest git repository, or in the working folder outside of one. The output names which.
- Claude Code reads `.claude/skills/<id>/` and Augment reads `.augment/skills/<id>/`. Every other agent reads `.agents/skills/<id>/`, as in the agent table of [`npx skills add`](https://skills.sh).
- The folder follows the agent running the command. `--agent <name>` overrides it and can repeat. With no agent, the skills go in `.agents/skills/`.
- A skill that is already installed stays as it is, unless you pass `--force`.
- Agents get `{ root, rootKind, agentSource, skills: [{ name, agent, path, status }], assets }`, where `status` is `installed` or `already_installed`.

## MCP server

`hog mcp add` adds PostHog's MCP server to your agent's settings, in the same file and format as the Wizard, so either tool sees what the other added.

| Agent          | `--agent`        | File                                                                                                             |
| -------------- | ---------------- | ---------------------------------------------------------------------------------------------------------------- |
| Claude Code    | `claude-code`    | `.mcp.json` in the closest git repository, or in the working folder outside one                                  |
| Cursor         | `cursor`         | `~/.cursor/mcp.json`                                                                                             |
| Codex          | `codex`          | `~/.codex/config.toml`                                                                                           |
| VS Code        | `vscode`         | `mcp.json` in VS Code's user folder                                                                              |
| Zed            | `zed`            | `~/.config/zed/settings.json`, or under `XDG_CONFIG_HOME` on Linux                                               |
| opencode       | `opencode`       | `opencode.jsonc` or `opencode.json` in `OPENCODE_CONFIG_DIR`, `XDG_CONFIG_HOME/opencode` or `~/.config/opencode` |
| Claude Desktop | `claude-desktop` | `claude_desktop_config.json` in Claude's app data folder, on macOS and Windows                                   |

- The entry is the server URL, `https://mcp.posthog.com/mcp`, and never a key. The agent logs in to PostHog with OAuth the first time it connects.
- The server serves PostHog Cloud, so a self-hosted host stops the command.
- The agent running hog gets the server. `--agent <name>` overrides it and can repeat.
- Other servers and comments in the file are kept. An agent that already has a `posthog` entry for PostHog's MCP server keeps it, unless you pass `--force`. For Claude Code, such an entry `claude mcp add` put in `~/.claude.json` counts too.
- A `posthog` entry that connects to another server stops the command with `mcp_foreign_server`, and hog writes nothing. `--force` replaces it.
- Agents get `{ added: [{ agent, path, status }] }`, where `status` is `added`, `replaced` or `already_added`.

## Global options

Every option below works on any command, and each has an environment variable.
A flag beats the environment variable, which beats `posthog.json`.

| Option                    | Environment                        | `posthog.json`  | What it does                                                                                                                       |
| ------------------------- | ---------------------------------- | --------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `--host <url>`            | `HOG_HOST`                         | `host`          | The PostHog host to use instead of the one in your credentials                                                                     |
|                           | `HOG_PROJECT_ID`                   | `projectId`     | The project to work in. It picks the stored login, and the project a personal API key or a CI job's token works in                 |
| `--dotenv-file <path>`    | `HOG_DOTENV_FILE`                  |                 | Read credentials from this file when the environment has none                                                                      |
| `-o, --output <format>`   | `HOG_OUTPUT`                       |                 | `text` or `json`                                                                                                                   |
| `--raw`                   | `HOG_RAW`                          |                 | Print a command's full result as JSON                                                                                              |
| `--debug`                 | `HOG_DEBUG`                        |                 | Print each HTTP request, its status and duration to stderr                                                                         |
| `--no-fail`               | `HOG_NO_FAIL`                      | `cli.noFail`    | Exit with code 0 instead of 1, 3 or 4, such as when `diff` finds drift or nobody is logged in. Usage errors still exit with code 2 |
| `--skip-ssl-verification` | `HOG_SKIP_SSL_VERIFICATION`        |                 | Accept any TLS certificate, for a self-signed self-hosted PostHog                                                                  |
| `--no-telemetry`          | `HOG_NO_TELEMETRY`, `DO_NOT_TRACK` | `cli.telemetry` | Send no anonymous usage data. See [Telemetry](#telemetry)                                                                          |
| `--rate-limit <requests>` | `HOG_RATE_LIMIT`                   | `cli.rateLimit` | The most requests per minute. No limit by default                                                                                  |
|                           | `HOG_DRY_RUN`                      |                 | Turns on `--dry-run` for every command that has one, and fails the commands that write without one                                 |

`--host` and `HOG_HOST` override the host of every credential source. `host` in `posthog.json` never sends your credentials elsewhere: `hog auth login` uses it, and other commands stop when your credentials are for another host.
Commands that only read run as usual in a dry run, and `auth login` and `auth logout` fail.
hog reads only the `HOG_` names. posthog-cli's `POSTHOG_CLI_` variables, `POSTHOG_HOME` and `POSTHOG_RELEASE_MODE` don't count.
`HOG_NO_UPDATE_CHECK=1` and `cli.updateCheck: false` stop every update request except setup's. See [Updates](#updates).

## Feedback

`hog feedback "hog query run cuts off long values"` sends a message to the PostHog team. Its first line is the summary, and the whole text goes along when it's longer.

- `--type` says what it's about: `cli` (hog itself, the default), `product`, `docs`, `mcp` or `other`. `--area` names the product or command, like `session replay`.
- `--sentiment` is `positive`, `neutral`, `negative` or `mixed`, and `--suggestion` says what would make it better.
- At a terminal, `hog feedback` alone asks for the message. Agents pass it as an argument, or `-` to read stdin.
- It sends the event `cli feedback submitted` to the project telemetry goes to, with the same `feedback_` properties as the MCP server's `agent-feedback` tool.
- Feedback goes out with telemetry off too, because you asked hog to send it. Then it carries no PostHog user, organization or install ID.
- `--dry-run` shows the summary and type without sending anything.
- Every error hog prints ends with a `hog feedback` command for it, like `hog feedback --area "hog query run" "<what happened>"`.

## Telemetry

hog sends usage events to PostHog, so the team can see who uses which commands and where they fail.

- `posthog cli command run`, once per command, the same event posthog-cli sends: the command, exit code, duration, the names of the options passed, the detected agent, the CI provider and runner (such as GitHub Actions on Depot or Blacksmith), the OS, and counts from the result, such as rows returned or endpoints pushed.
- `$mcp_tool_call`, once per `hog api call`, the event posthog-cli and PostHog's MCP server send for a tool call, so per-tool analytics count all three: the tool, its category, the duration, and whether it failed, with an error class and PostHog's error code. It never carries the input or the answer.
- `$exception` when a command fails, with the error code, message, hint and HTTP status. A message can name a file, or quote part of a query or an API answer.
- `error_tracking_cli_sourcemaps_upload_started`, `_finished` and `_endpoint_fallback`, as in posthog-cli.
- `cli notice shown`, once for each notice hog shows, with its ID and level, where it came from and whether it was a GitHub Actions annotation.
- `hog setup started`, with what the project uses PostHog for, the products picked and the region, `hog setup step completed` with the step, and `hog setup completed`. The sources step sends the Wizard's `wizard: warehouse sources detected`, with the count, kinds and modes of the data warehouse sources it found, or `wizard: tool catalog unavailable` when no host served the catalog, so the sources both find count together. It also records the scan in the project, as the Wizard does, with the tools it found, the package names, `.env*` key names and script hosts that matched, the files they are in, and a hash of the repository's `origin` URL and the folder's path. PostHog uses it to offer those sources in the app. An agent writes the reason from the conversation and the code, and a person types it at the prompt, which says that hog sends it. With telemetry off, hog keeps it on your machine only.

With a PostHog Cloud key, events belong to your PostHog user, organization and project, the same ones the web app uses.
hog looks them up once per key with `/api/users/@me/` and `/api/projects/<id>/`, and keeps the answer in `~/.posthog/hog-telemetry-identity.json` for 30 days.
A CI job that uses its OIDC token counts as its workload instead: events carry an ID hashed from the provider and the repository, the provider's name and your organization, and no person.
Without a key, with a self-hosted PostHog, or with a key that can't read those, events belong to a random ID in `~/.posthog/hog-telemetry-id`.
Usage events never carry argument or option values or API keys, except the setup answer above.
`hog api call` adds the name of the tool it ran, also when the call fails.
When you log in, hog ties the random ID's earlier events to your PostHog user, so what you did before logging in, such as the first `hog setup` answers, counts with your sign-up.
`hog skills read` adds the names of the PostHog skills it served, how it read them, and whether each release came from the network or the saved copy. A name counts only once it matched a published skill, so the event never carries what you typed, such as a skill that doesn't exist. `hog skills search` adds only how many skills it found, never the keywords.

hog sends the events from a separate background process after the command ends, so you don't wait for them. In CI and with `--debug`, the command sends them itself before it exits.

Telemetry is on by default and goes to the same PostHog project as posthog-cli's.
Turn it off with `--no-telemetry`, `HOG_NO_TELEMETRY=1`, `DO_NOT_TRACK=1`, or `"cli": { "telemetry": false }` in `posthog.json`.

## posthog.json

Project settings live in `posthog.json`, which hog looks for from the current folder up to the git root. The closest one wins.
It never holds API keys, so it can hold the `host` and `projectId` hog uses in CI.
`host` and `projectId` also pick which of your stored logins a command uses, so each app in a monorepo can work in its own project:

```text
repo/
├── apps/web/posthog.json   { "host": "https://us.posthog.com", "projectId": 1 }
└── apps/api/posthog.json   { "host": "https://us.posthog.com", "projectId": 2 }
```

Run `hog auth login` in `apps/web` and pick project 1, then in `apps/api` and pick project 2. Commands in each folder then use that folder's login. See [Logins and projects](#logins-and-projects).
When the file isn't valid, every command stops with `invalid_config` except `hog config check`, which lists the problems.
Point `$schema` at the published schema to get validation in your editor:

```json
{
  "$schema": "https://raw.githubusercontent.com/PostHog/posthog/master/hog/posthog.schema.json",
  "errorTracking": {
    "release": { "name": "my-app" },
    "sources": [{ "path": "app/build/outputs/mapping/release", "mapId": "<map id>" }]
  }
}
```

`errorTracking.releaseMode` sets the default for `--release-mode`. `HOG_RELEASE_MODE` overrides it.
`endpoints.dir` names the folder of endpoint files, so `hog endpoints pull`, `diff` and `push` work without a path. It must be inside the project.
`hog schema pull` keeps its entries under `languages` in the snake case posthog-cli uses, so either CLI can regenerate an SDK the other set up. It writes to an `output_path` only inside the project, and refuses a path inside the repository that links out of it. `--file` can name a path outside the repository.
A `typescript` entry with `"sdk": "none"` holds event types only, with no posthog-js import, for posthog-react-native or any other SDK. `--sdk` sets it, and later pulls keep it.
A `golang` entry with `"sdk": "posthog-go"` or `"posthog-go-v2"` pins the posthog-go version, and `--sdk` sets it. Without it, hog follows the nearest `go.mod`, and at a terminal asks when that does not decide. Older hog versions reject a `golang` entry with `sdk`. posthog-cli always writes 1.x.
posthog-cli rewrites `posthog.json` with only `languages` when it pulls, so it drops the other settings. Restore them from version control after running it.

`posthog.schema.json` is generated from `src/core/config.ts` with `pnpm --filter hog schema`.

## Error tracking

`hog error-tracking` finds the artifacts in each path and detects their type from the files:

- a `.js`, `.mjs` or `.cjs` file is a JavaScript bundle when its sourcemap exists, through its `sourceMappingURL` comment or a `.map` file next to it
- a `.bundle` or `.jsbundle` file is a React Native bundle when its sourcemap exists
- a `.map` file is a Hermes map when it has `x_hermes_function_offsets`, which only the Hermes compiler writes
- a `.map` file with a `debugId` uploads on its own, under that ID, when a program `bun build --compile` wrote sits next to it under the same name without `.map` (`app` or `app.exe` beside `app.map`), and no bundle in the selected paths references the map. `bun build --compile --sourcemap` writes such a map, and hog skips the executable. hog knows the program by the section Bun stores the app in. A map beside any other file stays skipped, and an ELF or Mach-O file there uploads as a native file
- a `.txt` file is a ProGuard or R8 mapping when its content parses as one
- a `.dSYM` folder is an Apple debug symbol bundle, and hog uploads each architecture in it separately
- any other file is an ELF or Mach-O binary when its first bytes say so. hog uploads it when it has debug info and a build ID or UUID, and lists why it skipped the others. hog never uploads a program `bun build --compile` wrote: it uploads the map beside it, or says to build with `--sourcemap` when there is none
- a `.jvmbundle` file is a JVM source bundle that `hog error-tracking bundle` wrote

Without paths, the commands read `errorTracking.sources` from `posthog.json`, where `ignore` globs skip files. Each folder there must be inside the project. Pass a folder outside it on the command line.
`upload` and `process` take `-` to read the paths from stdin, one per line, so a build tool can pass every file it wrote.
When you pass JavaScript file paths, hog skips a readable bundle if it has neither a sourcemap reference nor an adjacent `.map` file.
An unreadable bundle or an unresolved sourcemap reference fails the command. An upload also fails if none of the paths contain an artifact to upload.
`--kind` skips detection.
hog skips a bundle whose sourcemap is outside the selected paths and never opens that map, so it never reads, rewrites, uploads or deletes a file elsewhere.
`inject` and `process` leave a Bun bundle whose first line is `// @bun @bun-cjs` or carries `@bytecode` as it is, because Bun stops running it when code goes above that line. It uploads under the debug ID Bun wrote, which posthog-node reads from the file, and `upload` warns when a `// @bun` bundle keeps its map beside it without `--delete-after`, because Bun applies that map when the bundle runs.

JavaScript releases work in two modes, as in posthog-cli:

- `event`, the default, puts the release in the snippet hog adds to each bundle, so every event carries it. Chunk IDs come from the bundle content, so the same build gets the same IDs.
- `symbol-set` puts the release in the sourcemap, and gives a bundle a new random chunk ID when its release changes.

Release names and versions default to Git or supported CI metadata when omitted. Without that metadata, incomplete coordinates do not stop a build: `hog error-tracking release` returns `null`, and JavaScript and Hermes symbols can upload without a release. Symbol-set uploads warn when they cannot associate the symbols with a release. Pass both `--release-name` and `--release-version` to associate them in a Git-free build. Git read failures needed to complete the coordinates and release API failures still stop the command.

Java and Kotlin source files upload as one bundle, so PostHog can show the code around each JVM stack frame.
hog never detects a source folder, so it uploads source code only from a folder of the `jvm` kind: pass `--kind jvm`, or set `"kind": "jvm"` on the source in `posthog.json`.

- `bundle` keys each file by the package it declares, because Kotlin allows a folder that doesn't match the package. It skips hidden folders, `node_modules`, test source sets such as `src/test` and `src/jvmTest`, and `build`, `target` and `out` folders next to a build file or `src` folder. Two different files with the same package and file name are left out with a warning, because a stack frame can't tell them apart.
- The bundle ID comes from the files alone, so the same sources give the same ID in every build, checkout folder and release, and an unchanged bundle uploads nothing. The bundle uploads without a release.
- `--meta-out <folder>` writes `posthog-meta.properties` after a successful upload, with the bundle ID as `io.posthog.proguard.mapid` and the release ID as `io.posthog.release.id`. Package it on the classpath, and the PostHog server SDK sends both with each exception. hog removes the file from an earlier run first, so a failed upload never leaves an old ID behind. A dry run leaves the file as it is.

```bash
hog error-tracking bundle src/main/java src/main/kotlin --output-dir build/posthog
hog error-tracking upload build/posthog --meta-out build/generated/posthog
# or both in one step
hog error-tracking process src/main/java src/main/kotlin --kind jvm --meta-out build/generated/posthog
```

React Native with Hermes takes three steps, because the Hermes build runs between them:

```bash
hog error-tracking inject android/app/build/generated/assets         # before the Hermes build
hog error-tracking clone index.android.bundle.map index.android.bundle.hbc.composed.map
hog error-tracking upload android/app/build/generated/sourcemaps     # the composed maps
```

`inject`, `clone`, `upload` and `process` hand their file work to `hog-worker`, a program that ships next to `hog` in every install.
hog starts only the `hog-worker` in its own folder, and the two must come from the same release.
A hog that can't use its worker stops before it changes a file:

- `worker_missing`: no `hog-worker` sits next to `hog`, for example in an image that copied only the `hog` binary. Copy both files, or follow the hint, which names the command for your install, such as `hog upgrade`.
- `worker_mismatch`: the `hog-worker` next to `hog` comes from another release, or is another program. Follow the hint, which names the command for your install. For a copy the install script put there, `hog upgrade` installs the same version again when the two don't match.

hog uploads the same bytes and content hashes as posthog-cli, so either CLI can re-upload what the other uploaded. A few things differ on purpose:

- `posthog-cli sourcemap`, `hermes`, `proguard`, `dsym` and `symbol-sets upload` are `hog error-tracking`, with paths as arguments instead of `--directory` and `--path`
- hog reads dSYM bundles itself, so it needs neither Xcode's `dwarfdump` nor `lipo`, and uploads dSYMs from Linux too
- `--include-source` reads a binary's DWARF itself, with the same rules as posthog-cli, to bundle the source files it names. Where posthog-cli crashes on a malformed binary, hog uploads it without sources
- native releases come from the flags, `posthog.json` or git, as in `posthog-cli symbol-sets upload`. hog doesn't read the release from the dSYM's `Info.plist`, as `posthog-cli dsym upload` does
- `upload` sends only Hermes maps it detects. posthog-cli treats every JSON file in the folder as a map, and fails when it finds Metro's map there
- hog walks folders in sorted order and skips `node_modules`, `.git` and symlinks, so two machines visit the same files in the same order
- `--dry-run` shows the plan and the content hashes without writing files or contacting PostHog. posthog-cli's `--dry-run` skips the whole command.

## Credentials

`hog` reads credentials from these sources, in order:

1. `HOG_PERSONAL_API_KEY` in the environment, with the project ID in `posthog.json` as `projectId` or in `HOG_PROJECT_ID`, plus an optional `HOG_HOST`. The key is a personal API key: it acts as you, with your access. Never put it in `posthog.json`.
2. The same variables in the file `--dotenv-file` or `HOG_DOTENV_FILE` names. A missing file prints a warning and hog moves on to the next source.
3. In a CI job of a supported provider, with the project ID in `posthog.json` or `HOG_PROJECT_ID`, the job's OIDC token. See [CI without a stored key](#ci-without-a-stored-key).
4. What `hog auth login` stored, one login per host and project: a short-lived OAuth token for that project, or a personal API key you pasted. It lives in the system keychain (Keychain on macOS, Credential Manager on Windows, Secret Service on Linux), or `credentials.json` in hog's folder when hog can't use the keychain, such as over SSH or in a container. Only you can read that file.

hog doesn't read `~/.posthog/credentials.json`, the file `posthog-cli login` writes (`HOG_HOME` moves the folder). Run `hog auth migrate` once to move its key into hog's store.

`--host` and `HOG_HOST` override the host from any of these.
A `host` in `posthog.json` never sends a key to a host it wasn't made for.

### Logins and projects

An OAuth token works in the one project you picked when you approved it, so hog keeps one login per host and project.
A command picks a login from the closest `posthog.json`:

| What names the host and project                       | Login hog uses                                                                               |
| ----------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| The closest `posthog.json` has `host` and `projectId` | The login for that host and project                                                          |
| `--host`, `HOG_HOST` or `HOG_PROJECT_ID` is set       | They replace the values in `posthog.json`, then hog uses the login for that host and project |
| Nothing names a project                               | Your latest login to the host that is named, or else to the host you last logged in to       |
| A project is named, and hog has no login for it       | None. The command stops with `project_mismatch`, and `hog auth login` adds the login         |

`posthog.json` with a `projectId` and no `host` means that project on the host you last logged in to. When `--host` or `HOG_HOST` names another host than `posthog.json`, its `projectId` doesn't count, because a project ID belongs to one host.
`hog auth status` names the `posthog.json` it found, the login it picked and why.
A personal API key in `HOG_PERSONAL_API_KEY` and a CI job's token don't use stored logins: they take the project from `HOG_PROJECT_ID` or `posthog.json`.

hog's folder is `~/Library/Application Support/hog` on macOS, `$XDG_CONFIG_HOME/hog` or `~/.config/hog` on Linux, and `%LOCALAPPDATA%\hog` on Windows.

### CI without a stored key

A CI job can trade the OIDC token its provider issues for a PostHog token, so no key is stored in the CI provider.
hog supports GitHub Actions, GitLab.com and Depot CI.
An organization admin trusts the repository once, and each run of the job then gets a token that lives a few minutes.

1. In the repository, logged in with `hog auth login`, run `hog ci setup --scope error_tracking:write`, listing every scope the job needs, separated by commas, like `--scope error_tracking:write,query:read`. hog asks which runs may get a token, such as pushes to a branch or deploys to an environment, with the presets and explanations PostHog offers for the provider. Pass them as options instead, like `--preset branch_push=main`. An agent gets the list of presets it still needs, with the same explanations.
2. hog finds the CI provider and the repository from the origin remote, and asks PostHog to trust it in your project. When the repository has config for more than one provider, such as `.github/workflows` next to `.depot/workflows`, pass `--provider depot_ci` or `--provider github_actions`. PostHog looks up the repository's ID, so a deleted and re-created repository with the same name doesn't match.
3. An organization admin approves the request in the browser. When you are one, hog opens the page and waits. Otherwise it names the admins and prints the link to send them. `hog ci setup --wait` checks on the request later.
4. Add the `host` and `projectId` hog prints to `posthog.json`, and the snippet it prints to the job, which gives the job an OIDC token. Setting `HOG_HOST` and `HOG_PROJECT_ID` in the job works too, and a self-hosted PostHog needs `HOG_HOST`.

In the job:

- hog asks the provider for a token whose audience is the PostHog host, and exchanges it for a token that works in the project with the scopes the admin allowed.
- Put the project ID and the host in `posthog.json` as `projectId` and `host`, which is simpler than setting `HOG_PROJECT_ID` and `HOG_HOST` in every job. The environment variables win when both are set.
- A `host` in `posthog.json` counts here only when it is PostHog Cloud (`https://us.posthog.com` or `https://eu.posthog.com`), so a change to the file can't send the job's token elsewhere. A self-hosted PostHog needs `HOG_HOST`, and a job stops when posthog.json names one without it. Without either, hog uses `https://us.posthog.com`.
- The token lives a few minutes. hog keeps it in memory for the run, never on disk, and exchanges again before it expires.
- `HOG_PERSONAL_API_KEY` still wins when it is set.

### Logging in and out

- At a terminal, `hog auth login` asks where your PostHog account is hosted, opens the browser, and waits for you to approve. The address PostHog opens at, us.posthog.com or eu.posthog.com, tells you which to pick.
- On the approval page you check the code, pick a project and see what hog will be able to do. The token only works in that project, and it renews automatically.
- Each project keeps its own login, and logging in to another project keeps the others. `hog auth login` writes the host and project to `posthog.json` in the current folder, or to the closest one above it, and says which file it changed.
- `hog auth login --read-only` asks only for read access. To change something later, run `hog auth add` with the write scopes you need.
- `hog auth add insight:write dashboard:write` adds scopes to your login. hog asks for the scopes you already have plus the new ones, and the approval page keeps the new ones ticked. In the same project, commands that are still running keep working with the new token. Agents finish with `hog auth add --wait`.
- When PostHog refuses a request because your login lacks a scope, hog asks at a terminal whether to add it with `hog auth add`, then sends the request again. Agents get the error `step_up_required` with the `hog auth add` command to run. A personal API key gets the scopes to add to the key in PostHog.
- `hog error-tracking upload`, `hog error-tracking process`, `hog endpoints push` and `hog api call` check your scopes before they change anything, so they don't stop halfway.
- An agent or a script cannot answer prompts, so `hog auth login --region us` returns at once with a link and a code for a person to approve. `hog auth login --wait` then saves the token. Running `hog auth login` again before the code expires returns the same link.
- Each login checks that hog can use the keychain, and records where it stored the token in `settings.json` in hog's folder, so other commands don't check again. The keychain, or the credentials file, keeps only the secrets. The rest of the login, such as the project and the scopes, is in `settings.json`. When the keychain shows a dialog, choose "Always Allow".
- Self-hosted PostHog has to reach posthog.com to log hog in, because hog's OAuth client is described there. Without that, set the environment variables above.
- In CI, skip login. Use the job's OIDC token (below), or set the environment variables above.
- `hog auth status` checks the credentials against PostHog, and names where they come from, their scopes and when the token expires. `hog auth logout` revokes the login commands in this folder use, the one `hog auth status` shows, and removes it from this machine. `hog auth logout --all` does the same for every login hog stored. Both warn when an environment variable still holds a key.

## Develop

Each command is one file under `src/commands/`, and declares what people and agents see separately.
[AGENTS.md](AGENTS.md) has the layout and the steps to add a command.

Install [Bun](https://bun.sh) 1.3.3 or later, then from the repo root:

```bash
pnpm --filter hog hog --help  # run hog from source
pnpm --filter hog build:worker # build hog-worker, which `hog error-tracking` runs
pnpm --filter hog unit        # build hog-worker, then run the tests
pnpm --filter hog typecheck   # check types
pnpm --filter hog compile     # build dist/hog for this machine
```

`hog error-tracking` hands its file work to hog-worker, the Rust program in `worker/`, so those commands and their tests need a Rust toolchain. A run from source starts the worker that `build:worker` leaves in `worker/target/release/`. A compiled hog starts the `hog-worker` next to its own binary, and never looks for one anywhere else.

A build from `pnpm compile` or a run from source reports the version in `package.json` without a build date, and never checks for updates.

hog reads credentials only from the sources above. Runs from source keep their keychain items under their own name, so they never read or replace an installed hog's login. Bun would otherwise load a `.env` or `bunfig.toml` from the working folder, so the scripts turn that off. Older Bun versions ignore those flags, hence the minimum version.

## Releases

hog releases the way posthog-cli does: a sampo changeset says what changed, and a person approves each release.
The `Release hog` workflow (`.github/workflows/release-hog.yml`) runs it, and `release/` holds its scripts.

A change to code compiled into hog that the downloadable tool catalog can't deliver, such as a change to the MCP code the CLI library bundles, needs no changeset of its own.
Every release builds master, so it ships those changes anyway.
`release/catalog-gap.ts` reads the build metafiles of hog and the CLI library to find the compiled files the catalog can't deliver.
It also counts every change under `worker/`, because hog-worker ships in every release beside hog.
A change to the generated API schemas in `services/mcp/src/generated/`, or to the registry of generated tool modules, counts only when it reaches a tool the catalog doesn't carry or hand-written code, because hog builds every tool the catalog carries from its catalog entry.

On a pull request with such a change and no changeset, the `hog release check` workflow comments with the files and the choices below, and deletes the comment once a changeset is added. It runs the pull request's code with no secrets, so it works on forks, and `hog release check comment` posts the comment from the default branch.
Before each release, and on each weekly run, the release workflow runs `release/catalog-gap.ts` against the last release tag.
When a pull request changed one of those files and added no changeset, the release adds one changeset that lists every such pull request by number and title: a patch, or a minor when the catalog format version changed.
That changeset exists only in the release run and never lands on master.
The weekly run releases for it alone, so those changes reach users within a week.
The same job fails when the sparse checkout of the release build leaves out a compiled file, since that build would fail after the approval.

To add a changeset yourself, run from `hog/`:

```bash
sampo add --package npm/hog --bump patch --message "Describe the change for the changelog"
```

sampo gives the file a random name under `hog/.sampo/changesets/`: rename it after the change, then commit it.

The file name says when the changeset releases:

| File name          | Releases                                    |
| ------------------ | ------------------------------------------- |
| `weekly-<name>.md` | In the weekly run, on Tuesdays at 14:00 UTC |
| Any other name     | When its pull request merges                |

Choose when a change ships:

- No changeset: a change to code compiled into hog ships in the next release, at the latest the weekly one, listed by its pull request title.
- `weekly-<name>.md`: the same timing, with your own changelog line.
- `<name>.md`: a release when the pull request merges, which costs one approval. Use it for a new tool or behavior users need now, a fix for a bug users hit, or a security fix.

Use `minor` for a new command, a new capability users can see, or a catalog format change, and `patch` for anything else.
The file holds one sentence that tells users what changed:

```md
---
npm/hog: patch
---

Describe the change for users.
```

The `weekly-pr-<number>.md` changesets that CI once added wait for the weekly run too. sampo reads every line of the front matter as a package and a bump, so the timing can only live in the file name. Every release ships all pending changesets. To release sooner, run the `Release hog` workflow by hand.

> [!NOTE]
> The approver check is off for now: the workflow still needs one approval in `hog-release`, but it doesn't check who gave it. Steps 2 and 4 describe the check as it runs when it is on.

When a release starts, the workflow:

1. Posts an approval request in the hog releases Slack channel, naming the pull requests the release ships and who can't approve it.
2. Waits for approval in the `hog-release` environment. Nobody who opened, merged or pushed commits to a pull request that added one of those changesets, or changed anything the release build reads, can approve. `hog/release/check-approvers.sh` holds that list of paths: the trees hog compiles in, all of `hog/` and `services/mcp/`, the dependency files and local actions the build installs with, and the release workflow. A pull request that edits the check or `catalog-gap.ts` owns the release that ships it. The workflow also passes `HOG_SOURCE_PATHS`, and the compiled files once the release builds, as extra paths, which only add owners. So a tree hog starts building from counts before a tag carries a longer list, and the gap job warns until it does. The check runs as the last release tag has it, so a change to the rule applies from the release after the one that ships it. A tag whose copy predates the list runs the copy the workflow names by its git blob in `COMPILED_OWNERS_CHECKER_BLOB` instead, and only when master's history has that blob as the checker.
3. Adds the changeset for compiled changes when the release needs one, then runs `sampo release`, which bumps `hog/package.json` and writes `hog/CHANGELOG.md`, and opens a release pull request with the bump. A second App approves it, and it goes through the merge queue.

Merging the release pull request runs the workflow again, which:

4. Checks that the releaser App made the release commit, and that it changes only the release files and the version in `hog/package.json`. Then it runs the approver check again on everything since the last release tag, since the changes that merged while the release pull request waited ship in the build too. When an approver owns one of them, nothing publishes: revert the release pull request, which restores the changesets it consumed, and run the `Release hog` workflow by hand so someone else approves a new release.
5. Compiles hog for every target, with the version and the release commit's date as the build date. A second job cross-compiles `hog-worker`, the Rust program in `worker/` that ships next to hog, for the same targets with the same version. It runs `release/build-worker.sh`, which builds in the Docker image `release/worker-cross.Dockerfile` pins.
6. Signs and notarizes the macOS builds of hog and `hog-worker` in the `hog-publish` environment, which has no reviewers, admits only master, and is the only environment the release bucket trusts. A missing certificate or notarization credential fails the release. Then it packs both binaries into each archive and npm platform package, and uploads the archives to `releases.posthog.com/hog/v<version>/`.
7. Runs the signed Apple silicon build in a job without secrets, to check that hog starts and that it runs `error-tracking inject` with its `hog-worker`.
8. Publishes the npm packages, platform packages first, and waits until npm serves each one. npm takes minutes to serve a new version, and an install in that window gets `hog` without its binary. Then it checks that a clean `npm install hog@<version>` installs that version and the Linux x64 binaries this run built, comparing the bytes without running them. Only after that does it create the GitHub release and the `hog/v<version>` tag, and point `hog/latest/manifest.json`, the install scripts and `Formula/hog.rb` in `PostHog/homebrew-tap` at it. One release at a time does this step.

A release takes two merges, the change and then the release pull request, and one approval.

- Re-run the failed jobs to finish a release that stopped. Files under a version never change: once a version's upload is complete, a rerun reuses its files instead of signing again. An upload that stopped halfway starts over. GitHub, npm and the formula skip what they already have.
- A stable release moves `hog/latest/manifest.json`, npm's `latest` tag, the install scripts and the formula. A prerelease moves only `hog/beta/manifest.json` and npm's `beta` tag. Either moves the beta manifest when it's the newest release of any kind. A rerun of an older version never moves any of them back, and a manifest the workflow can't read stops the release instead.
- To release prereleases, run `sampo pre enter beta --package npm/hog` in `hog/` and merge that change. It turns the version into `<version>-beta` without a release. From then on each release is a prerelease, such as `1.2.0-beta` and then `1.2.0-beta.1`, and sampo moves the changesets it uses to `.sampo/prerelease/`.
- To go back to stable releases, run `sampo pre exit --package npm/hog`, then set `version` in `hog/package.json` to the last stable release before you merge. The next release applies every change since that release, so `1.2.0-beta.1` ends in `1.2.0`. Without that edit, sampo applies the prerelease changes again on top of `1.2.0` and releases a later version, such as `1.3.0`.
- Changesets that merge while a release pull request waits start the next release when it merges.
- To retire a broken release, set `minimumVersion` in `release/minimum-version.json`. The next release carries it in its manifest.
- To send a message to installed hogs, such as an end of support, add a notice to `CLI_NOTICES` in `posthog/cli_notices.py`, as [Notices](#notices) describes.
- Don't run `sampo publish` or push `hog/v*` tags by hand.

```bash
bun release/compile.ts --version 1.0.0 --target darwin-arm64   # a release build for this machine
release/build-worker.sh --version 1.0.0 --target darwin-arm64  # its hog-worker, built in Docker
bun test release/                                              # the install script and launcher tests
```
