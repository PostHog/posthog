# Push notifications

Code: `src/features/notifications/`, `src/api/pushTokens.ts`. The root layout installs both hooks.

## Token lifecycle

| When                                            | What happens                                                                                                                                                                                                    |
| ----------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| App start                                       | `configureNotifications()` sets the foreground handler (banner and list, no sound, no badge) and creates the Android channel `default`.                                                                         |
| After sign in                                   | `usePushRegistration()` asks for permission once (`prompted` is persisted), gets the Expo push token with the EAS project id, and `POST /api/users/@me/push_tokens/` `{ token, platform: 'ios' \| 'android' }`. |
| Every later launch                              | Registers again without asking. The server upserts on (user, token), so this only refreshes `last_seen_at`.                                                                                                     |
| OS rotates the token                            | `addPushTokenListener` unregisters the old token before registering the new one. A failed delete keeps the old token for retry.                                                                                 |
| App returns to the foreground                   | Rereads the permission and retries registration after an error, a missing token or a session change.                                                                                                            |
| Settings, "Enable notifications" or "Try again" | Asks when the system allows it, retries a failed registration, or opens system settings when permission is blocked.                                                                                             |
| Sign out of the active account                  | Waits for in-flight registration, then sends `POST /api/users/@me/push_tokens/unregister/` `{ token }` before changing credentials. A failed delete keeps the session and offers a retry.                       |
| Account switch                                  | The leaving account owes the removal of its registration (see [Accounts](#accounts)). On another host the switch sends the unregister with that account's own token and waits at most 2.5 seconds for it.       |
| A switch that fails after that step             | The account that stays active registers again at once (`addSwitchRollbackTask()`), which also settles its own owed removal.                                                                                     |
| The next account registers                      | Its registration also settles what earlier accounts owe for the same token on the same host, because the server deleted their rows. The account's own earlier removal is settled too.                           |
| Every sync, and a return to the app             | Retries each owed removal of an inactive account with the token in that account's own slot, on the host in that slot.                                                                                           |
| Signing out of another account                  | Refreshes that account's token if it expired, then sends what the account owes before its refresh token is revoked and its slot is deleted. A failed removal keeps the account and offers a retry.              |

The server keeps at most 20 tokens per user and evicts the oldest. Both endpoints need `user:write`.
A successful registration assigns the token to the current user and removes other users' registrations of that token on the same instance. Concurrent registrations of the same token are serialized, including when no row exists yet.

An expired session cannot authenticate an unregister request. Until the device successfully registers again on that instance, its previous registration can still receive pushes. Registration on another region or self-hosted instance cannot remove registrations on the old host. Explicit sign-out therefore still requires push cleanup before credentials are discarded. Messages already queued for delivery can also arrive after cleanup.

The app saves a newly issued token before its registration POST, because a lost response does not prove the server rejected it. Registration and unregistration requests have bounded deadlines. A failed storage read lets the launch gate settle with default push state.

Fetching the Expo push token has a 15-second deadline. If the device or Expo does not respond, Settings stops spinning and shows an error with **Try again**. A late response cannot overwrite a later retry. Sign-out can continue once the token request times out.

Push is unavailable, and the app skips it without errors, on the web, in simulators and emulators, and in Expo Go.
Settings shows which one applies.

## Accounts

Notifications follow the active account. Only the active account is registered for push on this device, and Settings says which account that is.

A switch makes the leaving account owe the removal of its registration. `owed` in `pushStore.ts` records the account key, its host and the push token, never a credential.
The record is saved before any request, so a crash or a lost response leaves it owed.

- **Another host.** The switch task (`releaseRegistration()`) sends the unregister on the leaving account's host with its own token. A failure or a timeout never fails or holds the switch longer than 2.5 seconds.
- **The same host.** The switch sends nothing. The next account's registration of the same token deletes the leaving account's row on the server, which settles the record. A request at the switch would only slow it down.
- **A failed switch.** When the switch fails after this step, the account stays active and registers again at once, through the switch-rollback task.

A record stays until one of these happens:

- the host confirms the removal;
- a registration of the same token on the same host succeeds;
- the account becomes active again and registers;
- the account leaves the device: a sign out of it, or an expiry (`addAccountRemovedTask()`). An account marked `needsSignIn` has no credentials left, so its record is dropped too.

A retry reads the inactive account's slot with `readAccountSession()` and sends that slot's access token to that slot's host.
It never uses the active session. When that access token is within a minute of its expiry, the retry first refreshes it with `refreshInactiveAccount()`, which runs as a session transition, because a refresh outside one could race a switch that refreshes the same slot, and a reused refresh token revokes the whole token family. A refused refresh marks the account `needsSignIn`, as a switch to it would.
The retries for different hosts run at the same time, so hosts that do not answer hold the push queue for one request deadline.

Signing out of an inactive account runs `addInactiveSignOutTask()` first, so its owed removal goes while its slot still holds its tokens. The sign out refreshes an expired access token first, inside the session transition, so no switch can refresh the same slot at the same time. A removal still owed afterwards fails the sign out and keeps the account, its credentials and the record, as a failed unregister does for the active account. "Sign out of all accounts" settles every inactive account before it signs out of the active one, so a failure leaves all of them signed in.

What remains open needs server changes:

- Two accounts on one host cannot both receive pushes on one device, because a registration deletes every other user's row for the token.
- A push names no account. A stale push of an earlier account opens in the active account, where the server refuses its data.
- An all-accounts mode needs the server to keep one device token for several users and to name the recipient in the payload.

## Credentials

The app sends no push itself. The server posts to the Expo push service, which delivers through APNs on iOS and FCM on Android.
EAS keeps the delivery credentials, and the Android build also needs the Firebase app config.
Someone with access to the Apple Developer team, the Firebase project and the `posthog` Expo organization does each step once.

| Variant              | iOS bundle id                     | Android package              |
| -------------------- | --------------------------------- | ---------------------------- |
| Store (`production`) | `com.posthog.code.mobile`         | `com.posthog.mobile`         |
| `preview`            | `com.posthog.code.mobile.preview` | `com.posthog.mobile.preview` |
| `development`        | `com.posthog.code.mobile.dev`     | `com.posthog.mobile.dev`     |

**iOS: APNs key.**

1. In the Apple Developer account, create an APNs authentication key (`.p8`), or reuse the team's existing one. One key serves every bundle id in the team.
2. Run `eas credentials`, choose iOS and each build profile, then Push Notifications, and add or select that key.
   EAS stores the key per bundle id, so repeat it for the preview and development bundle ids.

**Android: Firebase.**

1. In a Firebase project, add an Android app for each package in the table that should get pushes.
   Download `google-services.json`. One file lists every Android app in the project.
2. Upload that file to each EAS environment as a file variable. The Android build reads its path from `GOOGLE_SERVICES_JSON` (see `app.config.ts`):

   ```sh
   eas env:create --environment production --name GOOGLE_SERVICES_JSON --type file --value ./google-services.json --visibility sensitive
   eas env:create --environment preview --name GOOGLE_SERVICES_JSON --type file --value ./google-services.json --visibility sensitive
   eas env:create --environment development --name GOOGLE_SERVICES_JSON --type file --value ./google-services.json --visibility sensitive
   ```

3. In the Firebase console, open Project settings, Service accounts, and generate a private key (a JSON file).
   Run `eas credentials`, choose Android and each package, then Google Service Account, and upload the key for push notifications (FCM V1).
4. For a local Android build, copy the file to `products/mobile/google-services.json`. git and `.easignore` both ignore it.

Without `google-services.json` the Android build still succeeds, but the app gets no push token and Settings shows "Couldn't turn on".

## Payloads

Server pushes are sent by `posthog/tasks/push_notifications.send_user_push` through the Expo push API.
All server pushes respect the account's push notification preferences. Ordinary chat and task pushes do not require a feature flag. Report pushes also require the existing `posthog-code-mobile-push` feature flag. **Settings → Notification settings** separates device permission from account-wide preferences. Account preferences apply across projects and devices; they do not change email or Slack settings.

Settings saves booleans in `users/@me/` `notification_settings`, all enabled by default:

| Feature | Keys                                                                             | Controls                                                           |
| ------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| All     | `mobile_push_enabled`                                                            | All mobile alerts, including snooze reminders                      |
| Reports | `mobile_push_reports_enabled`                                                    | New reports                                                        |
| Reports | `mobile_push_report_updates_enabled`                                             | All report work updates, gating the report activity switches below |
| Reports | `mobile_push_report_attention_enabled`, `mobile_push_report_completions_enabled` | Questions/problems and finished work                               |
| Reports | `mobile_push_report_pr_ready_enabled`, `mobile_push_report_pr_outcomes_enabled`  | PRs ready to review and PRs merged or closed                       |
| Reports | `mobile_push_snooze_enabled`                                                     | Snooze reminders                                                   |
| Chat    | `mobile_push_chat_enabled`                                                       | All chat alerts, gating the chat activity switches below           |
| Chat    | `mobile_push_chat_attention_enabled`, `mobile_push_chat_completions_enabled`     | Questions/problems and agent replies/completed tasks               |
| Chat    | `mobile_push_chat_mentions_enabled`, `mobile_push_chat_replies_enabled`          | Mentions/assignments and ordinary teammate replies                 |
| Chat    | `mobile_push_chat_pr_outcomes_enabled`                                           | Chat PRs merged or closed                                          |
| Loops   | `mobile_push_loops_enabled`                                                      | Loop alerts; each loop also has its own delivery configuration     |

Settings groups controls by **Reports** and **Chat**. The same activity can be enabled independently for reports and chat. Snooze reminders belong to Reports. Loop alerts are configured in each loop's settings. Turning off Chat notifications does not turn off loop alerts.

Existing `mobile_push_tasks_enabled` opt-outs initialize both Chat and Loops to off. Older clients can still write that key to change both features together; an explicitly supplied feature key wins when both appear in one PATCH. The new app writes only the individual feature key. Existing report-update opt-outs still gate all report work alerts. The server checks preferences again before delivery, so disabling a feature or activity stops queued pushes too.

Cancellations do not notify the user who canceled the run. When completed report work already has a new, open PR awaiting review, eligible reviewers receive the PR-ready alert instead of a second completion alert. Reviewers who disabled PR-ready alerts can still receive the completion alert. A PR attached after the completion alert was sent can still generate a separate alert.

Chat and task notifications are eligible for work started in the mobile app, or work you actively continue there. Sending a message, starting or resuming a run, or answering an agent question from mobile enables updates for your account on that task, including chats originally started on the web or Slack. Merely opening a chat, reading its history, or watching its stream does not enable updates. Configuration changes and canceling a run also do not enroll the task.

Continuing a chat on mobile transfers its agent-update notifications to mobile for that user: automated run/chat @mentions, stream recipient targeting, and lifecycle/PR notifications stop targeting the enrolled user on Slack. Artifact and comment DMs remain unchanged because mobile does not yet offer the corresponding comment reader and deep links. Shared Slack thread content and notifications for other participants remain. Slack may still send its own subscribed-thread alerts for shared replies; PostHog cannot turn off those user-managed Slack subscriptions. Web activity, history, and unread state remain available. Report notifications are independent of where their associated work started: new reports and meaningful report updates have separate controls.

**Inbox** (`products/signals/backend/inbox_push_notifications.py`):

```json
{ "type": "report", "report_id": "<uuid>", "project_id": 2, "notificationKind": "report_visible" }
```

`notificationKind` is `report_visible` (a new report for its suggested reviewers), `pull_request_ready`, or `report_completed`, `report_failed`, `report_cancelled`, `report_awaiting`, `report_turn_completed`, `report_pr_merged`, and `report_pr_closed` (with `taskRunId`). Report updates cover meaningful milestones of implementation or research work: needs input, a finished turn, completion, failure, cancellation, or a pull request being merged or closed. They use report links and the report updates preference even when the work began outside mobile. `pull_request_ready` includes `pullRequestId` to deduplicate a single PR without hiding other PRs on the report. A report discussion remains a chat and follows the chat and task updates preference.

**Tasks** (`products/tasks/backend/push_dispatcher.py`):

```json
{ "type": "task", "taskId": "<uuid>", "taskRunId": "<uuid>", "projectId": 2, "notificationKind": "awaiting" }
```

The server records the `X-PostHog-Client-Platform: mobile` creation header on the task; subsequent runs do not change its origin. Active continuation from mobile records a separate user-specific notification enrollment rather than rewriting that origin. Tasks created before the server stored the creation marker stay silent until actively continued in mobile; history alone cannot reliably establish mobile origin, and there is no backfill.

Kinds: `completed`, `failed`, `cancelled`, `awaiting`, `turn_completed`, `thread_message` (with `messageId` and a recipient-specific `isMention`, no run), `handoff` (no run), `pr_merged`, and `pr_closed` (with `pullRequestUrl`).
`projectId` is the task's team id. Pushes from servers that predate it have no project id.

**Pull request outcomes** come from verified PR close events through `notify_task_pull_request_outcome()`. Ordinary task pushes use title `PostHog` and body `"{task title}" pull request was merged` or `"{task title}" pull request was closed`, with `Untitled task` as the blank-title fallback. Report work uses title `Report update`, the same suffix with the report title (`Untitled report` fallback), and the report updates preference. Both carry `pullRequestUrl` as the stable PR identity. A durable per-recipient, task, PR, and outcome claim prevents retry duplicates independently of Slack announcement history.

**Snooze reminders** are local notifications. The report is snoozed immediately; scheduling its optional reminder checks the current account preferences in the background; if they cannot be fetched, the report is still snoozed but no reminder is scheduled. Turning off reminders or the master switch cancels the active account's pending snooze reminders on this device without unsnoozing reports. Reminders of the other accounts on the phone stay. Other devices apply that change the next time the app opens or returns to the foreground. Enabling reminders applies to future snoozes, not previously canceled reminders. They use the inbox shape with `notificationKind: 'snooze_reminder'`, so the same routing opens the report.
The data carries no account. The snooze store records the account that scheduled each reminder under its notification identifier (`reminderOwners`), because the Android tap store keeps only the routing fields and the snooze entry is pruned once its time passes. The record stays 30 days after the reminder time, and a removed account's records keep no account key.

## Routing

`useNotificationRouting()` handles taps that start the app (`getLastNotificationResponse`) and taps while it runs (`addNotificationResponseReceivedListener`).
It waits until the navigator is mounted and the session has loaded, and handles each notification id once.
A signed-out tap waits for sign-in. On Android, the most recent push or snooze reminder tap survives
process death and opens once routing is ready. On iOS, Expo keeps the response in memory. If the
process dies before sign-in finishes, reopen the target from the inbox or chats.
The pure resolver is `resolveNotificationRoute()` in `notificationRouting.ts`.

On Android, Firebase and Expo open a private activity alias when the user taps a notification.
The native handoff records the tap before Expo SDK 57's startup delegate can drop it.
Both push and local reminder taps replace the same pending destination, so tapping a reminder
after a push opens the reminder even if Expo later replays the earlier response.
The store keeps only the notification identifier and routing fields. It clears the destination
when JavaScript acknowledges that identifier. It also remembers the original launch identifier
so restoring the task from Recents does not replay it.
This workaround requires a new Android build.
Recheck the workaround when upgrading Expo ([upstream issue](https://github.com/expo/expo/issues/49254)).

Chat taps reuse the single chat screen. If the target task is already open in the same account
and project, the tap leaves its session and draft intact. Otherwise it replaces the open chat
with the target conversation. The comparison uses the live session's task, so it also works for
chats started in the composer and after the person taps New chat. Close returns to the screen
underneath without stepping through older chats.

| Payload                                                  | Route                                                                                                                                                                                                                                                        |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `type: 'report'`, project is current or absent           | `/report/{report_id}`                                                                                                                                                                                                                                        |
| `type: 'report'`, another project the user has           | switch project, then `/report/{report_id}`                                                                                                                                                                                                                   |
| `type: 'report'`, a project the user does not have       | `/inbox`                                                                                                                                                                                                                                                     |
| `type: 'task'` with `taskId` and `projectId`             | Validate access with `GET /api/projects/{projectId}/tasks/{taskId}/`, switch project if needed, then `/chat?taskId={taskId}`, including report discussions. Missing tasks or inaccessible projects go to `/inbox`.                                           |
| Legacy `taskId` with `projectId`, without `type: 'task'` | `GET /api/projects/{projectId}/tasks/{taskId}/` only, or `/inbox` when the user does not have that project. `signal_report` set: switch project if needed, then `/report/{signal_report}`. Otherwise switch project if needed, then `/chat?taskId={taskId}`. |
| `taskId` without `projectId`                             | The same lookup in the current project, then the others (at most 8 lookups).                                                                                                                                                                                 |
| anything else                                            | nothing                                                                                                                                                                                                                                                      |

A tap turns demo mode off, because a push is about live data.

A remote push names no account, so it opens in the active account. A stale push of an earlier account fails closed there: the task lookup gets a 404 and the tap opens the inbox, and a report opens the report screen's load error, because the server refuses a report the active user cannot read. This holds when project ids collide across hosts. Routing never probes other accounts.

A snooze reminder opens in the account that scheduled it:

- its account is active: the report opens as for a push;
- another account on the device that can sign in: `switchAccount(key, { projectId, from: 'push' })`, then the report opens once that account's screens mount;
- its account needs a new sign-in, left the device, or the switch fails: the active account's inbox, and nothing of the other account loads;
- a reminder scheduled before the app recorded its account: the active account, as for a push.

A tap that arrives during a restore or a switch waits until the next account's screens mount, then is judged once against that account. A task lookup that finishes after the account changes cannot navigate the new account, and the tap is judged again against it.
Every tap captures `mobile_push_opened` once per notification, when its handling starts, with `kind` (the payload's `notificationKind`, else `report`, `task` or `unknown`). A tap that a switch makes routing judge again does not count again. A reminder tap that opened in another account captures `mobile_push_reminder_routed` with `kind` and `account`: `switched` when it switched account first, `unavailable` when its account could not open it. The switch itself captures `mobile_account_switched` with `from: 'push'`.
A push that arrives while the app is open captures `mobile_push_received` with `kind` and `shown` (false when the user is viewing that task or report, or has time-snoozed the report). Explicit task pushes are suppressed only when that chat is open; viewing its linked report does not hide a discussion reply. Legacy task payloads retain report-association suppression. Foreground delivery never plays sound or sets a badge.

Time snooze reminders are scheduled on the device after an explicit snooze action. They follow system notification permission and are separate from the account's server push categories. A signal-based snooze does not schedule a timed reminder. Repeated delivery of the same notification is suppressed before receipt analytics in the foreground; terminal task and report-work outcomes are also deduplicated by run.
A permission prompt captures `mobile_push_permission_resolved` with `permission`, `can_ask_again` and `trigger` (`auto` for the first signed-in run, `settings` for the Enable button).
Registration captures `mobile_push_registration_finished` with `ok` and `trigger`, plus `reason` (`token_unavailable`, `network`, `api_error` or `unknown`) on failure. A success counts only a new registration, not the silent one on every launch.
The Settings button captures `mobile_push_enable_pressed` with `action` (`request` or `open_system_settings`).

## Testing

1. Install a development build on a physical device and sign in. Allow notifications.
2. Settings, Notifications, shows "On" and the device token (`ExponentPushToken[…]`).
3. Send a test push with the Expo CLI:

   ```sh
   npx expo push:send --to 'ExponentPushToken[...]' --title 'New report' --body 'Checkout fails on Safari' \
     --data '{"type":"report","report_id":"<report id>","project_id":2}'
   ```

   If your CLI has no `push:send`, post to the Expo push API directly:

   ```sh
   curl -s https://exp.host/--/api/v2/push/send -H 'Content-Type: application/json' \
     -d '{"to":"ExponentPushToken[...]","title":"New report","body":"Checkout fails on Safari","data":{"type":"report","report_id":"<report id>","project_id":2}}'
   ```

4. Tap it with the app killed, in the background and in the foreground (the banner shows). Each opens the report.
5. Repeat with `{"taskId":"<task id>","notificationKind":"awaiting"}` for a task linked to a report, and for one without a report (opens its chat).
6. For real server pushes, trigger a task run started or actively continued in mobile. To test report pushes, also enable `posthog-code-mobile-push` for your user and trigger a new report or report update.
7. Sign out and check that `POST …/push_tokens/unregister/` ran (server logs or the token row is gone).
8. Add an account on another host and switch to it. The first host has no row for the device token, and the second host has one. Repeat with two accounts on one host: only the active account's row exists.
9. Snooze a report for a minute, switch to the other account, and tap the reminder. The app switches back and opens the report. On Android, repeat with the app killed.
