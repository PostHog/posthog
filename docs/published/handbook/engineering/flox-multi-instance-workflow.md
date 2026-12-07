---
title: Isolated Development with Flox
showTitle: true
noindex: true
---

This guide explains how to create isolated PostHog development environments using Flox and Git worktrees for seamless branch switching.

> This guide builds on the [developing locally](./developing-locally) setup.
> You should have Flox installed and be able to run `hogli start`
> (PostHog's developer CLI, available inside the Flox environment) before proceeding.

**Key Benefits:**

- Work on multiple branches simultaneously with isolated environments
- Each worktree has its own Flox environment and Python dependencies
- Quick switching between features, bug fixes, and PR reviews
- Standard `hogli start` command works in each worktree

> **Important:** Only one PostHog instance (`hogli start`) can run at a time since they all use the same ports. The workflow focuses on quickly stopping one instance and starting another.

## Light worktrees

You only need the full setup below when you want to run the app in a worktree. For edit and commit workflows, a plain `git worktree add <path> <branch>` is enough:

- Pre-commit hooks (lint-staged, hogli, ruff, ty) work out of the box: they borrow the main clone's `node_modules` and Python venv automatically, as long as the worktree's `pnpm-lock.yaml` and `uv.lock` match the main clone's.
- The main clone must also have finished installing those lockfiles. `flox activate` records each install in `.flox/cache`, so a main clone that pulled new lockfiles without installing them, or whose install failed, lends nothing until its next successful activation.
- The borrow lasts for one hook process. The worktree gets no `node_modules` or venv of its own, so editors, typecheck and tests need `flox activate` first.
- Borrowed tooling runs the main clone's copy of first-party code. The running `hogli` framework and `@posthog/*` resolve there rather than to your branch, because editable installs and workspace links point at whichever clone ran the install. Run `flox activate` in the worktree before changing either.
- `hogli` commands import the worktree's copy of each editable Python package, such as `owners_yaml`, so they do not run against an older main clone. Other Python processes on the borrowed venv still import the main clone's copies.
- If a lockfile differs, the hooks tell you what to install locally instead.
- Use `phw` (below) only when you need to run the app in that worktree.

## Prerequisites

1. **Flox installed**: https://flox.dev/docs/install-flox/
2. **Git worktrees support** (Git 2.5+)
3. **GitHub CLI** (for PR checkout): `brew install gh`
4. **jq** (for PR JSON parsing): `brew install jq`
5. **direnv** (recommended): `brew install direnv`

## Configuration

### Worktree Location

By default, worktrees are created in `~/.worktrees/posthog/`. You can customize this location by setting the `POSTHOG_WORKTREE_BASE` environment variable:

```bash
# In your shell profile (~/.zshrc or ~/.bashrc)
export POSTHOG_WORKTREE_BASE="/path/to/your/preferred/location"
```

For example:

```bash
export POSTHOG_WORKTREE_BASE="$HOME/code/worktrees"
# Worktrees will be created in ~/code/worktrees/<branch-name>
```

## Quick Start

### 1. One-Time Setup

In all these examples, replace `~/dev/posthog/posthog` with your local path to the PostHog repo.

```bash
# Install dependencies
brew install direnv gh jq

# Add direnv hook to your shell (~/.zshrc or ~/.bashrc)
eval "$(direnv hook zsh)"  # or bash

# Reload your shell
source ~/.zshrc  # or ~/.bashrc

# Verify setup in main repo
cd ~/dev/posthog/posthog
flox activate
# You should see Flox environment activate and uv sync run
```

### 2. Daily Workflow with `phw`

After setup, use the `phw` command for everything:

#### Create a NEW branch

```bash
# creates branch haacked/new-feature and worktree haacked/new-feature off of master
phw create haacked/new-feature
# You're now IN the worktree with Flox activated!
hogli start
# Access at http://localhost:8010

# Or specify a different base branch
phw create haacked/new-feature master
```

#### Work on EXISTING branch

```bash
phw checkout haacked/new-feature
# Creates worktree for existing branch, Flox activated!
hogli start
# Access at http://localhost:8010
```

#### Switch to EXISTING worktree

```bash
phw switch haacked/new-feature
# Switches to already created worktree, Flox activated!
hogli start
# Access at http://localhost:8010
```

#### Review a Pull Request

```bash
phw pr 12345
# Fetched PR, switched to worktree, ready to test!
hogli start
# Access at http://localhost:8010
```

## Real-World Example

```bash
# 9:00 AM - Start working on new dashboard
phw create haacked/analytics-dashboard
hogli migrations:run  # Run migrations
hogli start           # Start development
# Work on feature at http://localhost:8010

# 10:30 AM - Urgent production bug!
# Stop current PostHog instance first
# Ctrl+C to stop hogli start
phw checkout master
# Already in main worktree with Flox activated
git pull origin master
hogli start  # Start development
# Fix bug, test at http://localhost:8010

# 11:00 AM - Review teammate's PR
# Stop current instance first
phw pr 5678
# Automatically fetches PR and switches to it
hogli start
# Review at http://localhost:8010

# 2:00 PM - Back to feature work
# Stop current instance and switch back
phw switch haacked/analytics-dashboard
# You may see interactive prompt - press Enter to skip nesting, or run 'exit' first
hogli start  # Continue where you left off

# 5:00 PM - Cleanup
phw list                                # See all worktrees
phw remove pr-5678-teammate            # Done with PR review
```

## Common Workflows

### Switching Between Worktrees

Since you can only run one PostHog instance at a time, the workflow focuses on quickly switching between isolated environments:

```bash
# Create isolated worktrees for different tasks
phw create haacked/feature-analytics
phw checkout bugfix/login-issue
phw pr 1234

# Work on feature
phw switch haacked/feature-analytics
hogli start  # Work on feature

# Stop and switch to bug fix
# Ctrl+C to stop
phw switch bugfix/login-issue
hogli start  # Switch to bug fix work

# Stop and switch to PR review
# Ctrl+C to stop
phw switch pr-1234-teammate
hogli start  # Review PR
```

### Managing Your Worktrees

```bash
# See all your worktrees
phw list

# Output:
# All PostHog Worktrees:
#
# Branch                        Path                                           Location
# ------                        ----                                           --------
# haacked/improved-workflow     /Users/username/dev/posthog/posthog            other
# haacked/analytics-dashboard   /Users/username/.worktrees/posthog/haacked/... current
# main                         /Users/username/.worktrees/posthog/main        current
# pr-5678-teammate             /Users/username/.worktrees/posthog/pr-5678-... current
#
# Legend:
#   current = in current worktree base (/Users/username/.worktrees/posthog)
#   other   = in different location

# Remove when done (works regardless of location)
phw remove pr-5678-teammate
```

### Worktree Location Management

The `phw list` and `phw remove` commands work with **all** your PostHog worktrees, regardless of where they were created. This is helpful if you:

- Changed your `POSTHOG_WORKTREE_BASE` setting after creating some worktrees
- Have worktrees in multiple locations
- Want to clean up old worktrees from previous setups

**Example scenario:**

```bash
# You had worktrees in the old location
ls ~/.worktrees/posthog/
# old-feature/  pr-1234-teammate/

# You changed your worktree base
export POSTHOG_WORKTREE_BASE="$HOME/dev/worktrees"

# phw list still shows ALL worktrees
phw list
# Shows both old location worktrees AND new location worktrees

# phw remove works with any worktree location
phw remove pr-1234-teammate  # Works even though it's in old location!
```

This uses Git's native worktree tracking (`git worktree list`) rather than trying to guess paths.

## Quick Reference

### Commands

```bash
phw create <branch> [base-branch]   # Create new branch & worktree (defaults to master)
phw checkout <branch>               # Create worktree for existing branch
phw switch <branch>                 # Switch to existing worktree
phw pr <number>                     # Checkout PR in worktree
phw remove <branch>                 # Remove worktree
phw list                            # List all worktrees
```

### Workflow Benefits

- **Isolated environments**: Each worktree has its own Flox environment and Python dependencies
- **Quick switching**: Move between branches without losing work or rebuilding dependencies
- **Clean separation**: Different features, bug fixes, and PR reviews stay completely separate
- **Standard tools**: Uses familiar `hogli start` command in each worktree

## How It Works

1. **direnv + `.envrc`**: Automatically activates Flox when you enter any worktree directory
2. **Flox Environment**: Each worktree gets its own `.flox/env/manifest.toml` and Python venv
3. **UV Caching**: Flox's `uv sync` uses its own caching, so dependencies are efficiently shared
4. **Git Worktrees**: Each branch lives in its own directory with isolated Git state
5. **`phw` function**: Provides auto-cd functionality and smart tab completion
6. **Git-native Management**: `phw list` and `phw remove` use Git's authoritative worktree tracking, working with worktrees from any location

### The Magic Flow

```text
phw create branch → creates worktree → copies .envrc → cd to worktree →
direnv detects .envrc → activates Flox → runs uv sync → ready to code!
```

### Interactive Environment Switching

When you switch between worktrees while already in a Flox environment, you'll see an interactive prompt to prevent unexpected nested environments:

```text
⚠️  About to activate Flox environment in worktree while already in environment for:
   /Users/username/dev/posthog/posthog

Continue with nested activation? (y/N):
```

**Your options:**

- **Press Enter or 'n'** (recommended): Skips activation. Run `exit` first to cleanly switch environments
- **Type 'y'**: Proceeds with nested activation (you'll need multiple `exit` commands later)
- **Ctrl+C**: Cancels direnv entirely so you can run `exit` and retry

**Best practice:** When switching between worktrees, exit your current Flox environment first:

```bash
# Currently in main repo with Flox active
exit  # Leave current Flox environment
cd ~/.worktrees/posthog/my-branch  # Switch to worktree
# Flox activates cleanly without nesting prompt
```

## Tips and Tricks

### Tab Completion

The `phw` function includes smart tab completion:

- `phw create <TAB>` - Suggests "haacked/" prefix
- `phw checkout <TAB>` - Shows all available branches
- `phw remove <TAB>` - Shows removable worktrees

### Resource Management

```bash
# Clean up unused worktrees
git worktree prune

# See current worktrees
phw list
```

### Debugging

```bash
# Check Flox environment status
flox list

# See what's installed in current environment
flox search --installed

# Check current worktrees
git worktree list
```

## Troubleshooting

### direnv not activating

```bash
# Make sure direnv is allowed in the worktree
phw switch your-branch
direnv allow

# Check direnv is properly hooked into your shell
which direnv  # Should show /opt/homebrew/bin/direnv or similar
echo $DIRENV_DIR  # Should show something when in a direnv directory
```

### Flox activation fails

```bash
# Trust the environment
flox activate --trust

# Or reinstall Flox environment
rm -rf .flox
cp -r ~/dev/posthog/posthog/.flox/env .flox/
flox activate
```

### phw command not found

Make sure the Flox environment is activated:

```bash
cd ~/dev/posthog/posthog
flox activate
```

### Dependencies out of sync

```bash
# Force reinstall in Flox environment
flox activate -- uv sync --reinstall
```

### Interactive Flox prompt behavior

**Problem**: You see the interactive prompt every time you switch directories

**Solution**: This is expected behavior when switching between worktrees. Choose the best approach:

```bash
# Option 1: Skip nesting (recommended)
# Press Enter or 'n' when prompted, then:
exit  # Leave current environment
phw switch your-branch  # Switch cleanly and consistently

# Option 2: Allow nesting (if you prefer)
# Type 'y' when prompted, then remember to exit multiple times later

# Option 3: Use phw commands (avoids the prompt)
phw checkout your-branch  # Automatically handles switching
```

## Clean Up

```bash
# Remove a specific worktree
phw remove haacked/old-feature

# Clean up unused worktree references (safe to run)
git worktree prune
```

To clear old `phw`, Claude Code (including agent scratchpads), Codex, and PostHog Code worktrees in bulk, run `hogli worktrees:clean --before 7d --mode deps,build --dry-run` to preview, then drop `--dry-run`, or use `--mode full` to remove whole worktrees.
`--mode deps` removes installed dependencies such as `node_modules`, Python venvs, and Cargo `target` dirs.
`--mode build` removes build output and tool caches such as Cargo `target`, `dist`, `.next`, and `__pycache__`, but only where git ignores every file inside.
Neither removes a folder that holds a tracked file.
Every mode skips a worktree where `cargo` or `rustc` is running.
`--mode deps` and `--mode build` keep a Cargo `target` that a build used after the cutoff.
Without `--source` or `--repo`, they also offer to delete the old shared `~/.cargo/target` when `CARGO_TARGET_DIR` is not set and no build used it after the cutoff.
For a Cargo target that several projects share, run `hogli doctor:disk --area cargo-units`. It removes only the build units that no build in the last 7 days needed, directly or through its dependencies.
Every mode also removes folders of removed worktrees that hold only flox caches.
`--mode deps` and `--mode build` also act on worktrees that `git worktree list` registers outside these folders, such as ones made by hand. `--mode full` acts on those only with `--source other`, and the daily background run only on a devbox.

Flox activation also runs this once a day in the background, through `hogli watch`: `--mode deps,build` on worktrees idle for 7 days and `--mode full` on worktrees idle for 14 days.
On a devbox the ages are 3 and 7 days, because its disk is smaller and unattended agent work fills it.
It skips worktrees with uncommitted or unpushed work and keeps every branch.
Commits that landed through a squash merge do not count as unpushed: hogli matches the branch's diff against the squash commit, and asks the GitHub CLI for the merged pull request when that fails.
Set `POSTHOG_WORKTREES_AUTOCLEAN=0` to turn it off.
The output goes to `~/.cache/posthog/watch.log`.

### Background housekeeping (`hogli watch`)

Flox activation starts `hogli watch`, and one copy runs per machine.
It runs the daily worktree cleanup above, and it stops the local ClickHouse container after 30 minutes with no queries, no connected clients, and no `hogli start` stack.
On a devbox it also caps the caches once a day, or once an hour while less than 15% of the disk is free: the Docker build cache at 5 GB, unused Docker images older than 3 days, and the uv cache at 5 GB.
It also prunes the pnpm store, the Nix store, and Cargo build units no recent build needs.
A devbox pulls from its registries quickly, so a dropped cache costs a short download, not a full rebuild.
Set `POSTHOG_DEVBOX_CACHE_CAPS=0` to turn the caps off.
A test that needs ClickHouse starts the container again, which takes a few seconds, so ClickHouse runs only while something uses it.
The watcher exits when it has nothing left to watch.

At flox activation and every 20 minutes while it runs, it also keeps the main checkout current, because worktrees reuse its `node_modules` and venv only while their lockfiles match.
It fetches the default branch and fast-forwards the main checkout when it is on that branch, has no uncommitted or unpushed changes, and no process works in it.
A process in a worktree under the main checkout, such as `.claude/worktrees/`, does not count.
It stops before the first commit that changes `pnpm-lock.yaml` or `uv.lock`, so the code always matches the installed dependencies. To go past that commit, pull and run `flox activate` yourself.
It runs no git hooks and installs nothing, so nothing from the fetched commits runs without you.
A main checkout on another branch stays as it is.
Once a day it sends one anonymous event about the main checkout's state (branch is the default or not, commits behind, days since the last commit), which follows the telemetry settings of hogli.

- `hogli watch --status` shows the watcher, its jobs, and the ClickHouse state.
- `hogli watch --ensure clickhouse` starts ClickHouse by hand.
- `POSTHOG_CLICKHOUSE_IDLE_STOP_MINUTES` sets the idle window, and `0` turns the stop off.
- `POSTHOG_MAIN_CHECKOUT_REFRESH=0` turns off the main checkout refresh and its fetch. The daily event still reports the checkout's state.
- `POSTHOG_WATCH=0` turns off the whole watcher.

## Quick Setup Script

For a complete one-time setup, run:

```bash
# For zsh users (replace ~/dev/posthog/posthog with your repo path)
brew install direnv gh jq && \
echo 'eval "$(direnv hook zsh)"' >> ~/.zshrc && \
source ~/.zshrc && \
cd ~/dev/posthog/posthog && \
flox activate -- true && \
echo "✅ Setup complete! You can now use 'phw' commands."

# For bash users (replace ~/dev/posthog/posthog with your repo path)
brew install direnv gh jq && \
echo 'eval "$(direnv hook bash)"' >> ~/.bashrc && \
source ~/.bashrc && \
cd ~/dev/posthog/posthog && \
flox activate -- true && \
echo "✅ Setup complete! You can now use 'phw' commands."
```

After setup, you're ready to use commands like:

- `phw create haacked/feature` (create from master)
- `phw create haacked/feature my-branch` (create from my-branch)
- `phw checkout my-branch`
- `phw pr 12345`
