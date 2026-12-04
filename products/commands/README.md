# Commands

A command is a short request a person types to make PostHog act on something, such as starting a review of a pull request or resolving an error tracking issue.
This product turns that request into a call to the product that owns the work.
It owns the parsing, the checks and the replies, and owns no work of its own.

Three things describe every command:

- The channel it came in through, which also carries the answer back.
- The subject it acts on.
- The command itself, which names the target product's facade function to call.

A product that wants a command needs one facade function that takes a project, a user and the subject's identifiers.
It does not need to know which channels exist.

| Channel                     | How it names the subject             | Subjects it can name                 |
| --------------------------- | ------------------------------------ | ------------------------------------ |
| GitHub pull request comment | The pull request the comment sits on | Pull requests                        |
| Slack mention               | A URL in the message                 | Pull requests, error tracking issues |

In a pull request comment, the subject is the pull request:

```text
@posthog review --deep
```

In Slack, a URL names the subject:

```text
@PostHog review --deep https://github.com/PostHog/posthog/pull/123
@PostHog resolve https://us.posthog.com/project/2/error_tracking/01890a5d-ac96-774b-b3f2-3e3c8a6d2b11
```

[`COMMANDS.generated.md`](COMMANDS.generated.md) lists every command and the subjects it works on, and [`commands.generated.json`](commands.generated.json) is the same reference for tools.
Both are generated from `backend/logic/schema.py`, like the `@posthog help` reply.

## How a command runs

1. A channel reads the incoming message inside the webhook request, so it does as little work as it can there.
   It drops everything that is not a command and queues a task for the rest.
2. The task builds a `CommandRequest` (subject reference, verb, argument, who asked) and a channel object that follows `CommandChannel` in `logic/dispatcher.py`.
3. `CommandDispatcher` runs the steps every channel shares, in the order its module docstring lists:
   the channel admits the request, the command and its arguments parse, the target product names its projects, the subject allows the command, and the account has the declared access.
4. The command's handler in `logic/handlers.py` calls the target product's facade and returns the text of the reply.
5. The channel posts the reply.
   When the work finishes later, the result can follow through the channel's `follow_up` address, as [Results that come later](#results-that-come-later) describes.

Everything after step 2 sees the channel only through `CommandChannel` and the subject only through `logic/subjects.py`.

## Grammar

The command text after the mention follows one grammar in every channel:

- The command name comes first. Some commands have another name: `approve` runs `stamp`. Replies and help use the main name.
- Options come next. A flag is `--name`, such as `--deep`. An option with a value is `--name value` or `--name=value`. Names are lowercase, with no short forms.
- Option reading stops at the first word that does not start with `--`. Everything from there to the end is the command's text, kept as typed, such as the focus in `qa the signup form`. A command has at most one text field.
- A lone `--` also stops option reading, so the text can start with `--`: `qa -- --verbose flags`.
- Quotes and apostrophes are plain text. Nothing splits the text like a shell does.
- An unknown option, an option given twice, a missing value, a value that is not allowed, text for a command that takes none, or missing required text runs nothing. The reply shows the correct usage.

Each channel decides how it finds the command in a message and where the subject goes.
The channel sections below cover that.

## Channels

A channel is a class that follows `CommandChannel` in `logic/dispatcher.py`:

- `admit()` runs the channel's own checks: rollout, deduplication, rate limit and who may ask. It returns an `Admission` with the subject's projects in the rollout and the opened subject. A bare outcome refuses in silence, and an `Answer` refuses with a reply.
- `linked_users()` returns the PostHog accounts the requester may act as, the channel's first choice first.
- `reply()` posts the answer.
- `follow_up` is where a later result goes, or `None` when the work reports its result itself.

The channels live in `backend/channels/<name>/`.
`ChannelName` in `logic/commands.py` lists them, and a command can limit itself to some of them with `channels` in its declaration.

### GitHub pull request comments

People with write access to a repository comment a command on a pull request:

```text
@posthog review
@posthog review --deep
@posthog stamp
@posthog qa the signup form
@posthog loop Triage PR
@posthog help
```

The subject is always the pull request the comment sits on.

1. `backend/webhook_consumers.py` registers the `commands` consumer for `issue_comment` on the customer-facing GitHub App endpoint. The facade's `accept_issue_comment` receives it.
2. `channels/github/intake.py` reads the payload with no database and no API call, and queues `run_comment_command`. `channels/github/parsing.py` finds the command: a line that starts with `@posthog`, in a top-level paragraph as the CommonMark reference parser reads the comment.
3. `channels/github/comments.py` is the channel. Its `admit()` applies the silent checks listed in its module docstring.

Replies are public comments, so a handler checks the channel before it accepts text meant for fewer people.
A pull request comment needs no follow-up message, because the work posts its result on the pull request.

### Slack mentions

A Slack message that mentions the PostHog app names the subject by its URL, before or after the command:

```text
@PostHog review --deep https://github.com/PostHog/posthog/pull/123
@PostHog https://github.com/PostHog/posthog/pull/123 review --deep
@PostHog qa https://github.com/PostHog/posthog/pull/123 check the signup form
@PostHog resolve https://us.posthog.com/project/2/error_tracking/01890a5d-ac96-774b-b3f2-3e3c8a6d2b11
@PostHog https://us.posthog.com/project/2/error_tracking/01890a5d-ac96-774b-b3f2-3e3c8a6d2b11 assign
```

- Only a message that opens with the app's mention and reads exactly as a command runs one. Free text, such as "can you review this deeply", and a mistyped option go to the Slack app's agent. With the command first, every word before the URL must be an option, so a valued option takes the `--name=value` form there.
- The Slack app checks `posthog.slack.app_mentions` first (`may_handle_app_mention`, with no queries), so most mentions never reach this product. It hands the rest to `dispatch_app_mention` inside its webhook, as plain text, where the handler registered by `backend/receivers.py` delegates to `accept_slack_mention`. `channels/slack/` reads it and queues `run_slack_command`. Unlike a comment, a mention resolves its subject in the webhook, such as the GitHub installation for a pull request URL, because a mention that is not a command must go back to the agent.
- The `slack-commands` flag decides the rollout per organization, once, inside the Slack webhook. Outside it, the message goes to the agent.
- Every command that ran gets an answer in the thread, refusals included, because the message no longer reaches the agent.
- When the work a command started ends, its result follows in the same thread: the review's findings count, Stamphog's outcome, or the end of the QA run.

### Adding a channel

1. Add a directory under `backend/channels/` that reads the incoming message into a `CommandRequest`, and a facade function in `backend/facade/api.py` for the code that receives the message. That code runs inside the webhook request, so keep database and API calls out of it unless the channel must decide there whether the message is a command.
2. Write a class that follows `CommandChannel`. Decide in `admit()` who may ask, how a request is deduplicated and rate limited with `logic/admission.py`, and which refusals get an answer. Decide in `linked_users()` which PostHog accounts the requester is.
3. Add a task in `backend/tasks/tasks.py` that builds the channel and runs `CommandDispatcher(channel).dispatch()`.
4. Add the name to `ChannelName` and `CHANNEL_NAMES` in `logic/commands.py`. Every command accepts a new channel by default, so check each declaration's `channels` and the handlers in `logic/handlers.py` that branch on `context.request.channel`.
5. If the channel wants results that finish later, give it a `follow_up` address and teach `deliver_follow_up` to post to it.
6. Add its rules to the [trust model](#trust-model).

## Subjects

The subject is the thing a command acts on.
A channel names it with a reference type from `logic/commands.py`, such as `PullRequestRef`.
`logic/subjects.py` owns everything that depends on the kind of subject:

- The candidate projects a command may run in, before the rollout. For a pull request, the projects whose GitHub integration uses the installation. For an error tracking issue, the project in its URL.
- The rollout key, so a rollout targets organizations, not people.
- How to reach the subject, such as a GitHub client for a pull request.
- The facts a handler gets, and the refusals before it runs, such as a closed pull request or a fork.
- How the reference travels as a task argument.

Each command declares the kinds it accepts in `subject_kinds`, and dispatch answers when a request names another kind.

A channel can only name the subjects it can see.
A pull request comment names its own pull request, so a new kind of subject is reachable only from Slack until another channel learns to name it.

### Error tracking issues

The URL names the issue by id, or by fingerprint as error tracking's Slack alerts link it, and the fingerprint resolves to whichever issue owns it now.
The project is the one in the URL, and only a URL of this instance counts, because project ids repeat across regions.
A reply never repeats the issue's name, because the name comes from captured exception text that people outside the organization can write.

### Adding a kind of subject

1. Add its reference and facts types to `logic/commands.py`, and the kind to `SubjectKind` and `SUBJECT_NAMES`.
2. In `logic/subjects.py`, add a class that follows `Subject`, and a case in `candidate_team_ids`, `rollout_key`, `open_subject`, `subject_payload` and `subject_from_payload`.
3. Teach the channels that can name it to read it. For Slack, add a URL pattern in `channels/slack/parsing.py` and check it in `may_hold_command` too, or the mention never reaches this product.
4. Add the kind to `subject_kinds` of the commands that accept it.
5. Add what is special about the subject to the [trust model](#trust-model) and [prompt injection](#prompt-injection) sections.

## Adding a command

1. Declare the command in `logic/schema.py`: an args dataclass built with `flag()`, `option()` and `text()`, and a `CommandDeclaration` in `COMMAND_DECLARATIONS`.
2. Set the declaration's fields:
   - `subject_kinds`: the kinds of subject the command acts on. The default is pull requests only.
   - `access`: when the target product has a resource in PostHog access control, at the level its own API asks for the same action.
   - `channels`: to limit where the command runs. A command that needs the requester's GitHub write access lists only `github`.
   - For pull requests, `pull_request_states` and `allows_forks`. Leave `allows_forks` off unless the command reads nothing from the pull request head.
   - `accepts_app_authored`: to let a GitHub App post the command for a person. Leave it off when the command's main argument is free text. A `text()` field is not trusted from an app unless it sets `trusted_from_app=True`, and a `flag()` or `option()` that reaches other people or ships code sets `trusted_from_app=False`.
3. Write a handler in `logic/handlers.py` that takes the args dataclass and calls the target product's facade, then bind the two in `logic/registry.py`.
4. Run `hogli build:projections` and commit the regenerated command reference.

## Results that come later

The first answer says that the work started.
A channel that wants the result later gives an address (`follow_up` on the channel), and the handler saves it with `logic/follow_ups.py` before the work ends.
The products report the end without importing this product: Stamphog and PostHog Review call the callbacks registered in their `facade/finished_review_hooks.py`, and a QA run's terminal save fires the task run signal.
`receivers.py` registers all three at app start, builds the message in `logic/results.py`, and queues it.
A follow-up record lives in the cache for a day, so a lost record loses only the follow-up message.

## Trust model

A command runs as one of the requester's own PostHog accounts, in a project that account is a member of.
So a command can only do what the requester could already do in PostHog, and a channel gives nobody access they did not have.

### In every channel

- **Which project.** The subject names the candidate projects, and only those in the rollout count. For an environment, the account must also be a member of its parent project. An organization that enforces verified email domains gives no project to an account whose email is outside them, as the product APIs do. The command's product can narrow the projects further: `review` runs only in the project that owns the repository in PostHog Review.
- **Which account.** A requester can have several linked PostHog accounts. The command picks the project first, and the first linked account, in the channel's order, that is a member of it acts there.
- **Which product gates.** A command applies the gates the target product's own API applies. `loop` needs Loops access, and `qa` needs PostHog Code access for the organization and PostHog Code credits left.
- **One run per request.** The channel claims the message before anything runs. If the claim cannot be written, the command does not run, so a redelivery cannot start a second paid run.
- **Cost.** Each requester has a rate limit, checked before any outside call.

### GitHub pull request comments

- **Who is asking.** The webhook's `author_association` filters out outside contributors before a task is queued. The task then asks GitHub for the commenter's permission on the repository and requires write access, for the commenter's numeric account id, so a login that changed hands does not count.
- **Which accounts.** The match is on GitHub's numeric user id, never on the login, and only through identities GitHub confirmed to PostHog: a connected GitHub account or GitHub login. When two linked accounts are members of the project, the one linked most recently acts.
- **Which projects.** Only projects whose GitHub integration uses the installation the comment came from, in the `github-commands` rollout.
- **What the person typed.** Only a new comment counts, so an edit cannot turn a reviewed comment into a command. Comments by bots never run a command, and that covers PostHog's own replies.
- **What an app posted.** A GitHub App, such as a coding agent, can post a comment with a person's token. The person is the requester, and every check above runs on them.
  - The whole comment, trimmed, must be the one command line. Anything else from an app, such as a summary that mentions a command, counts as no command and gets no reply.
  - The comment runs only a command whose declaration sets `accepts_app_authored`, and only with arguments marked `trusted_from_app`. Free text is not trusted from an app by default, because the app could pass its own words to another agent or to Slack as the person's instruction. `--allow-broadcast` and `--enqueue` are not trusted either, because they reach Slack and the merge queue.
  - A refusal gets a reply that says to type the command or use the PostHog MCP, so an agent does not read silence as success.
  - A comment posted through the PostHog GitHub App or the Stamphog App never runs and gets no reply, so PostHog's own agents cannot start more PostHog work. The channel matches the app's slug. When `GITHUB_APP_SLUG` is not set, every app counts as PostHog's.
- **One run per comment.** Ingress dedups the delivery, and the channel claims the comment id. When GitHub cannot answer the permission lookup, the channel releases the claim, because nothing ran.
- **Silence.** Every refusal before the shared steps is silent, a rate limit included: no reaction and no reply.

### Slack mentions

- **Who is asking.** There is no GitHub permission check. The command runs as a PostHog account that is a member of the project, like the review trigger in the PostHog API and MCP.
- **Which accounts.** The accounts the Slack app resolves for the person, the ones its agent acts as: first their linked PostHog account, else the member of a connected organization with their Slack email, then every other account linked to their Slack user.
- **Which projects.** Only projects of organizations that connected that Slack workspace, the same scope the agent has. In a shared channel that has not approved PostHog, the message goes to the agent, whose approval gate applies.
- **Refusals answer.** A rate limit or a failed claim gets an answer in the thread, because the message skipped the agent. A duplicate stays silent, because the first run answers.

## Prompt injection

Several commands start an agent, and a subject holds text other people wrote: a pull request's title, body and comments, or an error tracking issue's exception text.
The defenses do not depend on an agent ignoring instructions.

### In every channel

- The command's argument is the requester's own words, cleaned of control and invisible characters and capped in length. It is treated as their instruction, because the run uses their access.
- Handlers pass identifiers, never text from the subject. The target product reads that content itself and treats it as untrusted.
- Replies are built from fixed text and values PostHog or GitHub produced. A reply never repeats what the request said, so nobody can make the bot post their text.
- A loop fires only for its owner, because a loop runs with its owner's credentials and its payload becomes part of its prompt.

### Pull request comments

- The parser reads only lines that start with the mention, and only in top-level paragraphs as the CommonMark reference parser reads them.
  Text that GitHub shows as a quote, code, a list item, a table or an HTML block never counts, and neither do inline code, images, inline HTML with the text after it, or a paragraph with a table row, so text that shows or repeats a command does not run it.
  A comment longer than 10,000 characters is ignored, because a command comment is short.
- People without write access get no reply, so the bot is no oracle and no amplifier for them.
- A comment a GitHub App posted carries no free text into a command, because the app, not the person, wrote it. The [trust model](#trust-model) says what such a comment may run.

### Pull requests as subjects

- A command runs only when the pull request's branch name is a plain identifier: letters, digits, `.`, `_`, `/` and `-`. Even then, the name never goes into a prompt or a loop payload. Only the head commit SHA does, and the QA task gets the branch as checkout data.
- Fork pull requests are refused by every command that runs or reviews code.
  `recreate` accepts them, because it copies only the approved commit into a new pull request in the repository, where CI runs it.
  It refuses a commit that changes CI configuration, scripts or install inputs, such as workflows, `bin/` scripts, lockfiles, package manifests, test configuration or Dockerfiles, because the new branch runs CI with secrets before anyone approves it.
  That list is defence in depth: CI also runs the source the commit changes, so the approval of that exact commit is the control that matters.
  It runs only from a pull request comment, because a Slack command has no GitHub write-access check.
- The QA task gets the head commit seen at request time, and is told to stop if the branch moved since.

## Not built yet

- `@posthog fix`: a PostHog Code task that pushes to the pull request branch. It needs Tasks to support committing to an existing pull request head.
- Commands in pull request review threads (`pull_request_review_comment`), which the GitHub App is not subscribed to yet.
- Commands in comments on GitHub issues.
