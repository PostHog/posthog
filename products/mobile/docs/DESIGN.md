# Design

The design handoff (README, prototype and reference screenshots) is the spec.
This file records how it maps to React Native.

## App icon

On iOS, the Icon Composer bundles in `assets/` keep the background and hedgehog on separate layers.
Default uses the color mark on white. Dark uses the white square logomark on a dark fill.
Clear and Tinted use the monochrome mark with the system's glass and tint effects. Dev and Preview add
their labels on a separate layer. Preview all four appearances on the iOS Home Screen when
changing the icon. [Apple's Icon Composer guide](https://developer.apple.com/documentation/xcode/creating-your-app-icon-using-icon-composer)

Android adaptive icon layers use a 108dp canvas, with a central 72dp viewport and a 66dp safe circle.
`plugins/withAndroidAdaptiveIconInsets.js` adds a proportional 18dp inset on every side during
prebuild, so the hedgehog and the DEV or PREVIEW label fit inside launcher masks. The inset
applies to both regular and round adaptive icons for all three build variants.

Keep the 1024px source images at their existing scale; the plugin supplies Android's extra
spacing. Icon changes need a new native build and cannot ship through an over-the-air update.
See [Android's adaptive icon guidelines](https://developer.android.com/develop/ui/compose/system/icon_design_adaptive).

## Splash and in-app branding

The native splash follows the device appearance. The animated splash and in-app logos
use the app's Appearance setting. Light uses the gradient artwork. Dark uses the
[official white artwork](https://brand.posthog.com/logo) for the logomark and landscape logo.
The checked-in artwork comes from `@posthog/brand`. With `rsvg-convert` installed, run
`pnpm brand:generate app` from `products/mobile` to refresh the in-app SVGs and dark splash PNG.

## Tokens

The app follows the device's light or dark setting unless the Appearance setting in Settings picks Light or Dark; `useColorSchemeName` combines that override (`appearanceStore`) with the device scheme.
`app.config.ts` sets `userInterfaceStyle: 'automatic'` and a dark splash, which take effect only after a native rebuild.
Scheme-independent values live in `src/ui/tokens.ts`. Colors and everything derived from them live in `src/ui/theme.ts`.

- `lightColors`, `darkColors`: every color in the handoff, named by role (`ink`, `muted`, `secondary`, `tertiary`,
  `border`, `hairline`, `rowDivider`, `sunken`, `pressed`, `background`, `orange`, `blue`, ...),
  plus the scrims and the overlays used on the accent button. Both palettes have the same keys.
  The dark palette follows the web app's dark theme: cool dark neutrals, light text, amber accent.
- Roles that were all white in the light handoff have their own tokens, because they differ in dark:
  `surface` for cards, pills, sheets, floating cards, text fields and menus;
  `onInk` for text and icons on an `ink` fill; `onAccent` for text and icons on an `accent` fill.
  `white` is literal white in both schemes, only for text on a fixed color, such as avatar initials.
- `accent` (`accentHover` when pressed) fills the primary call to action: Sign in, Hand off, Send a decision.
  `orange` stays for warnings, failures, destructive actions, the P0/P1 priority and the report `alert` accent.
- Some roles shared `border` or `ink` in light but need their own value in dark:
  `switchOn`/`switchOff` for switch tracks (the thumb is literal `white`), `control` for unselected radio and checkbox
  rings, `disabledFill`/`onDisabled` for a disabled primary button and its label, `barNeutral` for single-series bars
  and `terminalBorder` for the code card outline (transparent in light).
- `useTheme()` returns the current `Theme`: `colors`, `shadows`, `avatarPalette`, `accentColor` (keyed by the report
  `Accent`: `alert` orange, `opportunity` blue, `resolved` ink), `swipeColors`, `chartPalette` and
  `previousPeriodColor`. `useColors()` returns only `colors`. `useColorSchemeName()` reads the device setting;
  an unknown setting counts as light.
- `createStyles(({ colors, shadows }) => ({ ... }))` replaces `StyleSheet.create` for any sheet that uses a color or a
  shadow. Call it at module level; it returns a `useStyles` hook that builds the sheet once per scheme. The factory
  must be pure. Code outside a component (a helper, a pure function) takes `ThemeColors` or the `Theme` as a
  parameter, or a sheet typed `ReturnType<typeof useStyles>`, and the component passes it in.
- Inline colors (`color`, `tintColor`, `stroke`, `placeholderTextColor`) come from `useTheme()` in the component.
  `BlurEdge` tints, `keyboardAppearance`, `StatusBar`, `ActivityIndicator` and `RefreshControl` follow the scheme.
- `environmentRibbonColors` (in `tokens.ts`) are brand bands and stay the same in both schemes.
- `type`: the type scale. React Native letter spacing is in points, so `letterSpacing(size, em)`
  converts the handoff's em values per size. Text without an explicit line height uses the
  prototype's root line height of 1.4 (`lineHeight(size)`).
- `fonts.mono`: Menlo on iOS, `monospace` on Android, the handoff's CSS stack on web.
  Everything else uses the system font.
- `iconSizes`: 24pt for navigation and list tiles, 20pt for action buttons, search fields and
  selection marks, 16pt for inline status glyphs, 14pt for compact chip accessories, and 28pt
  for empty-state illustrations. Use the role's token at the call site instead of a glyph's default size.
- `space` (keyed by value, `space[14]`), `radii`, `layout` (gutters, 44pt tap target, and the
  prototype frame's 54pt status bar and 34pt home indicator).
- `shadows` (on the `Theme`): `shadow*` props plus Android `elevation` on native (radius is half the CSS blur);
  the exact CSS `boxShadow` on web. Dark shadows are black and stronger.
  `boxShadow(name, scheme)` gives the same shadow as a CSS `boxShadow` on every platform, for a view without a fill.
- `motion`: 180ms fades, 200ms sheets and chevron, 220ms floating cards, with the handoff's
  bezier curves. `usePresence` sets every duration to 0 when reduce motion is on.
- `inputReset`, `prettyWrap`: web-only fixes, see below.

## Proportions

Body text, picker labels, menu rows and text inputs use 16pt. Sheet titles use 18pt, including
the Assignee and Project floating cards. Screen titles (28pt), report headlines (22pt),
empty-state headings (20pt), secondary text (13–15pt) and chart values keep their hierarchy.
The same action uses the same icon size across menus and report controls. List tiles and
navigation use larger glyphs; inline metadata and chip accessories use smaller ones.
The unassigned avatar occupies the same 32pt column as a person's avatar in the Assignee card.
Sizing a glyph does not change its button's tap target, which stays at least 44pt including hit slop.

Views, Chats and browse lists use the shared `SearchField`.
Its 16pt input has an explicit 20pt line height, centered vertically without Android font padding, so placeholder and entered text keep the same alignment across screens.

## Reading handoff values

- **Box sizing.** The prototype's `div`s use CSS `content-box`, so a `height` or `min-height`
  excludes padding and border. React Native is always border-box. Where the two differ, the code
  uses the rendered size and says so in a comment: inbox rows render 71pt (44pt content), icon
  tiles 40pt, the bottom nav pill 64pt, the Chat button 56pt, the Back chip and Prev/Next pill
  46pt, the action pill 54pt, the hand-off agent row 78pt,
  @-mention rows 56pt, the mention popover 274pt max, and the nav menu 75% of the width plus 22pt.
  `button` elements in the prototype are border-box, so their sizes carry over unchanged.
- **Safe areas.** Top and bottom paddings in the handoff include the prototype's status bar
  (54pt) and home indicator (34pt). `topOffset(insets, designTop)` and
  `bottomOffset(insets, designBottom)` swap those for the device's insets. The web build has no
  insets, so `useScreenInsets` uses the prototype's values there.
  A minimum 12pt top inset keeps floating controls away from the edge when the native status area moves to a side.
- **Page titles.** Pushed pages share a 46pt navigation row and a 20pt gap before their title block.
  Their header backdrop ends 8pt after the navigation row. `screenLayout` supplies these offsets to every page.
  As the title scrolls under navigation, `ScreenChrome` fades in a smaller copy centered between the controls.
  The title truncates before either control and stays out of the accessibility tree; the content title remains the heading.
  This pattern covers Settings, browse lists, dashboards, insights, web analytics, scrollable full-screen charts,
  Errors, issues, Sessions, recordings, reports and full reports. Tab titles stay in their shared navigation row.
- **Header backdrop.** Tab, pushed-page and chat headers use `HeaderBackdrop` with blur intensity 26.6 and the theme's existing tint. Blur and tint remain visible from the lower edge, gain strength through the upper half, and reach full strength at the top. Tab backdrops end just below the logo and title; status lines and controls do not extend them.
  `ScreenBlur` keeps each screen's content inside an Android `BlurTargetView` and its header outside that target.
  Reports and chat bodies can pass their existing target explicitly. Loading, empty and error states retain the same backdrop.
- **Text wrapping.** The prototype sets `text-wrap: pretty`. iOS gets the same behavior from
  `lineBreakStrategyIOS="standard"`, and web from the CSS property (`prettyWrap`).
  Android wraps greedily.

## Adaptive layouts

Layout follows the space in the current window, including independent left and right safe areas.
It does not identify devices by name or assume that an iPhone always has compact width.
The native build supports rotation; iOS builds use Xcode 27.1 for the full Duo display.

- A window at least 480pt tall keeps the inbox beside the selected report when the list has 300pt and the report has at least 440pt.
  Before selection, the detail area asks the person to choose a report. Opening the device does not mark a report read.
- Folding or entering a narrow Split View hides the inbox pane without remounting the selected report or its sheets.
  The expanded inbox shows the same filters and actions as the main inbox and initially reveals the selected report.
  It retries the reveal as rows are measured, and stops if the reader starts scrolling.
  Both inbox lists prefetch reports as rows become visible, including rows beyond the initial prefetch window.
  The report's inbox pane only prefetches while it is visible and its screen is focused.
- iOS follows the system's vertical-bar signal. When the rail is active, native tabs and stack toolbar buttons occupy it.
  Subscribe to Expo's initial edge event; its synchronous edge getter can deadlock React's event beat during startup.
  They use raster copies of the existing app glyphs, icon-only tab labels, and a distinct Chat action.
  Tapping the selected tab in the floating bar or custom rail scrolls its list to the top. Switching tabs preserves the list position.
  Without a vertical rail, the native tab bar is hidden and the existing floating pill and Chat button remain.
  Native header options reset when the vertical system rail disappears.
  Navigation pin toasts and Undo live above the native tab host so tab visibility changes preserve them.
  The iOS navigator stays mounted across these transitions. Android retains its existing custom navigation.
  Page titles, the logomark, and header backgrounds keep the app's original styling in every pose.
  The tab header is visible through the native toolbar when its controls appear across the top. Tabs start with the
  available safe-area width and animate later width changes, following the system's Reduce Motion setting.
  Native tabs measure the safe content width and read fold positions inside the tab viewport.
  Regenerate native glyph images from their SVG components with `node scripts/make-navigation-icons.mjs` (`rsvg-convert` required).
  The generator centers the narrow Back chevron on the square toolbar image at its original scale.
- Active division regions determine the inbox and report boundary, including a horizontal fold. If the panes are too small for a pair, the report stays inside the detail pane. Each pane must have enough
  reading space; a narrow window keeps one report instance. A flat display uses the normal width-based split.
  Pushed screens translate window-level regions into safe content coordinates to keep the fold stable during navigation transitions.
- Paired reports keep their heading in the detail pane, leaving the inbox heading clear.
- Reports keep their contextual Chat action; their navigation bar does not add a second compose button.
  The report action bar stays in the page layout when the keyboard opens or the window rotates.
  With a navigation rail beside native side chrome, its bottom gutter is 16pt; phone layouts retain their bottom safe-area spacing.
- Chat keeps a centered reading column up to 720pt wide. Resizing keeps the session, composer, queued messages and draft mounted.
  Short landscape windows put the input and composer controls on one row, with a smaller header.
  Empty-state suggestions scroll above the composer; Android keeps the app visible while editing instead of opening a full-screen editor.
- Sign-in keeps its form within 600pt, and Settings uses the same 720pt reading width as chat.
- Consecutive chart or number pins can share a row when each has enough width. Recent and Browse remain lists.
  The first visible pin anchors the list when its columns change; chart tooltips can close as their canvases resize.
  The chosen pin stays anchored through deferred row measurements until the user scrolls.
- Sheets have a bounded width on expanded windows. Their height follows their current scene, including rotation and Split View.
  Sheet contents receive that pane’s dimensions and shrink their scroll areas to keep controls reachable.
  Their floating presentation uses a safe pane, even when opened from a narrow report list. Active folds and occlusions keep sheets and picker cards on one side without resetting their form state.
  Floating sheets subtract their bottom margin from the available height so their top stays below the safe area.
  Resolve and Dismiss resize above the keyboard; their headings scroll with the form in short windows while Confirm stays visible.
  Assignee and Project cards cap their width at 600pt; navigation menus cap at 400pt.
  The Project card's Add account button shows only its plus in the compact layout and whenever the measured title row has no room for the label, such as on a narrow phone with large text.
  Android Back dismisses the top sheet or card on the focused screen before navigating away from that page.
  Native rail actions switch to Close while an overlay is open, and native tabs are disabled.
  Row menus convert window measurements into overlay coordinates
  and close when their measured frame or reserved regions change, so a stale anchor cannot survive rotation.
- Full-screen charts use the space remaining below the title and above the safe bottom edge, including short landscape phones.

## Liquid Glass

On iOS 26 and later, the More menu (`NavMenu`) and the Project card (`ProjectSheet`) draw on Liquid Glass from `expo-glass-effect`.
They are the control layer that floats over content. Apple keeps glass off content lists, so the Settings screen and its rows, the sheets and the other `FloatingCard` menus stay solid.

- A card opts in with `glass={useLiquidGlass()}`. The hook is true only where the system has glass (`isLiquidGlassAvailable()` and `isGlassEffectAPIAvailable()`) and neither Reduce Transparency nor Increase Contrast is on.
  It follows both settings while the app runs. Everywhere else, including Android, web and iOS before 26, the card is the solid card.
- The glass is the untinted `regular` material in the app's color scheme, which can differ from the system's. Its blur keeps the card's text, icons, avatars and the orange destructive color readable over Home, Inbox and Views in light and dark.
- UIKit drops the glass under a parent with an opacity below 1. So the glass card scales and drops like the solid card, its content fades, and the glass materializes and dematerializes on its own over the same 220ms. With reduced motion, all three are instant.
- The scrim is `scrimGlass`, 30% instead of the 72% of `scrimLight`, so the glass has content to refract. A tap outside the card and Android Back still close it.
- The glass draws the card's edge, so the card drops its hairline border. Its `floatingSheet` shadow is a `boxShadow`, which React Native draws outside the card only. A layer shadow on a view without a fill would also darken the glass from behind. Radius and width rules do not change.
- The card provides `GlassSurfaceContext`, so the components on it get `glassThemes`. These replace `surface`, `sunken`, `background`, `hairline` and `border` with translucent values, after the iOS system fills, so search fields, chips, buttons, pressed rows and dividers do not cover the glass like patches. Text and accent colors keep their values.
  The component that renders the card is outside the context, so it passes the same flag: `useStyles(glass)` and `useTheme(glass)`.
- `expo-router` depends on the same native module, so the direct dependency does not change the native fingerprint.

## Component inventory

`features/chat/ChatErrorNotice.tsx` provides a bordered, wrapping error message with a screen-reader alert and 44pt Dismiss button.
Optional recovery actions sit below the message and wrap on narrow screens.

| Component                             | File                                                       | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| ------------------------------------- | ---------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Pressable44`                         | `ui/Pressable44.tsx`                                       | Default 6pt hit slop so 34pt visuals reach 44pt; pressed and hover background; optional haptic                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `PillControl`                         | `ui/PillControl.tsx`                                       | White bordered pill for icon buttons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `SegmentedPill`                       | `ui/SegmentedPill.tsx`                                     | Equal segments with inset dividers; `raised` adds the chip shadow; `selected` state                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `IconTile`                            | `ui/IconTile.tsx`                                          | Source icon tile, muted for resolved, dismissed, or snoozed reports                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `Avatar`                              | `ui/Avatar.tsx`                                            | Initials on a palette color picked from a seed                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `AccountAvatar`, `RegionChip`         | `features/accounts/`                                       | An account's `Avatar`, seeded by its key so one login keeps its color (a neutral person glyph before its details load); a 20pt chip with "US", "EU" or the self-hosted host in mono, which truncates                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `AccountIdentity`                     | `features/accounts/AccountIdentity.tsx`                    | Avatar, email and region chip, with an optional status after the chip that wraps to its own line. `compact` (28pt avatar) heads a Project card section, `regular` (36pt) is a Settings or switch row, `large` (44pt) heads the session-ended card                                                                                                                                                                                                                                                                                                                                                                                   |
| `AddAccountRow`                       | `features/accounts/AddAccountRow.tsx`                      | The Add account row with a dashed plus circle, at the end of the Accounts or Account group in Settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `AddAccountButton`                    | `features/accounts/AddAccountButton.tsx`                   | Add account in the Project card's title row, with the close button's 44pt height and fill: a pill with a plus and the label, or a circle with only the plus when the measured row has no room for the label                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `AccountActionButton`                 | `features/accounts/AccountActionButton.tsx`                | The 32pt bordered button beside an account: Sign in again, Sign out, Try again                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `MonoText`, `Eyebrow`, `Dot`          | `ui/`                                                      | Mono text, uppercase label with optional dot, colored dot                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `Scrim`                               | `ui/Scrim.tsx`                                             | Fades with the overlay; optional tap to close                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `BottomSheet`                         | `ui/BottomSheet.tsx`                                       | Grabber, radius 22, slides up 200ms, closes on scrim tap or a downward drag. An optional `scrollGesture` makes a drag that starts on an inner list scroll it instead                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `HandoffOptionRows`                   | `features/handoff/HandoffOptionRows.tsx`                   | White bordered group of 48pt rows in the hand-off sheet: muted label, right-aligned bold value with an optional tertiary second line, chevron                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `SheetPageHeader`                     | `features/handoff/SheetPageHeader.tsx`                     | 44pt round back button and sheet title for a page that replaces the sheet's content                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `ModelPage`, `ModePage`, `BranchPage` | `features/handoff/`                                        | Hand-off option pages; the chat's options sheet hosts Model and Mode too, so they take the options and pick callbacks as props. Model: "Reasoning" effort pills (ink fill for the picked or known default effort), then models under "Claude Code" and "Codex" eyebrows with the cost multiplier; the selected model, including an untouched default, has a tinted row, bold label and check. The list is capped at 42% of the window and scrolls without closing the sheet, followed by "Reset to default". Mode: label and description rows. Branch: bordered text field that lifts with the keyboard, one note and a Done button |
| `Composer` chips                      | `features/chat/Composer.tsx`                               | After `@`: a Model chip ("Default", or the pinned model without its "Claude" prefix and the effort, such as "Opus 5.5 · High") and a Mode chip ("Auto" by default). 32pt bordered pills with a chevron that reach 44pt through the hit slop, shrink and truncate to one line on a narrow phone, and dim while the agent works, the history loads, a send is in flight or a decision waits. On an open chat they start from the run's own model and mode, and the Model page lists only the run's harness                                                                                                                            |
| `ChatOptionsSheet`                    | `features/chat/ChatOptionsSheet.tsx`                       | `BottomSheet` over the chat that hosts `ModelPage` or `ModePage` for the chat's own options. The back button closes it, and a mode pick closes it. It draws inline, because the chat route is a native modal outside the overlay host                                                                                                                                                                                                                                                                                                                                                                                               |
| `FloatingCard`                        | `ui/FloatingCard.tsx`                                      | Radius 28 card, scales from 0.92 and drops 6pt, 220ms emphasized curve. `glass` draws it on Liquid Glass, see [Liquid Glass](#liquid-glass)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `HeaderMenu`                          | `features/views/screen/HeaderMenu.tsx`                     | The More menu of a pushed screen (Sessions and Errors lists, issue, session): a `FloatingCard` under the chrome's More pill with `MenuItem` rows and a trailing glyph                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `MetricChart`                         | `ui/chart/MetricChart.tsx`                                 | Line or bar chart on Skia (victory-native). The y axis floats for lines and starts at zero for bars. Hairline gridlines, 11pt mono ticks. Tap or drag to scrub, with a selection haptic and a tooltip that stays after release. 144pt high by default                                                                                                                                                                                                                                                                                                                                                                               |
| `ObservationCard`                     | `features/report/metrics/ObservationCard.tsx`              | White card: "Observation" eyebrow, title, caption, 28pt mono value, chart, then the window and filter count with Open insight                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `ImpactMetrics`                       | `features/report/metrics/ImpactMetrics.tsx`                | "Impact" eyebrow over a two-column grid of tiles: 20pt mono value, title, and the window or measured time. A tile with a link opens the insight                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ReportCharts`                        | `features/report/metrics/ReportCharts.tsx`                 | "Charts" eyebrow over one card per chart: title, caption, the chart when the app can draw it, and Open insight                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ReportContextMenu`                   | `features/inbox/ReportContextMenu.tsx`                     | Inbox row long-press menu on `FloatingCard`; nav menu width; opens 8pt below the row, or above it when the bottom bar is in the way (`contextMenuPlacement.ts`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ReportMeta`                          | `features/report/ReportMeta.tsx`                           | `ReportByline` under the headline, above the lede, then the Owner and Priority chips: 32pt bordered pills with a chevron that open the Assignee card and the Priority sheet. No owner shows a dashed orange circle and "Assign"; P0 and P1 color their code orange                                                                                                                                                                                                                                                                                                                                                                  |
| `ReportByline`, `HeadlineTitle`       | `features/report/`                                         | The byline (source glyph and label · "Since …") and the 22pt headline with its number in the accent color, shared by the report screen and the full report                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `TextLinkRow`                         | `features/report/TextLinkRow.tsx`                          | Quiet 15pt ink link with a 14pt secondary chevron, or the external-link mark when it opens the browser. 32pt tall, so the hit slop reaches 44pt. No button chrome                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `ReportMarkdown`                      | `features/report/details/ReportMarkdown.tsx`               | The full report's markdown, on the shared parser in `lib/markdownIt.ts`. `summary` is 16pt ink with 17pt headings (`type.sectionHeader`); `signal` is 15pt. Fenced blocks are `MonoBlock`s, images are dropped, and `[label](chart:id)` reads as its label (`chartRefs.ts`)                                                                                                                                                                                                                                                                                                                                                         |
| `MonoBlock`, `SignalCard`             | `features/report/details/`                                 | A fenced block on the trace's dark card (`type.mono`); a white bordered card per signal: source glyph, label, time and ticket number, then the content and Watch session                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `Sparkline`                           | `ui/chart/Sparkline.tsx`                                   | SVG trend line for Number and Chart pins. The scale is not zero-based                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `SparkBars`                           | `ui/chart/SparkBars.tsx`                                   | Zero-based SVG bars for the Errors cards and the issue chart. Each chart scales to its own peak                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `OptionCard`                          | `ui/OptionCard.tsx`                                        | A sheet's single-choice rows with an icon and a check. The Inbox sort and the Errors sort use it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `TimelineItem`, `RichText`            | `ui/`                                                      | Activity entry with node, connector, `**bold**` text, via chip and time                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `FadeEdge`                            | `ui/FadeEdge.tsx`                                          | SVG gradient behind floating chrome (no gradient dependency)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `BlurEdge`                            | `ui/BlurEdge.tsx`                                          | Masked blur of the content under floating top chrome                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `BackChip`                            | `ui/BackChip.tsx`                                          | Report and Settings back button                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `EnvironmentRibbon`                   | `ui/EnvironmentRibbon.tsx`                                 | 28pt band above the sign-in logo and under the Settings title: amber for dev builds, purple for preview builds, red for a store build on a host that is not PostHog Cloud. Hidden in a store build on Cloud. Colors in `environmentRibbonColors`, text from `environmentBadge()`                                                                                                                                                                                                                                                                                                                                                    |
| `StateView`, `LoadingView`            | `ui/StateView.tsx`                                         | Empty and error screens with a next action, or a disabled action with its reason; loading spinner                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `PostHogLogomark`, `PostHogLogo`      | `ui/icons/PostHogLogomark.tsx`, `ui/icons/PostHogLogo.tsx` | Brand logomark and landscape lockup as SVG, sized by `height`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Icons                                 | `ui/icons/*.tsx`                                           | One component per glyph, ported from the prototype's SVG paths                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

Sheets with multiple pages can pass a `dragResetKey` to `BottomSheet` so it resets its position when the visible page changes.
In Live filters, dragging down from an editor returns to the filter list with the current draft and the Apply filters button in view.

## Screens and states

- **Splash**: the centered gradient logomark hops in a ripple, with the head first and the three colored spikes following.
  It uses a gentle 720ms hop every 1.4 seconds, with 45ms between parts and a smooth start and landing.
  All four parts share one animation clock, and the logo stays still with reduced motion enabled.
  The native launch screen fades into this animation once the animated splash lays out.
  The splash stays above the app until the session is ready and, when the app opens on the inbox, until the inbox loads, with an eight-second timeout.
- **Tabs header** (`features/tabs/TabsHeader.tsx`): Home, Inbox, Chats and Views share one header that the
  tabs layout draws once, like the bottom bar. Home is titled "Live", after the screen it shows.
  Home's metrics card and the Chats and Views search fields start at the same position, 4pt below the shared content offset.
  The logomark and the tab's title sit at the same spot on every tab, 7.5pt inside the content gutter.
  This puts the logomark halfway between the Home metrics card's outer edge and its text.
  The pill on the right holds More on every tab, and a filter button left of it on a tab that
  publishes one (the Inbox), or a Pause or Resume button on Home; Views in Edit pins swaps the pill for Done. Pull to refresh is the only manual
  refresh, so the header has no refresh button. A tab may add a status line under the title (Views does); it
  and the refresh hint are absolutely positioned, so they never move the title row. Each screen publishes its
  refresh hint, status line, filter button, Pause button and menu rows to its own slot in `tabHeaderStore` with `useTabHeader`, and the header reads the focused tab's slot.
  The logomark plays the splash's hop while the focused Inbox, Chats or Views page refreshes, including pull-to-refresh and automatic refreshes.
  It finishes its current hop when refreshing ends and stays still with reduced motion enabled.
- **Inbox**: rows (source · `#123` PR tag when the report has a PR, green when open, purple when merged, gray otherwise · time),
  pull to refresh, floating nav pill (Home, Inbox selected, Chats, Views) and the Chat button.
  The Inbox slot has an 8pt blue dot while the loaded list has an unread report.
  The native rail uses a light or dark icon image with the same 8pt dot and a clear gap around it.
  The dot fits inside the 24pt icon, so the system does not set its size as a tab badge.
  Chats in the pill opens the Chats
  screen; the Chat button opens a new chat sheet. A long press on a row (or the screen
  reader's "Show report actions") opens a menu with Hand off to the saved agent (PostHog,
  Claude Code or Codex), Reassign, Resolve, Dismiss, Chat and Mark as read (for an unread report) or Mark as unread.
  A full swipe on a row changes its read state: swipe right past 30% of the row marks the report read (blue),
  swipe left marks it unread (ink). Both directions always play, and a swipe toward the state the row already has
  only plays the animation. Screen readers get the same change as a "Mark as read" or "Mark as unread" row action.
  Unread reports have a bold title and an 8pt blue dot at the right. Read reports use a regular-weight title
  without the dot. Resolved, dismissed, and snoozed reports keep their muted styling.
  Hand off uses the same eligibility rules and saved destination as the report's hand-off button;
  it waits for report details, blocks repeat taps while pending and keeps failures in the menu for retry.
  A report with a pull request shows View PR (with an external-link mark, it opens the browser) in
  place of Hand off, from the first frame: the inbox list payload carries the PR URL, so the menu
  does not wait for report details.
  The other actions work like the report's action pill, without leaving the inbox.
  The header's filter button opens the Filter and sort sheet (`InboxFilterSheet`). Sort by is one outlined white card of 56pt rows with a leading icon and hairline dividers; the selected row has a gray fill and a check mark.
  Created is a `SegmentedPill` (Any, 24h, 3d, 7d, 14d), and Sources are wrapping chips with a checkbox, outlined in ink when on. The list fades out at the bottom of the sheet.
  A choice applies at once, Clear resets them all, and a blue dot on the button shows that a filter or sort is on.
  Loading, empty, "No reports match these filters" (with Clear filters) and error states are separate screens.
- **Chats**: the mobile port of the web app's Chats pane. A search field above the list filters titles on the device. Rows are grouped
  under day labels (Today, Yesterday, a weekday, a date, Earlier) and use the inbox row geometry:
  a chat bubble tile for a PostHog AI chat, a branch tile for a report hand-off or another session,
  and an origin label, a status dot and the time under the title. A row opens the chat sheet on that
  task: the agent's thread, its PR card, and a pending decision above the composer. The nav pill
  shows Chats selected. Loading, error, empty and "No matches" are separate screens.
- **Nav menu** (More in the tabs header): project and organization names (opens Switch project), then on Home a section with
  Open on web and on Views a section with Edit pins, then Settings and Sign out.
  With two or more accounts a 22pt avatar of the active account leads the project name.
  Sign out confirms in place and names the account (see Accounts below); with two or more accounts, "Sign out of all accounts" under the buttons swaps in a confirmation for every account.
- **Report**: top chrome, headline, the byline with the Owner and Priority chips (`ReportMeta`), lede,
  "Read the full report" (only when there is a summary or a signal), evidence (trace, quotes, replay), facts,
  the observation card, impact tiles, charts, activity, and the action bar.
  The report and full report wrap their scrolling content in `BlurTargetView` and pass its ref to the top chrome.
  Android uses this target to blur content behind the header; iOS uses its native background blur.
- **Full report** (`report/[id]/details`): top chrome with Back only and the headline as its scroll title,
  a "Full report" eyebrow, the headline and the byline, the whole summary, then "Signals" with a count and one card per
  signal, newest first, and "Open in PostHog" at the end (hidden in demo mode).
  Charts stay on the report screen, so the summary's chart references read as their labels and a paragraph of references only is dropped.
  Loading, "Couldn't load this report" with Try again, and "This report has no more detail yet." are separate states.
- **Action bar** (`actionBarStateFor`): execution, attention and PR availability are independent.
  Execution distinguishes unclaimed, starting, working, idle, reconnecting, unavailable, failed,
  canceled, completed and unknown. A claim names the owner without claiming they are running.
  Only a structured pending input produces the compact Needs your answer row. Read question
  opens a bounded decision sheet with the full question, choices and a typed-answer field;
  turn completion is idle.
  A known PR stays visible during every execution state, with its draft/open/merged/closed/unknown
  state. View PR opens GitHub and View task activity opens the implementation chat. Several PRs
  use a compact selector opening the Pull requests sheet. Selected-PR checks distinguish checking,
  passing, failing, pending, no checks and unavailable, with the local fetch time. A dot beside the
  check label is green for passing, red for failing, amber for pending or unavailable, blue while
  checking, and gray when no checks are reported. The label stays visible alongside the color.
  The footer promotes one suggested action and groups the remaining suggestions and report controls in
  a menu with the project switcher's up/down chevron. The first prompt uses a neutral fill when hand-off is
  available. Otherwise the suggested action uses the primary accent. The round Chat button on the right
  opens report discussion and uses the same compose icon as the tabs' Chat button.
  Resolve and Dismiss open a sheet with the web
  inbox's reasons and an optional note, and after a confirmed verdict the screen goes back to the inbox.
  A 409 from the server (the report's status cannot take that verdict) stays in the sheet as an error. Undo is a separate action while an answer is in flight. Transient tool text
  clears when a turn is idle or terminal and stays on one truncated line while active.
- **Assignee card**: loads the latest complete reviewer assignment, including when it is older than the first page of activity. On the report screen, opening it shows loading until that assignment is known, or an error with a retry action if the read fails. Search and unsaved selections stay in place while the report refreshes. Closing and reopening starts from the current assignment.
- **Overlays**: hand-off sheet, Resolve and Dismiss sheets (`VerdictSheet`), Assignee card, Priority sheet (P0 to P4),
  Switch project card (recent projects, search by project or organization, an organization browser, and Add account before the close button in the title row; see Accounts for two or more accounts),
  chat sheet with @-mention popover, the Model and Mode chips, and the session thread. The chat sheet shares the sheets' grabber
  and drag-down dismissal (`useSheetDrag`), on its header only, so a drag never competes with the thread's scroll.
- **Sign-in**: the logo, form and account link are vertically centered in the safe area when there is room.
  On shorter displays, they sit as close to the middle as the Privacy policy and Terms links allow.
  The legal links sit at the bottom safe area, and the page scrolls when it needs more room, including with the keyboard open.
  Add mode (`/sign-in?mode=add`) puts a Cancel chip above the logo, at the Back chip's place, says "Add another account to this phone." and drops Try the demo.
  `reauth=<account key>` starts the form on that account's host, says which account signs in again, and drops the self-hosted switch and Create an account.
  "Your browser is still signed in to PostHog as …" replaces the error box when the browser returned an account already on the phone, with Open PostHog in the browser and Try again.
  After a private browser session (iOS), the box says "You signed in as …, and that account is already on this phone." and offers only Try again.
  After a shared browser session that asked for the server's account chooser (Android), the box says to try again and choose "Use a different account", and offers only Try again.
  After an expiry of a stored account the page is the session-ended card: the account (`AccountIdentity`, large), "Your session ended", Sign in again, "Or switch to" with the other accounts, and Sign out of this account, which confirms in the card.
- **Settings**: minimal, built from the same tokens. The large title scrolls with the content.
  A centered title fades into the navigation row as the large title scrolls out, using the shared page-title pattern.
  Groups run Start page, Project, Notifications, Appearance, Demo (dev builds), App, Account, Environment (internal builds), Legal, then Sign out.
  With two or more accounts (outside demo mode), Accounts comes first and Account goes, and the bottom button is "Sign out of all accounts".
  Accounts has one row per account (`AccountIdentity` with "Active" and a check, or orange "Sign in again"), a per-row Sign out that confirms inside the row, then Add account, and the footer "Only the active account sends push notifications to this phone."
  The Notifications footer then names the account the notifications come from. With one account, Account keeps its place and ends with Add account.
  Start page and Appearance use the same radio rows (`SettingsRadioRow`).
  The Project row shows the active project and organization and opens the same picker as More.
  The picker lists up to four recently opened projects of the active account, with a check on the active one.
  Appearance is Match system, Light or Dark, saved on the device; screens wait for it to load so they never paint in the wrong scheme.
  Start page picks the tab the app opens on (Home, Inbox, Chats or Views) and is saved on the device (`defaultPageStore`).
  Sign in also lands there, and so do Back on Settings or a view and closing the chat when there is no screen to go back to.
  Until the person picks one, the app opens Home.
  A start page that an earlier version saved as Inbox or Web analytics goes back to no choice once, and sends `mobile_default_page_migrated` (`from`, `to`),
  because that version saved Inbox on its own for every organization that approved AI.
  A saved Views stays: that version also saved Views on its own for organizations without AI approval, but most saved Views values were chosen in Settings.
- **Accounts** (`features/accounts/`, two or more accounts on the phone): the Project card lists every account's projects under an account header (`AccountIdentity`, compact): the active account first, then the others in the order they were added, with a hairline between them.
  Organization labels show only for an account with more than one organization, and the check marks only the active account's project.
  The card reaches down to 40pt above the bottom edge and its search field does not take focus, so the keyboard does not cover the headers; with one account it keeps its height of 59% of the window.
  Search covers every account; an account that needs a sign-in shows "Session ended" with Sign in again and no projects, and a search names it in a note instead.
  A project of another account switches to that account: its row shows a spinner and every row waits until the switch settles. A failed switch shows "Couldn't switch to …" with Try again under that account.
  Copy names an account by its email, plus the region in parentheses only when another account on the phone has the same email (`accountLabel`). Sign-out confirmations say what happens next: which account the app switches to, which account stays signed in, or that pushes stop.
  While a switch keeps the screens unmounted, the root layout shows the boot splash. The start page then confirms the switch with the shared toast on two lines: "Switched to {project}" and the account, "Added {account}" with the project, or "Signed out of {account}" with "Now using {account}".
- **Errors list** (`features/errors/ErrorsListScreen.tsx`): one body in two chromes. Pushed from the Views Browse
  row, it draws the Back chip and More over a 28pt "Errors" title and the "Most users first · updated 5m ago" line; as
  a pinned tab, the tabs header draws the title and that line. Under them sit the 24h and 7d `SegmentedPill` and the New,
  Spiking and Mine chips (ink fill when on; tapping the chip that is on clears it). On the pushed screen the caption
  opens the sort sheet (Most users, Most sessions, Most occurrences). Each issue is a card: the exception type with a
  New (orange outline) or Spiking (orange fill, up arrow) badge and the owner's avatar, the exception value in
  secondary text, occurrences as `SparkBars` (orange from the spike or the first occurrence), then Users, Sessions and
  Occurrences in compact counts. Zero sessions show "–". The list loads 15 issues per page with a Load more footer.
  Pull to refresh reloads the first page. Loading (card-shaped blocks), "Couldn't load your
  errors" with Try again, the empty state per filter with its next step ("Show the last 7 days", "Show all active
  issues"), the Views sign-in state for missing scopes, and a demo state are separate screens. New and Spiking show
  "No matches in loaded issues" while more pages remain. Pending spike reads show "Checking for spikes…"; failed
  reads offer Try again. More (pushed only)
  holds Pin to navigation or Unpin from navigation, with the Views toast and Undo, and Open on web.
- **Issue** (`features/errors/IssueScreen.tsx`): Back and More on the floating chrome. "Error · project" eyebrow,
  the status chip (the web's labels and colors: amber Active, green Resolved, red Suppressed) and the New or Spiking
  badge; the 22pt headline with the exception type in orange; a clock byline with first and last seen; the owner chip
  (dashed orange "Assign" when nobody owns it). Impact: the 24h and 7d segment, three tiles (users, sessions,
  occurrences in compact counts with a mono "last 24h"; "–" for zero sessions or a failed read), and a card with the
  window's `SparkBars` and the trend in a neutral pill ("↑ 45%"). Release: version, short commit, branch and library,
  with "First seen in this release" when the
  first and latest releases match. Where it breaks: the dark trace card from the report (exception, innermost in-app
  frame, "In-app frame 1 of 4" and Show all, up to three frames), then path, browser, OS and app version shares as text
  and a stacked bar. Sessions: up to three rows ("Chrome on macOS", "Error 12m ago") that open the session screen.
  Inbox report: the report built from the issue, when there is one. The bottom bar is the report's layout: a pill with
  Resolve and Suppress, or Reopen when the issue is not active, and the round ink Chat button. Resolve and Reopen show
  the Views toast with Undo; Suppress opens a confirmation sheet first. More holds Assign, Open on web and Copy link.
  The Assign sheet offers Assign to me (or Unassign me) and Assign a teammate on the web.
- **Sessions list** (`features/replay/ReplayListScreen.tsx`): one body in two chromes, like the Errors list. Pushed
  from Views, Back and More over a 28pt "Sessions" title and "Newest first · last 7 days";
  as a pinned tab, the tabs header draws both. Rows: an 80 × 50 frame (the scan's
  thumbnail, or a muted recording tile), the scan's title, or "Session · 14 clicks · 1 error" in regular weight for
  an unsummarized one, then person, length, "key moment 2:14" and the time ago (never the raw score), with an
  orange dot when the recording logged console errors. A row opens the session at its key moment. The list loads
  10 recordings per page with a Load more footer. Up to 5 optional recommendations load afterward under Worth watching,
  below the recordings; recommendations matching loaded recordings enrich those rows without moving them.
  Pull to refresh reloads the first page and the recommendations.
  With **Exclude internal users** on, recommendations appear only with recordings that pass the filter.
  Loading (row-shaped blocks), "Couldn't load your sessions" with Try again, "No recordings yet", the sign-in state and
  the demo state are separate screens. More (pushed only) holds Pin to navigation or Unpin from navigation, with the
  Views toast and Undo, and Open on web.
- **Session** (`features/replay/SessionScreen.tsx`): Back on the left; on the right one pill with the "Open full replay" icon
  (the only way to the web player) and More (Share link at m:ss, Copy session ID). "Session · project" eyebrow, the 22pt
  title (the scan's, else one built from the events), the meta line (person · date and time · length · browser on OS),
  then a "Key moment 2:14" chip in orange (it opens that chapter's frame) or "First error 2:14", and a city chip.
  The Summary card holds the summary text, the worth-watching bars with "Worth watching" and the reason (no raw score), and "Replay Vision ·
  scanned …" in mono. Its other states: a spinner while loading, "No summary yet" with Summarize this session and
  "Uses Replay Vision credits", "Summarizing" with a spinner, "Still working" with Check again, "AI summaries are off for
  this organization" with a lock, and "Couldn't load the summary" with Try again. Chapters: a 96 × 60 frame, the mono
  start time and the title per row; the key moment's row has an orange rule and flag. A row opens the frame sheet: the
  frame at full width, the chapter title, "Chapter 4 of 5 · 2:14", the Key moment chip, Previous and Next, and "Frames
  can show text that the recording did not mask." What happened: the event count, minute labels, and `TimelineItem`
  rows with the event name as the chip and the offset as the time; errors and rage clicks draw in orange, and an error
  with an issue opens it. The round ink Chat button sits bottom right. Loading is a skeleton of the screen; "Couldn't
  find this recording" (expired or deleted) and "Couldn't load this session" are separate states.
  With `mobile-replay-video` on, the pill's icon is a play glyph labeled Watch replay, and More starts with Open in PostHog.
  Watch replay opens `ReplayVideoPlayer`, a full-screen modal: "Session replay" and a close button, then "Preparing video" with a spinner and the time waited, the video on black with native controls, or "Couldn't play this recording" with Try again and Open in PostHog.
- **Experiments list** (`features/experiments/ExperimentsListScreen.tsx`): one body in two chromes, like the Errors list.
  The pushed screen opens from the Experiments row in Views › Browse (flask icon). It has Back, More, a 28 pt title and a status line.
  Its tab stays registered without a visible slot while navigation pins are retired.
  The status line gives the age of the oldest result on screen (Running), "Final results" (Done) or "Not launched yet" (Drafts).
  Below it are the search field, when a segment has rows, and the Running, Done and Drafts pill.
  A row (`ExperimentListRow.tsx`) is one tap target with three lines: the name with a badge, the result and the meta.
  A blue dot and a bold name mark a changed result.
  The badges are New, Paused, Frozen, Ready to ship (green) and Losing (red).
  A result that is still loading is a gray bar. A draft row has a Launch pill.
  A page holds 20 rows, with a Load more footer.
  Loading, the error, sign-in, the empty state of each segment and "no matches" with Clear search are separate screens.
  More (pushed screen only) holds Open on web. Pin and Unpin stay hidden while navigation pins are retired.
- **Experiment** (`features/experiments/ExperimentScreen.tsx`): floating Back and More, and the name as the scroll title.
  The header has a status chip, the name, a clock byline and a flag byline with the method.
  The chip colors are green (Running), orange (Paused), blue (Exposure frozen), gray (Draft) and purple (Complete).
  The cards follow in this order:
  - The hypothesis card, clamped to two lines with More.
  - The results status card: one line, with a dot whose color gives the age of the results, and the recalculation progress.
  - Progress toward the sample target.
  - The primary metric cards, then Secondary metrics, collapsed.
  - Exposures, then Health (only with findings), then the feature flag row and Open on the web.

  A metric card has Value, Change and Chance to win (or p-value) columns, a baseline block, and one block per variant.
  The Change cell has an interval bar (`IntervalBar.tsx`) on one axis per card.
  A significant variant shows a green check or a red arrow.
  Each cell and column label opens "About this number" (`AboutNumberSheet.tsx`).
  The sheet shows the number as a title, one plain sentence, the interval with labeled ends, the exact values and a note.
  A launch less than 2 hours old adds the blue Watching card. A complete experiment adds the conclusion card at the top.
  A draft shows what it measures, the variants, the audience and the flag.
  Loading is `ExperimentSkeleton.tsx`. The load error, a missing experiment and sign-in are separate screens.

- **Experiment action bar** (`ExperimentActionBar.tsx`): the issue's layout, a pill of one-word verbs and the round ink Chat button.
  Running or frozen shows Ship and End. Paused shows Resume and End. Draft shows Launch.
  Complete shows no verbs, and the bar states the outcome. A rule-linked experiment hides Ship, Pause and Resume.
  Each verb opens a sheet. More adds Pause or Resume, Edit conclusion and Archive (`experimentMenu.ts`).
  After a 409, the detail shows the blue "Waiting for approval." card (`PendingApprovalBanner`) under the hypothesis.
  A tap on the card finishes the ship with the saved choices.
- **Finish sheet** (`FinishSheet.tsx`): "Ship a variant" or "End experiment", and one line that says what happens.
  Full-width radio cards, with a 2 pt ink border when picked, hold the variant, the release and the conclusion.
  A variant card shows its result and a green "Leading" tag. A conclusion card can show a "Suggested by the results" tag.
  Then come the comment, the cleanup PR checkbox with its repository, info banners and the flag line.
  The footer does not scroll. It holds the disabled reason, Cancel and the primary button.
  The primary button is orange for Ship and ink for End, with a spinner while the request runs.
  After a 409, the sheet shows "Needs approval" and Finish shipping, which resends the saved request after approval on the web.
- **Launch, Pause, Resume, Archive and Edit conclusion sheets** (`LaunchSheet.tsx`, `PauseResumeSheet.tsx`, `EditConclusionSheet.tsx`) use the web's modals and words.
  Launch says what goes live. Pause is disabled when no flag is linked. Save in Edit conclusion waits for a conclusion.
