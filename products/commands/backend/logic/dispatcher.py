"""Decides whether a command runs, then runs it. Every channel shares this path.

Every command passes the same steps, in this order, before its handler runs:

1. The channel admits the request: its rollout, deduplication, rate limit and its own check of who
   may ask. A refusal here gets no answer, so the bot gives outsiders nothing to probe and no way
   to make it post, unless the channel answers it: a Slack command that skipped the agent must
   not leave the person waiting. Everyone past it gets a reply that says what happened.
2. The request holds exactly one command, the command exists, and its arguments match its grammar.
   A request a GitHub App posted for the requester runs only a command that accepts that, with
   no argument the app may not pass.
3. The command's product names the projects it acts in, out of the rolled-out candidates: for
   ``review``, the project that owns the repository in PostHog Review. Membership and access are
   checked only there, and the requester's linked accounts must include a member of one of them.
   With several linked accounts, the member the channel lists first acts.
4. The command accepts the kind of subject, and the subject allows the command: for a pull request,
   it is open, and the command allows forks if the head is a fork.
5. The account has the access the command declares on the project, in PostHog access control.
"""

from typing import Any, Protocol

import structlog
from prometheus_client import Counter

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubRateLimitError
from posthog.exceptions_capture import capture_exception
from posthog.github.requesters import Requester, members_with_resource_access, resolve_requester
from posthog.models.user import User

from .commands import (
    CHANNEL_NAMES,
    SUBJECT_NAMES,
    Answer,
    CommandContext,
    CommandRequest,
    DispatchOutcome,
    FollowUpAddress,
)
from .registry import COMMANDS, CommandSpec, Invocation, help_text
from .schema import HELP_VERB, MENTION, ArgumentError, argument_refused_from_app, resolve_verb, usage
from .subjects import Subject

logger = structlog.get_logger(__name__)

COMMANDS_TOTAL = Counter(
    "posthog_commands_total",
    "Commands, by channel, command and what dispatch did with them",
    labelnames=["channel", "verb", "outcome"],
)


@frozen
class Admission:
    """A request the channel let through, with what the shared steps need from it."""

    # The subject's projects in the channel's rollout, in the subject's order. A command runs only
    # in one of them.
    team_ids: tuple[int, ...]
    subject: Subject


class CommandChannel(Protocol):
    """Where a command came from, and where its answer goes."""

    name: str
    request: CommandRequest
    unlinked_message: str
    # Where the result of work that finishes later goes. None when the work reports it itself.
    follow_up: FollowUpAddress | None

    def admit(self) -> Admission | Answer | DispatchOutcome:
        """The channel's own checks. A bare outcome refuses in silence, and an ``Answer`` refuses
        with a reply."""
        ...

    def linked_users(self) -> list[User]:
        """The active PostHog users the requester may act as, the channel's first choice first."""
        ...

    def reply(self, message: str) -> None: ...


class CommandDispatcher:
    def __init__(self, channel: CommandChannel) -> None:
        self._channel = channel

    def dispatch(self) -> DispatchOutcome:
        request = self._channel.request
        verb = resolve_verb(request.verb)
        spec = COMMANDS.get(verb) if verb is not None else None
        outcome = self._dispatch(spec)
        # Unknown verbs share one label value, so a request cannot mint a metric series. Aliases
        # count under their canonical verb.
        verb_label = spec.declaration.verb if spec else (HELP_VERB if request.verb == HELP_VERB else "unknown")
        COMMANDS_TOTAL.labels(channel=self._channel.name, verb=verb_label, outcome=outcome).inc()
        logger.info(
            "command_dispatched",
            channel=self._channel.name,
            verb=verb_label,
            outcome=outcome,
            subject_kind=request.subject.kind,
            subject=request.subject.describe(),
        )
        return outcome

    def _dispatch(self, spec: CommandSpec[Any] | None) -> DispatchOutcome:
        admission = self._channel.admit()
        if isinstance(admission, Answer):
            self._channel.reply(admission.message)
            return admission.outcome
        if not isinstance(admission, Admission):
            return admission

        command = self._runnable_command(spec)
        if isinstance(command, Answer):
            self._channel.reply(command.message)
            return command.outcome

        return self._run(command, admission)

    def _runnable_command(self, spec: CommandSpec[Any] | None) -> Invocation[Any] | Answer:
        """The command to run, or the answer to a request that needs no PostHog account: help, and
        requests with no runnable command."""
        request = self._channel.request
        if request.ambiguous:
            return Answer(outcome="ambiguous", message="Send one command at a time, so it is clear which one to run.")
        if request.verb == HELP_VERB:
            return Answer(outcome="help", message=help_text(request.subject))
        if spec is None:
            return Answer(
                outcome="unknown_command", message="I don't know that command.\n\n" + help_text(request.subject)
            )
        if self._channel.name not in spec.declaration.channels:
            only = " or ".join(CHANNEL_NAMES[channel] for channel in spec.declaration.channels)
            return Answer(outcome="wrong_channel", message=f"`{spec.declaration.verb}` only runs from {only}.")
        if request.subject.kind not in spec.declaration.subject_kinds:
            return Answer(
                outcome="wrong_subject",
                message=f"`{spec.declaration.verb}` doesn't run on {SUBJECT_NAMES[request.subject.kind]}.",
            )
        if request.posted_by_app and not spec.declaration.accepts_app_authored:
            return Answer(
                outcome="app_not_accepted",
                message=(
                    f"`{MENTION} {spec.declaration.verb}` can't be run by a GitHub App on someone's behalf. "
                    "Type it yourself or use the PostHog MCP."
                ),
            )
        invocation = spec.parse(request.argument)
        if isinstance(invocation, ArgumentError):
            return Answer(outcome="invalid_arguments", message=f"{invocation.reason} Use `{usage(spec.declaration)}`.")
        if request.posted_by_app:
            refused = argument_refused_from_app(spec.declaration, invocation.args)
            if refused is not None:
                return Answer(
                    outcome="app_argument_refused",
                    message=(
                        f"A GitHub App can't pass `{refused}` on someone's behalf. "
                        "Type the command yourself or use the PostHog MCP."
                    ),
                )
        return invocation

    def _command_context(self, spec: CommandSpec[Any], admission: Admission) -> CommandContext | Answer:
        request = self._channel.request
        declaration = spec.declaration
        team_ids = admission.team_ids
        not_member_message = admission.subject.not_member_message
        # The command's product names the projects it acts in first, so membership and access are
        # checked only there.
        if spec.target is not None:
            target = spec.target(request.subject, team_ids)
            if isinstance(target, Answer):
                return target
            team_ids, not_member_message = target.team_ids, target.not_member_message
        users = self._channel.linked_users()
        requester = resolve_requester(users, team_ids, call_site="command")
        if not isinstance(requester, Requester):
            if requester.reason == "refused":
                return Answer(outcome="account_refused", message="I can't run commands for your PostHog account.")
            return Answer(outcome="unlinked", message=self._channel.unlinked_message)
        members = requester.members
        if not members:
            return Answer(outcome="no_project", message=not_member_message)

        subject = admission.subject.facts(declaration)
        if isinstance(subject, Answer):
            return subject

        access = declaration.access
        if access is not None:
            members = members_with_resource_access(members, users, resource=access.resource, level=access.level)
            if not members:
                return Answer(
                    outcome="access_denied",
                    message=f"You need {access.level} access to {access.resource} in PostHog to use `{declaration.verb}`.",
                )
        return CommandContext(request=request, subject=subject, members=members, follow_up=self._channel.follow_up)

    def _run(self, command: Invocation[Any], admission: Admission) -> DispatchOutcome:
        """Builds the context and runs the handler. A failure in either answers the requester."""
        verb = command.spec.declaration.verb
        try:
            context = self._command_context(command.spec, admission)
            if isinstance(context, Answer):
                self._channel.reply(context.message)
                return context.outcome
            outcome = command.run(context)
        except GitHubRateLimitError:
            self._channel.reply("GitHub is limiting how fast PostHog can work right now. Try again in a few minutes.")
            return "failed"
        except Exception as error:
            capture_exception(error)
            logger.exception("command_failed", channel=self._channel.name, verb=verb)
            self._channel.reply(f"Something went wrong while running `{verb}`. Try again in a few minutes.")
            return "failed"
        self._channel.reply(outcome.message)
        return "accepted" if outcome.accepted else "refused"
