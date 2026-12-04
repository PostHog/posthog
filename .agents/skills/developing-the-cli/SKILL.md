---
name: developing-the-cli
description: >
  Changes PostHog's command line in this repo: hog, the TypeScript CLI in `hog/`, and its Rust
  helper hog-worker. posthog-cli, the Rust CLI in `cli/`, is deprecated and frozen. Use before
  writing, fixing, or reviewing code under `hog/` or `cli/`, including symbol and sourcemap uploads,
  dSYM, Hermes and ProGuard handling, releases, login and credentials, query, endpoints, and schema
  commands, a security fix in either CLI, or a request to change posthog-cli. Carries the freeze on
  `cli/` and the few changes it lets through, the upload parity goldens, and the test and release
  steps. Trigger terms: hog CLI, hog/, hog-worker, posthog-cli, cli/, bun, cargo, upload.ts, parity
  golden, sampo changeset, posthog-cli-maintenance.
---

# Developing the CLI

| CLI           | Folder | Language        | Status                                                                                                               |
| ------------- | ------ | --------------- | -------------------------------------------------------------------------------------------------------------------- |
| `hog`         | `hog/` | TypeScript, Bun | The PostHog CLI, published as `hog` on npm, Homebrew and the install script. See `hog/README.md`                     |
| `posthog-cli` | `cli/` | Rust            | Deprecated and frozen. Old builds still run it, and every published version stays available, but it gets no new work |

hog hands the file work of `hog error-tracking` to hog-worker, a Rust program in `hog/worker/` that ships next to the `hog` binary.

## posthog-cli is frozen

**Every change goes into hog. `cli/` takes no new features, fixes or refactors.**
A bug that posthog-cli users hit is fixed in hog, and the [migration guide](https://posthog.com/docs/cli/migrating) moves them there.
Don't port a hog change back to `cli/`.

CI enforces this: the `Check posthog-cli stays frozen` step in Backend CI fails any pull request that changes a file under `cli/`.
Only these changes go through, after Team Growth agrees in the pull request:

- The deprecation notice patches that the RFC plans, and their channel changes.
- A security fix, which lands in hog in the same pull request or before it.
- Removing `cli/` and its workflows.

For those, add the `posthog-cli-maintenance` label and push again. A re-run keeps the old labels, so it doesn't see a label added after the push.
Don't add the label to make a check pass without that agreement.

## Change hog

Read `hog/AGENTS.md` before the first edit. It holds the layout, the command, output, error and typed-boundary rules, and the rules for hog-worker and its protocol.

### Uploads must match posthog-cli

Projects move to hog while their older builds still run posthog-cli, so both upload the same chunks.
hog must send the same bytes, content hashes and requests as posthog-cli, or the second upload fails with `content_hash_mismatch`.

- Read `hog/test/parity/README.md` before changing anything that reaches an upload. The goldens there came from the frozen posthog-cli, so they stay the reference: an upload change that breaks one is a bug in the change, not in the golden.
- The symbol code in `hog/worker/src/` started as a copy of posthog-cli's, and each copied file names its `cli/` source in its first comment. `hog/worker/src/` is now the only copy that changes.
- A crate that decides a written byte, such as `sourcemap` or `posthog-symbol-data`, is pinned in `hog/worker/Cargo.toml` to its version in `cli/Cargo.lock`, and `hog/test/parity/worker-pins.test.ts` fails when they differ. Keep those pins. Raising one changes what hog uploads, so it needs Team Growth's agreement first.

### Releases

Every user-visible change needs a sampo changeset in `hog/.sampo/changesets/` (`--package npm/hog`). Write it in the pull request, with a sentence that tells users what changed, and rename the file sampo writes after the change.
A change that only reaches hog through code compiled into it, like the MCP code in `services/mcp/`, needs no changeset: the release workflow adds one that lists those pull requests, and the `hog release check` workflow comments on the pull request when that applies. The Releases section of `hog/README.md` has the commands.

- hog-worker has no release of its own. The `Release hog` workflow builds it with hog's version and ships both binaries in every archive and package, so the release check counts a change under `hog/worker/` like code compiled into hog.
- The changeset's file name decides when it ships, because sampo accepts nothing but packages and bumps in the front matter. `weekly-<name>.md` waits for the weekly run on Tuesdays at 14:00 UTC, so use it when the change can wait. Any other name starts a release, which a person approves, when the pull request merges: use it for a new tool or behavior users need now, a fix for a bug users hit, or a security fix.
- Changes to code compiled into hog without a changeset also wait for the weekly run, which finds them since the last release tag and releases for them alone. Whoever worked on those pull requests can't approve that release.
- Bump `minor` for a new command, a new capability users can see, or a catalog format change, and `patch` for anything else.

### Test

```sh
# hog. `unit` builds hog-worker first, so it needs a Rust toolchain
pnpm --filter hog unit
pnpm --filter hog typecheck

# hog-worker, from hog/worker/
cargo fmt -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
```

hog-worker's `cargo test` checks the container goldens. hog's tests and `hog/test/parity/` run the worker through the real CLI, so a worker change is tested there.
hog tests drive the real CLI with `runHog` from `hog/src/testing.ts`, and its `respond` option fakes PostHog and object storage, so a test can cover a failure without a server.
Use `/writing-tests` for the regression test.

## Change posthog-cli under the label

Only for the changes the freeze lets through.

- Find the code with the commands table in the [migration guide](https://posthog.com/docs/cli/migrating#commands) and these pairs:

  | posthog-cli                                                                                          | hog                                                      |
  | ---------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
  | `cli/src/api/symbol_sets.rs` (upload protocol)                                                       | `hog/src/error-tracking/upload.ts`                       |
  | `cli/src/sourcemaps/`, `debug_symbols/`, `dsym/`, `proguard/` (reading, rewriting and packing files) | `hog/worker/src/`                                        |
  | The flags, skips, warnings and output of those commands                                              | `hog/src/error-tracking/run.ts`, `pairs.ts`, `native.ts` |
  | `cli/src/release/`, `cli/src/utils/git.rs`                                                           | `hog/src/error-tracking/release.ts`, `git.ts`            |
  | `cli/src/login.rs`                                                                                   | `hog/src/commands/auth/`, `hog/src/posthog/`             |
  | `cli/src/experimental/`                                                                              | `hog/src/commands/query/`, `endpoints/`, `schema/`       |

- Port the behavior, not the code, and check how the runtimes differ. For example, reqwest puts the request URL in its error text, while Bun's `fetch` keeps it off `error.message`, so a redaction needed in Rust may not be needed in hog. Name such a difference in the pull request.
- Add a changeset in `cli/.sampo/changesets/` (`--package cargo/posthog-cli`). `cli/.sampo/README.md` has the commands.
- Run its checks:

  ```sh
  cargo test --locked --manifest-path cli/Cargo.toml
  cargo clippy --locked --manifest-path cli/Cargo.toml --all-targets -- -D warnings
  cargo fmt --manifest-path cli/Cargo.toml -- --check
  ```

## Show the terminal in the PR

A PR that changes what the CLI prints, asks or exits with shows it in the description.
Add a mockup of the terminal for each case that changed: success, each error, and each prompt, as a person at a terminal sees it.
When agent output (`-o json`) changed, show that too.

- Copy the mockup from a real run, such as `pnpm --filter hog hog <command>`. Write one by hand only for a state you can't reach locally, and say which.
- Put each in a `console` code block that starts with the command, and give the exit code when it isn't 0.
- Every new error code, and every case a review fix adds or changes, gets its mockup in the same push.
- Reviewers judge wording, order and hints from the mockup, so they don't have to check out the branch to see what users get.

## Before you report done

- The change is in hog, and `cli/` is untouched, or the PR has Team Growth's agreement and the `posthog-cli-maintenance` label.
- The PR description shows the terminal for each changed case.
- hog's tests pass, `hog/test/parity/` is green, and the worker's `cargo fmt`, `cargo clippy` and `cargo test` pass when `hog/worker/` changed.
- `hog/` has a changeset when its behavior changed.
- Use the `cli` scope in the PR title, as in `fix(cli): ...`.
