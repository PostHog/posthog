---
name: writing-review-rules
description: >
  Writes or updates the REVIEW.md of a product or package: the review rules that PostHog Review and
  local agent reviews apply to changes under that directory. Use when a team wants review rules for
  its code, when reviewers keep flagging the same problem, when PostHog Review findings on a
  directory keep getting dismissed or a thumbs-down, or before editing an existing REVIEW.md. Mines
  the review threads and reverts of merged PRs that touched the directory, keeps
  only problems that reviewers caught at least twice and that no lint, test or AGENTS.md rule
  already covers, and writes each rule with the failure it prevents and a link to a review comment
  that caught it. Not for AGENTS.md or CLAUDE.md (see /editing-agents-md).
  Trigger terms: REVIEW.md, review rules, recurring review findings, reviewer keeps catching.
---

# Writing review rules

A `REVIEW.md` holds the judgment calls that reviewers of one area make again and again, and that no lint, type or test enforces.
PostHog Review reads every `REVIEW.md` as a rule file, as it is at the PR's merge base.
GitHub Copilot code review reads `REVIEW.md` too, from the PR's head branch.
Review agents that read only `AGENTS.md`, such as Claude Code and Codex, reach the same files through its "Code review rules" section.
The root [REVIEW.md](../../../REVIEW.md) sets severity, scope, and what not to report for the whole repository.

The model is [products/workflows/REVIEW.md](../../../products/workflows/REVIEW.md): each rule comes from real review catches and links to them.

## What does not go in a REVIEW.md

- A rule that a lint, type, or test can enforce.
  Write the check instead, as the ladder in `/editing-agents-md` describes.
- A convention for the whole repository, such as team scoping or transaction order.
  It belongs in `AGENTS.md` or a guide under `.agents/`.
- How the code works.
  That is docs.
- A problem that only you think is likely.
  Every rule needs a review catch behind it.

## Steps

### 1. Fix the scope

Pick the directories whose changes the rules cover, such as `products/<name>/` plus the service or `nodejs/` code the product owns.
The `owners.yaml` files that name the team list that code, and `hogli owners:who <path>` confirms the owner of one path.
The file goes at the top of the main directory, for example `products/<name>/REVIEW.md`.
When one area needs rules that the rest does not, give that subdirectory its own file.

### 2. Collect the evidence

Use six months of history from an up-to-date, full clone.
Run each source for the same paths.

**Review threads.** [scripts/collect_review_threads.py](scripts/collect_review_threads.py) prints one JSON line per review thread on merged PRs that touched the paths: threads a person opened, and PostHog Review findings with their 👍 and 👎 counts.
Each line also has the reply count and the first reply, which usually says whether the author fixed the problem or dismissed it.

```sh
threads=$(mktemp -d)/threads.jsonl
python3 .agents/skills/writing-review-rules/scripts/collect_review_threads.py 2026-06-01 products/<name> rust/<service> > "$threads"
```

It makes one GitHub API call per PR, so a busy product with about 1,000 PRs takes a few minutes.

**Reverts.** A revert is the strongest evidence that review missed something.

```sh
git log --since=2026-06-01 --format='%h %s' -- products/<name>/ rust/<service>/ | grep -iE '^[0-9a-f]+ revert'
```

### 3. Group the evidence into problems

Read the threads, not only the counts.
Group them by the failure they prevent, not by the file they touch.

- A catch counts when the author fixed the problem or agreed in a reply, whether a person, an agent, or PostHog Review raised it.
- Keep a problem that reviewers caught at least twice, or once when a revert or incident followed.
- Keep a kind of finding that the team dismissed twice with a stated reason, or gave a 👎 on more than one PR.
  It becomes a "Do not report" entry, so the review stops posting findings the team does not act on.
- Drop a problem that the section "What does not go in a REVIEW.md" rules out.

Aim for 5 to 15 rules.
More than that means the file has started to hold docs or one-off opinions.

### 4. Write the file

Copy the shape of the Workflows file:

- A short opening that says what the file holds and how it grows: sharpen a rule when a review catches a problem it names, add a rule after the second catch of a new problem, and delete a rule once a check enforces it.
- Rules under a few `##` headings, grouped by area.
- Each rule is a bold imperative sentence that states the invariant, then one or two sentences on the failure it prevents, then one or two links to a review comment (`#discussion_r…`) or a revert PR that caught it.
- Optional `## Do not report` and severity overrides for this directory, such as "a finding about X is must-fix here".

Follow "Markdown and prose" in `.agents/code-style.md`.
This repository is public.
Link to public review comments, and keep anything from Slack, support tickets or incidents out of the text.

### 5. Check before you open the PR

- Read every linked comment again through `gh api` and confirm it states the problem its rule names.
- Grep `AGENTS.md`, `.agents/` and the directory's `AGENTS.md` for each rule, to confirm none of them already states it.
- Run `hogli format:markdown` on the file.
- Link the file from the directory's `CONTRIBUTING.md` or `README.md`, if one exists.
- Request review from the team that owns the directory.
  The rules are the team's judgment, so the team approves the wording.
