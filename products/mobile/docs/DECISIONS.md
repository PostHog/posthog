# Decisions

Choices the build contract left open, with the reason for each.

## Toolchain and versions

- **Expo SDK 58.** The app pins React Native 0.88.1, Reanimated 4.7.1, Worklets 0.13.0,
  and Gesture Handler 3.3.0 to the SDK's supported versions. The lockfile records the exact dependency set.
- **React 19.3.0** and the matching test renderer keep the app and tests on the same runtime.
  React, React DOM, and TypeScript remain in `expo.install.exclude`.
- **Release age and trust.** The standalone workspace retains the repository's 7-day release age
  and `trustPolicy: no-downgrade`. Exact trust exceptions stay in `pnpm-workspace.yaml` for review.
- **Extra packages.** `@react-native-community/datetimepicker` 9.2.1 provides "Custom…" snooze.
  React Native's Jest preset and Metro config follow 0.88.1; Jest 29 runs with `jest-expo` 58.
- **No `metro.config.js`.** This directory is the workspace root, so Expo's default config
  resolves everything. No monorepo watch folders are needed.
- **pnpm workspace.** `packages: ['.']` makes this a single-package workspace so pnpm never walks
  up to the repo root, which excludes `products/mobile`.
- **Typed routes off.** They need `expo start` to generate types before `tsc` passes. Expo removed
  the generated-type entries from `tsconfig.json#include` on first start for the same reason.
- **EAS** builds with the same Node version as `.node-version`.
- **Charts.** `victory-native` 42.0.1 on `@shopify/react-native-skia` 2.14.0, the Skia version Expo SDK 58 pins.
  It is the only candidate with line and bar charts and scrubbing on the UI thread (`useChartPressState`).
  The runner-up, `react-native-gifted-charts`, was rejected because it scrubs on the JS thread.
  Skia's install script links its prebuilt binaries, so `pnpm-workspace.yaml` allows it in `onlyBuiltDependencies`.
  On web, `pnpm web` copies CanvasKit to `public/`, and only screens with a chart load it, lazily.
  Tick labels are React Native `Text`, so the app ships no font file for Skia.

## Architecture

- **Hooks per feature.** `useReportActions` composes `useHandoffActions`, `useSnoozeAction`,
  `useSetReviewersAction` and `useMarkReadAction`, so each data source lives in one `hooks.ts`.
- **Live branches return error states** for reads instead of throwing during render, so a missing
  piece shows the error screen with Try again. Actions throw `NotImplementedError`.
- **`useDataMode()`** waits for the persisted demo flag, so a cold start shows loading, never an error.
- **Overlays on the report screen are components, not routes.** The chat sheet is a route
  (`presentation: 'transparentModal'`, no stack animation) that draws its own scrim and 94% sheet,
  so it looks the same on iOS, Android and web.
- **Home, Inbox, Chats and Views are tabs** (`app/(tabs)/`, `Tabs` from `expo-router/js-tabs` with a custom `tabBar`),
  so the bottom bar renders once and stays put when the tab changes. `backBehavior="firstRoute"`: Android back from
  another tab returns to Home, and back from Home leaves the app.
- **Home is the Live screen.** Most people open the app to see their data, so Live (`app/(tabs)/live/`, `/live`) is the
  first tab and the default start page, and the inbox is the second tab. The tabs header keeps the title "Live". The
  bar sends `mobile_live_opened` (`from: tab`) once per switch to Home, like the Inbox and Chats opens, because a
  focus effect would count again each time a pushed screen, Settings or the chat sheet closes over Home.
- **The Inbox tab shows a blue dot** while the inbox had an unread report the last time it loaded.
  `useInboxHasUnread` (`useInboxUnread.ts`, from the same count as Live's Meanwhile) reads the first page the inbox
  saves in the query cache (`read-inbox`) and never fetches, so there is no dot until the inbox has loaded once, on
  this launch or an earlier one, and the dot cannot announce a new report.
  The inbox saves that page only after the full read-state request succeeds.
  Opening a report while that request is pending preserves the saved unread states until a full response arrives.
  `mobile_inbox_opened` sends `had_unread`, the dot's state when the Inbox opened. iOS native tabs show the dot as an
  empty badge.
- **A report opened from a push on a cold start sits above the inbox.** The app would open on Home, so routing
  navigates to `/inbox` before it pushes the report, and Back returns to the inbox. A tap while the app runs pushes
  the report above the current screen.
- **Menus and sheets draw through `OverlayPortal`.** The tab navigator draws its bar after the scenes, so an overlay
  inside a tab scene would draw under the bar. `FloatingCard` and `BottomSheet` render into the `OverlayHost` in
  `TabsLayout`, above the bar. Screens outside the tabs have no host, so their overlays render in place.
- **Animations** use Reanimated shared values through `usePresence`, not `@gorhom/bottom-sheet`
  (one fewer dependency) and not Reanimated layout animations (custom ones are unreliable on web).
- **Prev/Next** uses `router.setParams`, so switching reports does not push a screen. It wraps
  through the whole inbox list, like the prototype's `nextAny`.
- **Pull to refresh in demo mode** resets every demo change and re-anchors fixture times, with a 450ms
  refreshing state.
- **Error boundary.** `app/_layout.tsx` exports a branded boundary with Try again.

## Visual

- **Status bar** is `dark` (dark content on the light background). The contract's "light status
  bar" read as "the light theme".
- **CSS box sizing.** Sizes follow what the prototype renders, not the raw CSS numbers. See
  [DESIGN.md](DESIGN.md#reading-handoff-values).
- **Web preview insets.** The web build uses the prototype's 54pt status bar and 34pt home
  indicator as insets, so it previews like a phone.
- **Floating chrome blurs what scrolls under it.** The inbox header, bottom tab bar, report top chrome and Settings chrome sit on
  `BlurEdge` (`expo-blur` masked by the `FadeEdge` gradient through `@react-native-masked-view/masked-view`)
  under a 72% background tint, so rows soften and dissolve under the chrome instead of vanishing behind
  a solid block. Android uses the experimental `dimezisBlurView` method; without it the view is only a
  tint. The web build has no masked view, so it masks the blur with CSS `mask-image`.
  Top chrome fades down into the content; the bottom tab bar fades up, with the same blur intensity and tint.
- **Shadows.** Native uses `shadow*` + `elevation`; web uses the exact CSS `boxShadow`, because
  react-native-web renders `shadowRadius` as a blur half the handoff's size.
- **Text wrapping.** `lineBreakStrategyIOS="standard"` on iOS and CSS `text-wrap: pretty` on web
  match the prototype's wrapping of headlines, ledes, questions, PR titles and quotes.
- **Focus ring.** Web text fields drop the browser outline; the field container is the affordance.
- **Disabled chat tools.** Expand renders at 40% opacity because it does nothing yet.
- **Nav pill** shows Home, Inbox, Chats and Views, then the Chat button.
  On narrow screens or with larger system text, Chat shows only its icon so each tab stays at least 44pt wide (see [Navigation pins](#navigation-pins)).
- **Bottom padding floor.** `bottomOffset()` never returns less than 16pt. The handoff's bottom paddings include the
  34pt home indicator, so on a device with a home button (inset 0) several came out between 0 and 14pt.

## Content and behavior

- **Sources.** Error → `error_tracking`, GitHub → `github`, pganalyze → `pganalyze`,
  Product Analytics → `analytics`, Report → `signals_scout`. Dashboards has no source product, so
  the model adds `dashboard` (Today's `dashboard` group) and `other` (unknown values).
  Default labels are sentence case ("Product analytics"); fixtures keep the prototype's
  "Product Analytics".
- **Fixture people.** Every fixture person is invented and uses an `example.com` address.
  The demo user is "Robin Calloway" ("RC"). Trace footers and "Asking Sana in the thread" name fixture teammates only.
- **Fixture times** are computed from the moment demo mode starts. A weekday such as "Mon 7:21 AM"
  is the most recent Monday one to seven days back, so the timeline prints the prototype's text.
- **Fixture 3** (report load time) starts `unclaimed` so its footer is idle, as in the reference
  screenshot, even though its owner chip says Claude Code.
- **One agent.** New demo activity says "PostHog". Historic fixture entries keep Codex and Claude
  Code verbatim. All agent marks are `ph`.
- **Inbox rows** show `{source} • {time}` only, like the prototype template. A snoozed row shows
  "Snoozed until …" in place of the time (README). `progressLabel` and `agent` stay in the model
  for later.
- **Hand-off sheet** keeps the selected-row styling for its single PostHog row. Its meta line reads
  "PostHog agent · opens a PR in your repo", which says what handing off does, because the app offers one agent.
- **Pull to refresh replaces the prototype's Reset.** Pull to refresh is the only manual refresh: it refetches the
  inbox, and in demo mode it also resets the demo, which is what Reset did, so one gesture covers both modes. The
  headers have no refresh button, because every list already supports pull to refresh.
- **Decided card meta** comes from the answer: the prototype's text rules in demo mode, the run's
  `stage` from the run.
- **PR card.** "Review PR" calls `Linking.openURL`, which opens the GitHub app when installed,
  where the user is signed in. An in-app browser would not share that session. Only `https://` URLs open
  (`safeHttpsUrl` in `src/lib/urls.ts`), because the URL comes from the run's output.
- **Assignee sheet** is multi-select because reviewers are a list. A dark "Done" pill appears next
  to Close once the selection changes; Close and the scrim discard changes. The activity entry
  reads "changed assignee to **A, B**", or "removed the assignee".
- **Snooze sheet** adds "Until more signals arrive" with "Hide until 5 more signals" under the label
  (too long for the right column). Day presets wake at 9:00 AM local time; "In a month" is 30 days,
  as in the prototype. "Custom…" shows wheels inside the sheet on iOS, the date and then time
  dialogs on Android, and a typed `YYYY-MM-DD HH:MM` field on web.
- **Mention popover** eyebrow reads "ADD A REPORT", not "ADD A BRIEFING", to match "add a report as
  context" in the chat subtitle.
- **Chat** keeps the "New chat" title after the first message. The demo answers with a canned
  reply after 600ms.
- **Mark read** runs when a report opens and again on Prev/Next. Read state is not styled.
- **Settings** shows the version to everyone. Internal builds (dev, preview, or any Metro session) add an
  Environment group: build variant, update channel, update id and time from `expo-updates`, and the API host kind.
  Store builds show nothing about environments unless the session's host is not PostHog Cloud.

## Verification

- `hogli product:lint --all` (the CI gate) only lints product directories with `__init__.py`, so it
  skips `products/mobile`, the same as `products/desktop`. Running `hogli product:lint mobile`
  by name reports a missing `__init__.py` and Python test files inside
  `node_modules`, exactly as `hogli product:lint desktop` does. The fix belongs in the linter.

## Chat

- **One runtime: tasks.** Every chat is a task with interactive runs, as on the web's side panel.
  The tasks endpoints accept `task:read` and `task:write`, so the LangGraph path below is gone from the app,
  and the bullets about `conversations/`, its context block, reattach and reconnect describe the removed path.
  [CHAT.md](CHAT.md) has the current behavior.
- **LangGraph endpoint (superseded).** Chat posts to `conversations/`, the LangGraph runtime. The sandbox runtime
  opens through `conversations/:id/open/`, which declares no OAuth scopes, so an app token gets 403.
  `frontend/src/scenes/max/AGENTS.md` freezes the LangGraph path; the app only consumes it.
  Move to the sandbox runtime once its endpoints accept `conversation:write`.
- **Context is text in `content`.** `MaxUIContext` has no report key and rejects unknown keys, so the
  app sends the Today page's `<posthog_context>` block, ported with the two kickoff constants verbatim.
  Each report's summary is inlined (first 1500 characters) because this agent has no report tools.
- **Several reports.** One bullet group per report under a plural heading. The action framing and
  `REPORT_DISCUSSION_STATE_INSTRUCTIONS` go out only when every attached report can be acted on.
  At most 5 reports attach, to keep the prompt small.
- **Global chat sends the inbox.** With no report attached, up to 20 inbox rows go in a
  `#### Context from my PostHog inbox` block, so "What needs me today?" has something to answer from.
- **Context on every message** while a chip stays attached, because the chip says it is attached.
- **Files upload at send time**, as on the web. A new chat has no task until it sends, and staged files expire, so an upload at pick time would need a task the person may never use.
- **Text stays required with files.** The web never sends files alone, and the echo pairs the bubble by its text.
- **Picked files stay in memory.** The draft store keeps text and report ids only. A file URI points into the picker's cache, which the system can clear, so a restored draft could point at nothing.
- **The Attach menu is a bottom sheet**, as the Model and Mode pages are. The keyboard drops before it opens and moves the composer, so a menu anchored to the button would open where the button was.
- **A new chat never claims a warm run.** The create sends no `branch`, so the server cold-creates the task, and the files always stage on it for `run/`.
  The web uploads to a warm run before the create; the app has no warm run to upload to.
- **A resume uploads the files again.** Ids from a run-scoped upload are valid only on that run, so a 409 on `user_message` stages the files against the task for the new run.
- **`send(text, context)`** instead of `send(text, reportIds)`. Each context chip loads its report with
  `useReport`, so the sheet holds the views and builds the context. ARCHITECTURE.md's hook table still
  says `reportIds`.
- **Suggested prompts fill the composer**, as in the prototype, instead of sending at once as the web
  inbox does. The server's `suggested_prompts` replace the defaults only for one attached report the
  agent may act on, matching the web.
- **Header title** shows the title the server generates, replacing the earlier "keeps New chat" choice.
  A compose button in the right slot starts a new chat once the thread has messages.
- **Stop replaces Send** while a reply streams. A 409 after Stop takes the new bubble back,
  reattaches to show the end of the stopped turn, then sends the message.
- **Reconnect only after the stream opened.** Before that the server may not have the message, so
  the error entry offers Try again instead of resending on its own.
- **Markdown** uses `react-native-markdown-display` with `html: false`. Images are dropped, relative
  links open on the signed-in host, and a trailing list marker is hidden while a snapshot streams.
- **Demo replies stream** through the same reducer (a tool step, snapshots, the final message), so
  Stop, the progress line and markdown all show in demo mode.
- **Sessions use the tasks API.** The sandbox conversation endpoint (`conversations/:id/open/`) declares
  no OAuth scopes, so an app token gets 403 there. The tasks endpoints accept `task:read` and `task:write`,
  which the app already has for the hand-off, and the web's `TaskRunChat` reads the same runs.
- **Logs for an ended run, the stream for a live one.** An ended run has nothing left to stream, so one
  `log_entries/` request reads the whole log without holding a connection open. A live run's stream replays the stored log
  before the new frames, so one connection gives both the history and the live turn without a gap between them.
- **A successor run rebuilds the thread.** The first replayed frame of a resume run starts the thread
  again, because the server replays the whole resume chain. Appending would draw every earlier turn twice.
- **Answers echo as a user bubble.** The agent never echoes a `permission_response`, so without a local
  bubble the thread would show no trace of what the person picked.
- **One sheet, two modes.** The sheet mounts `useConversation` and `useSession` and switches with a
  `mode` state, so the header, composer, @-mentions and drag dismissal stay one implementation.
- **Object context uses the web's item types.** An issue goes in as `error_tracking_issue` (the web's issue scene and
  context picker) and a recording as `session_recording` (the web's replay player), so the agent reads the same line
  from either client. A static trusted line per type names the skill and the MCP tool that fetch the object, adapted
  from the web's replay-player instruction; the id and the label stay in the untrusted block.
- **One kind of context per message.** An attached issue or recording wins over reports, so @-mentions are off and a
  restored draft's report chips stay hidden while the object chip is there.

## Inbox and report data

See [DATA.md](DATA.md) for the endpoint map and every adapter rule.

- **Hand-written API types.** `src/api/today.ts` and `src/api/reports.ts` declare only the fields the adapters read, each naming its serializer. Adapters in `src/model/adapters/` do all mapping, so a response change touches one adapter.
- **Model boundary.** `src/model/adapters/` imports API types (type-only) from `src/api`, date formatting from `src/lib/dates` and the record guards from `src/lib/records`. The rest of `src/model` still imports only `src/ui/icons`.
- **The full report is a route** (`report/[id]/details`), not an overlay, so Back and the Android back gesture leave it like any pushed screen. `report/[id].tsx` moved to `report/[id]/index.tsx` for it; the `$screen` name stays `report/[id]`.
- **One markdown parser setup.** `lib/markdownIt.ts` holds the `html: false`, `linkify: false` and linear autolink configuration. The chat and the full report each add their own plugins and render rules to their own instance.
- **The hand-off prompt is not built by the adapter.** `reportView()` returns the view without `prompt`, because the prompt text lives in `features/handoff/prompt.ts` and adapters import nothing from features. `useReport` adds it from the report's `webUrl`.
- **The inbox lists every report for the user.** It pages through `signals/reports/?view=for_you&sort=priority`, which orders reports the way the Today briefing does, while the list holds every report for the user beyond the briefing's top five.
  It needs no Today: the list is a signals endpoint, so a Today outage or a token without `today:read` does not change it.
- **Only the user's reports.** The `for_you` view excludes unowned P0 reports. That report belongs to the project.
- **Pages of 20.** The next page loads when the user scrolls within half a screen of the end.
- **A refresh keeps only the first page.** Refetching every loaded page would rank the whole list once per page.
- **Prev/Next wrap only over the whole list.** While more pages exist, Next on the last loaded report waits for the next page instead of going back to the top.
- **Report screen waits** for the report, work log and Today page, and for signals only when there is no page. The task loads after and fills in; ownership from a claim does not prove that execution is running.
- **Report prefetch is a window with a concurrency cap.** The inbox prefetches the first two pages (40 reports) and the rows near the visible ones, two reports at a time, not the whole list at once.
  Each report is 3 to 4 requests, so a full-list prefetch would load the phone's radio and the server for reports nobody opens.
  It fetches only what the report screen waits for before its first render: the report, the work log, the Today page, and the signals when there is no page.
  The report screen still refetches on every open, because a fresh report matters more than a cache hit.
  The cache only removes the loading screen.
- **Headline number** comes from the title first, then from the Today lead's first sentence (at most 120 characters). A report with neither shows the title with no number.
- **Hot bars** start at the first bar more than 15% of the spread away from the median of the first quarter, and a tail of two or more bars back at the baseline is cold. It matches the prototype's bars except one edge bar.
- **Owner for an external agent claim** names the MCP client ("Claude Code") instead of "PostHog", because that agent is not the PostHog agent. Task and system claims say "PostHog".
- **Reviewer activity** reads "changed reviewers to", as the server calls them. Pipeline writes read "PostHog suggested **A** as reviewers".
- **GitHub-only reviewers** are sent back unchanged when the sheet saves, because the PUT replaces the whole list and the sheet cannot show them.
- **Signal snoozes are remembered on the device** with the server's `signals_at_run` threshold, so the row reads "Snoozed until more signals" until the list refetches without it.
- **Opening a report ends its time snooze** and cancels the reminder. Prev/Next counts as opening.
- **Snooze reminders never ask for permission.** A time snooze schedules its reminder only when notifications are
  already allowed. Otherwise the snooze applies without a reminder, because later permission prompts come only from
  the Settings button.
- **Snooze and reviewer errors stay in the sheet.** A failed snooze or reviewer change keeps its sheet open with one
  orange line under the title, from the server's `detail` or `error` when it sent one.
- **At most 10 reviewers**, the PUT's `MAX_ENTRIES`, counting the GitHub-only reviewers the sheet cannot show. The sheet
  stops adding at the limit and says why.

## Auth and push

- **Unscoped grant.** The authorize request omits `required_access_level`, so a first-party token covers every organization and the project switcher can list all projects.
  The project list comes from `@me.organization.teams` plus `GET /api/organizations/{id}/` for the other organizations, not from the token's `scoped_teams`.
- **Projects are teams.** The switcher lists team ids, which is what `/api/projects/{id}/` paths take.
  The default project is the last one picked on this device, then the user's current web team, then the first one.
- **Five scopes for Errors and Sessions.** The sign-in asks for `error_tracking:read`, `error_tracking:write`, `session_recording:read`, `replay_scanner:read` and `replay_scanner:write`, never `session_recording:write`. Each feature checks its own scopes (`useFeatureAccess`) and records its own refused 403, so a grant without them leaves Views, the inbox and chats working and shows the feature's sign-in or "isn't available yet" state.
- **Own token exchange.** The code exchange and refresh post JSON with `fetch` instead of `exchangeCodeAsync`, so the app controls error handling and reads the raw response.
- **Refresh failure policy.** 400, 401 and 403 from `/oauth/token` end the session. Network errors and 5xx keep it, so a user is never signed out by being offline.
- **Single-flight refresh.** Concurrent 401s share one refresh. Two parallel refreshes would race the rotation and could trip reuse protection, which revokes the whole token family.
- **Screens wait for the session.** `app/_layout.tsx` renders the stack only after `restore()`; until then the native splash stays up (web shows `BootSplash`). Feature hooks never see a missing token at launch.
  The native splash then also waits for the inbox's first load, data or error, so the logo hands over to a filled inbox with no spinner. Any other first screen releases it on mount. An 8 second cap (`SPLASH_TIMEOUT_MS` in `src/auth/bootGate.ts`) releases it if the load hangs.
- **One redirect to sign in.** `useAuthRedirect()` sends every screen to `/sign-in` when the session ends and demo mode is off, including a refresh failure in the middle of a session.
  A screen outside the tabs, such as a report a link opened, travels along as `next` and reopens after a successful sign-in. Anything else lands on the start page.
- **In-place confirmation.** Sign out confirms inside Settings, and inside the inbox menu, instead of `Alert.alert`, which does nothing on react-native-web.
  Both use `SignOutConfirm` and `useSignOutAction`. A demo session without an account leaves the demo with no confirmation.
- **OAuth sign in is native only.** The web build has no registered redirect, so Sign in on the web says to use the apps or the demo. The sign-in screen does not offer personal API keys, including in development builds.
- **Sign-out tasks.** `addSignOutTask()` lets the notifications feature unregister its token without the auth store importing a feature.
  `addSessionEndTask()` runs device cleanup on every session end, an expired session too: the snooze feature clears its store and cancels the reminders, and the hand-off feature clears its store.
- **Push prompt.** The app asks for notification permission once, right after the first sign in, never on the sign-in screen. Later prompts come only from the Settings button.
- **Foreground pushes** show a banner without sound or badge only when they need attention outside the report
  currently on screen. Report pushes and task pushes associated through cached task/report data are suppressed
  for the viewed report or an active local time snooze. The handler never fetches data: unknown associations and
  legacy pushes without a project remain visible. Signal snooze labels do not mute pushes because the server
  decides when those reports wake.
- **Foreground duplicate protection** remembers up to 256 event/request keys for 24 hours in memory, scoped to
  the account and project. Repeated terminal outcomes for one run, first-visible report events, message events,
  and the same OS notification are suppressed. Different turns, questions and PR-ready events are preserved:
  their payloads do not yet identify a distinct occurrence reliably. This does not change OS delivery while
  backgrounded or after termination, and the memory resets when the process restarts.
- **Notification taps wait for sign-in.** A cold-start response stays pending until navigation and the account
  are ready. Receiving the same response through both startup and the listener opens it once.
- **Task pushes name their project.** Routing looks the task up in that project only. A push without `projectId` (sent before the server added it) looks in the current project first, then the others, up to 8 lookups, and opens the inbox when none has it.
- **Analytics.** `src/lib/posthogClient.ts` creates the `posthog-react-native` client only when `EXPO_PUBLIC_POSTHOG_KEY` is set (host `EXPO_PUBLIC_POSTHOG_HOST`, default `https://us.i.posthog.com`). It identifies by `distinct_id` after sign in and on restore, and resets on sign out. Lifecycle events remain enabled, but the SDK's `Application Opened` event omits the launch URL before it enters the analytics queue; deep-link analytics carry only `path_kind` and `initial`. Feature flag evaluation includes the signed-in email only when the account explicitly has `anonymize_data: false`. Anonymized accounts and older persisted accounts whose preference is unknown send `email: null` for flag evaluation, overriding any stored email used for targeting; other flag rules still apply. Changing the preference clears cached flag person properties and re-evaluates flags. `track()` stays the only capture call site, with `trackScreen()` for `$screen` and `captureError()` for `$exception` beside it in `src/lib/analytics.ts`. Code that can run before `initAnalytics()` (`app/+native-intent.tsx`) uses `trackWhenReady()`, which holds up to five events until the client exists. `useScreenTracking()` in the root layout sends one `$screen` per route, named by the route pattern without groups (`inbox`, `report/[id]`), with `report_id` on reports. `RouteErrorBoundary` sends `mobile_screen_error_shown` (`screen`, `error_name`) and one `captureError()` per error, and `mobile_screen_error_retried`. The root layout sends `mobile_splash_hidden` with `reason` (`first_screen`, `timeout` or `not_held`) and `wait_ms` once per cold start.

## Hand-off and task runs

- **The prompt reads the report fresh.** `handOff` only has the report id (it is composed into `useReportActions`), so the kickoff fetches `GET signals/reports/{id}/` for the title and summary. It is the same data the web prompt uses, and it avoids a side channel from the screen to the action.
- **One run follows per report screen.** The current claim's task wins over local starts and historical artefacts. A user or external claim suppresses historical execution. The run is `GET tasks/{id}/`'s `latest_run`, because an artefact's run id can be stale.
- **Live state lives in a zustand store** (`handoffStore.ts`), keyed by report, so the answer action can read the pending request and mark it handled while the stream keeps writing. Screens subscribe with an equality check (`sameVisibleEntry`) so message chunks do not re-render the screen many times a second.
- **The overlay hook is `useReportWithLiveRun` in its own file**, not in `handoff/hooks.ts`, because `report/hooks.ts` imports `useHandoffActions` from there and the overlay imports `useReport` from `report/hooks.ts`.
- **Every relayed approval stays manual**, including built-in tools, PostHog operations, external tools and unrecognized tool names in every mode. The server decides which calls need approval. Replayed requests are never answered automatically. Each approval shows the original request details as selectable plain text.
- **Replayed requests show as decisions.** On first connect the durable log replays. A request still unresolved at the end is something the agent waits on, so the card shows it, like the web.
- **Another client's answer clears a live card** when the asked-about tool call completes or fails, or the turn or run ends, because resolution frames only appear in the replay.
- **A completed turn is idle, not an input request.** Only a structured outstanding question, plan or permission produces the Needs your answer row and decision sheet. Continue the implementation in its task chat; report discussion remains a separate conversation.
- **Several questions in one request show one at a time.** Earlier picks stay on the device and all answers go out together, because the agent expects one reply with every answer.
- **Typed text never approves.** A typed reply to a permission or plan goes with the option that takes text, else a reject option. Only a question's typed answer uses `option_0`, as the web does.
- **Plan approval offers the web's two modes**, "Approve the plan" (`auto`) and "Approve in full auto" (`bypassPermissions`), with the web's mode descriptions shortened.
- **The decided card outlives delivery.** After the agent confirms an answer the card stays until the run shows new activity (a tool call, a step, a message). Live answers have no Undo: once dispatched, a response may already have authorized the action. Demo answers remain reversible.
- **Errors show in the footer.** Hand-off and answer actions resolve and put one orange line above the cards, because every caller fires them without awaiting. This differs from the `ReportActions` doc comment ("rejects with an Error").
- **Execution, attention and PR state are independent.** Known PRs stay available through working, idle, unknown, failed and canceled execution. Claims do not imply execution; reconnecting and unavailable streams do not imply the run stopped. PR URL discovery does not imply review readiness, and missing CI stays unknown.
- **Tool titles read as progress.** Paths become file names and Read, Edit, Write, Find, Fetch and Search become "Reading", "Editing" and so on, to match the design's "Reading ChartLegend.tsx".
- **PR cards preserve known state.** Draft, open, merged, closed and unknown PRs remain discoverable. Several PRs use a compact selector. A URL from `output.pr_url` starts unknown until the report confirms its state; absent diff stats or CI are not invented.
- **Foreground freshness.** Only the focused report polls detail, artefacts and task every 15 seconds. Foreground return refreshes them, and meaningful PR/status/turn stream changes refresh them at most once per two seconds. Cached PRs remain visible during loading. Today pages and signals are outside that interval.
- **Stream cursors stay in memory per run**, so coming back to a report resumes after the last event instead of replaying the log.
- **Abort errors are plain `Error`s named `AbortError`** (`src/lib/abort.ts`), used by `sleep` and `readSse`. Expo installs `DOMException` and `TextDecoder` on native, so this and the `TextDecoder` check in `readSse` only matter in a runtime without Expo's globals.

## Delivery

- **EAS uploads only `products/mobile`.** `scripts/eas-build.sh` sets `EAS_NO_VCS=1` and an absolute `EAS_PROJECT_ROOT`. With git, EAS archives the whole repository and installs the root pnpm workspace, which excludes this app. eas-cli 24 still asks git for the root when only `EAS_NO_VCS` is set, so both variables are needed. `.easignore` replaces `.gitignore` for the archive and keeps local `ios/` and `android/` folders out, so EAS always runs prebuild.
- **Each build profile names its EAS environment** (`development`, `preview`, `production`), and the update scripts pass the same `--environment`. Expo SDK 55 and later require `--environment` for `eas update`, and it keeps `EXPO_PUBLIC_*` values equal between a build and its updates.
- **`pnpm` is pinned in `eas.json`** at the `packageManager` version, next to `node`.
- **Shared OTA publishing needs a repository workflow.** The channel and environment requirements are in [OTA.md](OTA.md).
- **Submissions only from production builds on `master`.** Preview builds use ad hoc signing, which App Store Connect does not take, so TestFlight gets production builds. The Mobile Build workflow uses `--auto-submit` with `--no-wait`, so EAS submits the build it just made, not the previous one.
- **eas-cli 24.8.0 is pinned in CI** instead of `latest`, so a new release does not change a release build without a review.
- **Mobile CI reads Node from `.node-version` and pnpm from this `package.json`**, not from the repo root, so CI, EAS and local runs use the same versions. The check is not required, so it can use trigger paths.
- **Expo SDK 58 owns the iOS scene life cycle.** Its generated AppDelegate and scene delegate support Xcode 27 and Duo natively; the SDK 57 scene-life-cycle backport is removed. The system vertical-bar signal enables native tabs and toolbars with the existing icons and Chat action. Outside that rail, the app retains its original floating navigation. The same iOS navigator stays mounted across pose changes. `react-native-reserved-regions` provides scene-local fold and occlusion frames for content and overlays. The existing list/detail tree stays mounted through resizing; Expo Router's alpha SplitView is not used.
- **Victory retains its gesture builder on RNGH 3.** The pinned `victory-native` patch names `LegacyComposedGesture` in the source and public declaration. It changes types only: RNGH 3's detector supports the existing gesture builder at runtime. Jest uses Reanimated's resolver for its JavaScript runtime.

- **`EXPO_PUBLIC_DEMO_MODE=1` sets the first value of the demo flag.** The saved value wins after that, so leaving demo mode in Settings sticks.
- **The demo walkthrough is an Argent flow** (`.argent/flows/demo-smoke.yaml`) that ends by tapping Exit demo, so it can run twice in a row. It uses `testID`s except for the hand-off scrim, which it taps by its "Close" label.

## Hedgehog widget

- **The hedgehog lives in a home-screen widget, not in the app.** `modules/hedgehog-widget/README.md` holds the contract. Widgets cannot run JavaScript or animate on their own, so `src/features/hedgehog/choreography.ts` plans a seeded script for the day and the app hands it to the widget once per UTC day through the local Expo module (App Group on iOS, SharedPreferences on Android).
- **iOS uses two-second keyframes; Android plays a closed animation loop.** iOS saves the scheduled timeline and resumes it across taps and refreshes. Each hop or flip completes in one animation, and every saved entry rests upright on the ground so delayed updates cannot strand it mid-flip. Walking uses uninterrupted two-second position animations, isolated from button content changes; reversing does not insert a stationary beat. Android keeps one loop per placed widget, interpolates the standard script at 30 ms intervals, and reuses stable frame views on Android 12+, preserving the visible frame across updates. Older versions restore the tapped frame index on character changes.
- **`@bacons/apple-targets` owns the widget extension target** (`targets/HedgehogWidget/`), so the target survives `expo prebuild`. Its pod is named `PostHogHedgehogWidget`, because the appex already owns the Swift module name `HedgehogWidget`.
- **The widget target needs iOS 17**, for `Button(intent:)` and animated entry transitions, so iOS 16 users see no widget. The app's own minimum is unchanged.
- **A tap on the hog cycles its character and keeps it selected.** Selection persists per iOS widget family or Android widget ID, independently of daily choreography. Taps change the artwork without interrupting the route; background taps open the app. Both widgets bundle the grass layer of PostHog’s Keyboard Garden wallpaper. Dialogue is hidden, including in legacy scripts.
- **Sprites are committed PNGs** cut from the `@posthog/hedgehog-mode` atlas by `scripts/extract_hedgehog_sprites.py` at 2x nearest-neighbour. Android also gets mirrored `_l` copies, because `RemoteViews` cannot flip an `ImageView`.
- **`.gitignore` anchors `/ios/` and `/android/`**, so the module's native folders are tracked and only the prebuild output at the root is ignored.

## Navigation pins

- **The pin slot is retired.** Home became Live and the Inbox took the fourth slot, so the pill has no room after
  Views. `MAX_NAV_PINS` in `navPinSlot.ts` is 0: every "Pin to navigation" item is hidden, the Browse rows have no
  long-press menu, and a saved list stays on the device but loads as no pins. The pin code stays, dormant, until the
  decision whether to remove it. `TabsLayout.test.tsx` raises the cap to 1 in one test to keep it covered. The rest
  of this section describes the dormant behavior.
- **Live is not a pin.** It is Home, so `NAV_PINS` has Errors, Sessions and Web analytics, and a saved Live pin is
  dropped when the list loads.
- **Errors, Sessions and Web analytics are Views rows.** The Browse group lists Dashboards, Insights, Web analytics, Sessions, Errors. Sessions replaces the old Recordings row, which opened the web. Live is Home, so it has no Browse row.
- **A pin adds one slot after Views.** Long-press the Browse row, or use the pushed screen's More menu (More sheet on Web analytics), for "Pin to navigation". Both changes confirm with the Views toast and Undo.
- **One user slot.** Five 44pt slots and the labelled Chat button do not fit a 375pt or 393pt phone: about 199pt and 217pt are left for 220pt of slots. Four fit everywhere, so the pill has Home, Chats, Views and one pin. Pinning another list replaces the pin, the toast says "Pinned, replacing Errors" (or "Web analytics", the longest label), and Undo puts the old pin back. The store keeps a list (`MAX_NAV_PINS`), so a larger cap needs no change to the saved format.
- **A device preference.** `navPinStore` keeps the pins in AsyncStorage for every project, and sign-out keeps them, like the pin hint: they hold no account data.
- **Every tab route is always registered.** `app/(tabs)/errors/`, `replay/` and `web-analytics/` exist whether pinned or not; the bar draws a slot only for a pin. iOS cannot select a hidden native tab, so while the slot is retired the `/errors`, `/replay` and `/web-analytics` tab paths land on Home there. A list unpinned from its own tab keeps its slot until the person leaves it, so Undo has a place to return to. The same rule shows the slot of a start page tab that is not pinned. While such a tab is focused, its tabs menu offers "Pin to navigation" and "Open on web". Route names are the folder names, so `tabRoutes.ts` maps the `web_analytics` key to the `web-analytics` route.
- **`/errors` is the pushed screen.** The Errors and Sessions tabs share their path with the stack screens, and Expo Router resolves a path without a group to the stack screen. `openNavTarget` reaches the tab as `/(tabs)/errors`. Web analytics and Live keep their pushed `/views/web-analytics` and `/views/live` routes, which deep links open, so their tabs are `/web-analytics` and `/live` with no clash. `navPinRoutes.test.tsx` checks all four.
- **Only Errors and Sessions have release flags.** Web analytics and Live have no flag, so `navPinEnabled` treats a pin without a flag as on.
- **The lists count their own opens.** The bar sends `mobile_live_opened` for Home, `mobile_inbox_opened` and `mobile_chats_opened`; `mobile_errors_opened`, `mobile_replay_opened`, `mobile_view_opened` (`view_type: web_analytics`) and the pushed Live screen's `mobile_live_opened` come from the screens with `chrome`, because the same screens also open pushed from Views. A tab stays mounted, so each screen counts every visit: with a focus effect, or with `useTabVisit` for the Web analytics view event.
- **Sessions and Errors rows are disabled in the demo**, as Recordings was, because the demo has no issues or recordings. Web analytics and Live have demo data.

## Errors

- **The compact `error_tracking/query/` endpoints, not raw `query/`.** They are the agent and MCP surface: typed
  request serializers, small answers, impact, trend, releases and breakdowns already computed. Every read then needs
  only `error_tracking:read`, the scope the Errors gate checks, and none spends the Views query budget.
- **Most users first by default, active only.** The list is `status: 'active'`, 15 rows per page, 24h by default
  with 7d one tap away. Load more follows the server's next offset. Resolved and suppressed issues stay on the web.
- **Sort by users, sessions or occurrences.** The caption under the title opens a sheet, because the controls row is
  full. The sort is the server's `orderBy` and is not saved between visits. Errors with no `$session_id` come last in
  Most sessions and show "–".
- **New, Spiking and Mine filter the list, one at a time.** New and Spiking narrow loaded pages on the device.
  A partial empty result offers Load more. Mine is a server filter (`assignee: { type: 'user', id }`).
- **New is first seen inside the window. Spiking is the server's spike detection.** The badge reads
  `error_tracking/spike_events/`, the read the web's issue list uses, so the phone and the web call the same issues
  spiking. New wins over Spiking for the displayed badge, but an issue can match either filter.
  Spike reads cover each loaded page, and a failed read offers a retry in the Spiking filter.
- **Bars on every card.** The list requests the issue chart's buckets (`volumeResolution` 24 for 24h, 28 for 7d). The
  server computes the list in one query either way. The bars are SVG (`SparkBars`), not Skia canvases.
- **Compact counts, as on the web.** Three significant figures (1.23K). Screen reader labels keep the full counts.
- **No Reopened badge.** Nothing the app can read says an issue came back after a resolve: the issue resource has no
  history field, and the activity log needs `activity_log:read`.
- **Statuses and wording match the web.** `active`, `resolved`, `suppressed` with the labels of the web's
  `ISSUE_STATUS_CONFIG`. Resolve and Reopen are one tap with a toast and Undo; Suppress confirms with the web's
  "New occurrences of this issue are ignored." first. The status changes on the screen at once and rolls back when the
  `PATCH` fails, and the pill shows progress and takes no second tap while it is in flight.
- **Assign is "Assign to me" only.** `assign/` takes a numeric user id, and the only one the app knows is the viewer's
  (`@me`). The member list needs `organization_member:read`, which the app does not request, so another person's
  assignment shows as "A teammate" and passing an issue on opens the web.
- **Frames come from the newest event, without `stack_frames/batch_get/`.** Frames in `$exception_list` are symbolicated
  at ingestion, so the resolved name, file and line are already there. The card shows the innermost in-app frame and
  expands to three; code context stays on the web.
- **Breakdowns are their own request.** `includeBreakdown` adds an aggregate query, and the server answers an error for
  the whole call when that query fails, so the impact numbers load without waiting on it and a failed breakdown only
  hides the card.
- **Sample sessions are the newest exception events with a `$session_id`**, up to three, deduplicated. Rows open
  `/replay/{sessionId}` without `t`: an event timestamp alone does not give the offset into the recording.
- **The linked report is a cheap read.** `signals/reports/?source_product=error_tracking&source_id={issue id}` names
  the Inbox report built from the issue's signals. A failed read hides the row.
- **Chat is the only agent verb.** The round Chat button opens the chat sheet with the issue attached
  (`ISSUE_OBJECT_TYPE`). It uses the compose glyph of the report's Chat button.
- **No header refresh button.** The prototype shows one, but pull to refresh is the app's only manual refresh (see
  the tabs header in DESIGN.md), so both errors screens use it instead.
- **Demo mode shows an empty state.** The demo has no issues, and the Views row that opens the list is disabled there.

## Session replay

- **The REST recordings list, not `RecordingsQuery`.** `GET session_recordings/` checks `session_recording:read`, the
  scope the Sessions gate checks. The web's `RecordingsQuery` through `query/` would need only `query:read`, so a token
  without the replay scope could list recordings it cannot open.
- **Newest first, recommendations afterward.** The list loads 10 recordings per page from the last 7 days and
  follows the server's continuation cursor. It displays recordings without waiting for `vision/scanners/watch_feed/`.
  The optional feed starts afterward with a limit of 5. It enriches loaded recordings in place and puts other picks
  below the recordings, so a late response never changes their order.
- **No filters on the phone.** The prototype's Today, 7d, Errors and Rage clicks chips are out: the build contract keeps
  filters on the web. The window is a fixed 7 days, the feed's own default.
- **The timeline comes from events, not from the recording.** Two HogQL queries bounded by the recording's start and
  end, so ClickHouse stays on its days: page views and clicks (first 300), and errors and rage clicks (first 100) on
  their own, so a session with hundreds of clicks still shows an error near its end. The adapter merges them by time.
  Errors and rage clicks always stay, then page views, then up to 20 clicks spread over the session, 60 rows at most
  (`sessionTimeline`, tested). A capped first query shows "301+ events". Rows group by minute, the first 25 show, and
  "Show N more" opens the rest. The row nearest a link's `t` is highlighted and always shown.
- **The timeline has its own query budget.** It posts to `query/` like Views, but spends the `replay` buckets, so a
  heavy Views refresh never turns into "Couldn't load this session's events".
- **An exception row opens the issue** when the event carries `$exception_issue_id`, with `from: 'replay'`. Other rows
  do nothing: the phone has no player to seek.
- **The headline is the scan's title.** Without a summary, a title from the events ("4 min on /files with 1 error
  and 3 rage clicks"), as the prototype shows. The person label leads the meta line and names the session in the chat
  chip and the share sheet.
- **Only summarizer scans count as a summary.** A monitor or classifier answers one question, not what happened. A
  finished summary wins over a re-scan still running.
- **A failed or ineligible scan is final.** The server answers `already_scanned` to another Summarize, so the card
  says "The summary didn't work for this session" (with the ineligible reason when there is one), offers no
  Summarize, and points at Open full replay. The wait and the polling stop at any terminal status.
- **Summarize sends the web button's own scan** (`built_in: 'summarize_recording'`), so a summary made on the phone
  shows on the web and the other way round. It is offered when the project's organization approved AI data processing,
  or when the app does not know yet (the server then answers 400). Each `scan_outcome` has its own line: the credit
  limit, too many scans running, or a summary this user cannot read.
- **Polling, not push.** After Summarize, and whenever a summary is already running, the screen reloads the
  observations every 5 seconds while it is focused and the app is active, for 2 minutes. Then it says "Still working.
  Check back in a minute." with Check again.
- **Frames load from the signed URL, never through a header.** The thumbnail endpoint redirects to object storage. A
  request with `redirect: 'manual'` reads the `Location`, so the bearer token stays on the PostHog host, and
  `<Image>` loads the signed URL. Cached for 4 minutes, because signed URLs expire.
- **"Open full replay" appears once**, in the top-right pill. More holds "Share link at m:ss" (the native share sheet
  with the web URL at the linked `t`, else the key moment, else the start) and "Copy session ID". Open full replay
  opens at the same moment: a `t` from a report or link is what the person came to see.
  With `mobile-replay-video` on, the pill button is Watch replay, and More starts with Open in PostHog for the web player.
- **Watch replay plays a server-rendered MP4 in `expo-video`, behind `mobile-replay-video`.**
  The video is the web's Export to MP4 render, so the app bundles no rrweb renderer, WebView page or build step.
  It adds one Expo-owned native module, and the player is the platform's own, with fullscreen and Picture in Picture.
  The costs: the first watch of a session waits for the render, usually a few minutes.
  Each render counts against the team's monthly video export cap.
  The file expires after 30 days, and the next watch renders it again.
  Recordings longer than 3 hours do not render.
  The render keeps going on the server when the player closes, so the next open picks it up.
  Playback starts at the same moment as the share link, mapped onto the video through the export's inactivity periods, because the render skips idle time.
  The error state offers Open in PostHog, and leads with it when the export cap or the length rules out a render.
  With the flag off, the pill button opens the web player as before.
  Events: `mobile_replay_video_requested`, `mobile_replay_video_ready` (wait and reuse), `mobile_replay_video_failed` (the error kind, `playback` for a player error) and `mobile_replay_video_closed` (the status at close).
- **The replay feed plays recordings in a WebView by default (spike).** With `mobile-replay-feed` on, each card replays the
  recording's snapshot data with rrweb in `react-native-webview`, so watching spends no video export. The app fetches the
  sources listing and `blob_v2` block ranges with its own token (`session_recording:read`) and hands the page their text;
  the page loads only the blocks from the last full snapshot before the moment. The page script is built from
  `common/replay-headless` and `common/replay-shared` by `node common/replay-headless/build-phone.mjs` into
  the checked-in `src/features/replay/web/phonePlayer.generated.replay` asset. Metro reads it as a string, so mobile-only
  checkouts can build without the root workspace. The asset is a pinned snapshot: a player change does not regenerate it,
  so the app picks up player changes only when someone runs `build:phone` in its own PR. A PR that changes the asset or
  `build-phone.mjs` must pass `build:phone --check`, and a player-only PR builds it without the comparison. Master and
  release runs check the asset against the commit that last changed it. Bundling with `EXPO_PUBLIC_REPLAY_FEED_PLAYER=video` selects the MP4 export player instead.
- **The Chat button matches the report's.** A round ink button with the compose glyph, bottom right, the one agent
  verb on the screen. It opens the chat with `RECORDING_OBJECT_TYPE` and the person label plus the date.
- **No "Play from" in the frame sheet.** A play button would be a second way to the replay, next to the one in the
  chrome. The sheet shows the frame, the chapter, Previous and Next.
- **Opening a session does not mark it viewed.** The web PATCHes `viewed`, which needs `session_recording:write`.
- **"See the moment" replaces "Watch a session"** on the report's replay row, which now opens the session screen at the
  signal's `seek_seconds`. The demo keeps opening its `example.com` URL, because demo sessions exist in no project.
- **Events use `mobile_replay_*`.** `mobile_session_*` already names chat sessions (`mobile_session_sent`), so the
  session screen's events are `mobile_replay_session_opened`, `mobile_replay_full_replay_opened` and so on. The
  reauth state reuses `mobile_views_reauth_shown` with `feature: 'replay'`.

## Experiments

### Experiments list

- **Browse row first, pin to make it a tab.** A quiet 52 pt "Experiments" row in Views › Browse, like Errors and
  Sessions; long press offers "Pin to navigation", which replaces the one pin slot with a toast and Undo. Behind the
  `mobile-experiments` flag (on for local development). Unlike Errors and Sessions it works in the demo.
- **Three segments, no filters.** Running (the default), Done and Drafts. No tags, created-by or sort controls. The
  shared search field filters the loaded rows by name and flag key at once, and asks the server with `search=` only
  when the loaded pages do not hold the whole segment.
- **Running includes paused and frozen.** The server's `running` excludes them, so the segment reads `running`,
  `paused` and `exposure_frozen` at the same offset and merges them. A paused row says Paused.
- **Rows read their results lazily.** Names and meta show at once from the list call; each visible row then reads the
  detail and the stored results, two at a time, behind a row-shaped placeholder. The list never starts a
  recalculation.
- **Running order: a decision first.** A significant primary result or a reached sample target sorts to the top, then
  a headline that changed since the last look on this phone, then the newest launch. Done sorts by end date, Drafts by
  creation date. Rows sort when the visible lines settle, not on each line that lands, so a row moves at most once.
- **"Changed" is device-local.** The first headline seen on this phone is the baseline; opening the experiment marks
  the current one seen. The memory goes with the session.
- **"Days to target" uses the saved estimate.** The row projects the pace so far onto the list's
  `recommended_sample_size`; the detail reads `running_time_target/` for the exact number. A third read per row was not
  worth it.
- **Drafts carry their own Launch button**, which opens the same confirmation sheet as the draft screen.

### Experiment screen

- **Pull is the only refresh.** As on the issue screen: no refresh button and no menu item. On a live experiment the
  pull starts a recalculation and the status card counts the metrics as they finish, polling every 5 s while focused
  for up to 2 min, the Summarize cadence. After that it says "Still working · pull again to check" and keeps the old
  results. A 429 inside the server's five-minute window re-reads the stored results and counts down `Retry-After`.
  Complete, draft and too-old experiments only re-read. A run someone else started shows its progress too.
- **The status card names the run, not the action.** "Results from 02:00 · 5 h ago · daily run", with a green, amber
  (6 h) or red (12 h) dot. "Your refresh" only for a run this phone started; the API returns no trigger, so a stored
  recalculation run from elsewhere has no source label.
- **Every number explains itself.** Each cell and each column label opens "About this number"; a column label explains
  the leader. The copy follows the method: chance to win and a credible interval for Bayesian, a p-value and a
  confidence interval for Frequentist, with the configured level and cut-off rather than a fixed 95%.
- **Significance is explained by the rule the server applies.** A Bayesian variant is significant when its chance to
  win passes the level either way (`is_decisive`), which can happen while the credible interval still crosses 0. The
  prototype's "the whole range is above 0" was true only for Frequentist results, so the Bayesian row says "chance to
  win is above 95%" instead.
- **The change is the web's midpoint.** "The best estimate is that start-trial's conversion rate is 12.4% higher",
  not "is 12.4% higher", because the number is the middle of the interval, not an observed ratio.
- **One axis per card.** The interval bars of a card share the widest end, rounded up to 5%, so bars compare at a
  glance. Green and red only when the whole interval sits on one side of 0.
- **Secondary metrics start collapsed.** They come in the same read, so opening them costs nothing.
- **Watching replaces the web row on a launch under 2 h old.** Stored results and the exposure query re-read every
  60 s while focused; the bars are the totals of this visit's reads. The "Notify me" toggle waits for a backend push.
- **The conclusion card has no author.** The API stores `conclusion_comment` without who wrote it, so the card shows
  the note alone. What shipped reads from the flag: a variant at 100% of the split, to all users when the first release
  condition is 100% without filters.
- **Drafts are read-only.** What it measures, the variants with their notes and split, and the audience as a count of
  release conditions. Property names stay on the web.

### Experiment actions

- **One finish sheet, two presets.** The web has one End experiment modal, so Ship and End open the same sheet. Ship
  picks the leader, the experiment population and Won; End picks no variant and the conclusion the results suggest.
  The title follows the preset; the variant can change either way, and the button says what happens ("Ship
  start-trial" or "End experiment"). With no variant the app calls `end/`, otherwise `ship_variant/`.
- **The web's modal in full, with its words.** Variant to keep with None, the two release options, all five
  conclusions with a "Suggested by the results" tag, the comment, the cleanup PR, the frozen and already-at-100%
  banners and the flag line. The button stays disabled with the web's reasons in the web's order. "Roll out to all
  users" gets no second confirmation, as on the web.
- **"Leading" only for a variant ahead in the good direction.** The prototype tagged a significantly worse variant
  too; the tag would read as a recommendation.
- **No optimistic change for launch, ship and end.** The sheet shows the wait, and a 409 means nothing changed, so
  there is nothing to roll back. Pause, resume, archive and the conclusion edit change the screen at once and roll
  back when the server refuses. No Undo after a ship or end: the flag was rewritten.
- **A 409 on ship turns the sheet into "Needs approval".** The screen remembers the request for the session and the
  detail shows "Waiting for approval" (`PendingApprovalBanner`), because no read within the app's scopes lists a
  flag's open change requests. A `change_request_pending` 409 says a request is already waiting instead of sent.
  Launch turns the flag on through the same gate: its 409 turns the launch sheet, on the detail and on the list, into
  "Needs approval", and the experiment stays a draft until someone approves and it is launched again. A 409 on pause
  or resume shows a "Change request sent" or "Change request already waiting" toast.
- **The cleanup target loads when the sheet opens**, not with the screen, like the web. Ticked before it arrives, the
  button waits. The row hides when the OAuth grant lacks `task:write`. With several repositories the sheet asks for
  one; the web's "Use this repository for all experiments in this project" is left out because it needs
  `project:write`.
- **Rare verbs live in More and confirm in a sheet.** Pause and Resume while live (Resume is also in the bar while
  paused), Edit conclusion and Archive once complete. Archive keeps the flag as it is.
- **A group-aggregated flag says "groups".** The web names the group type; the app does not read group types.
- **Toasts fit one line**: "Shipped start-trial", "Experiment ended", "Experiment launched", "Experiment paused",
  "Conclusion saved", "Experiment archived", "Change request sent". A cleanup PR adds "· cleanup PR started" only when
  the response carries `flag_cleanup_task_id`.
