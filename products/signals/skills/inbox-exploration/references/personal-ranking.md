## Personal ranking

PostHog builds a personal ranking for each person on a schedule, from their activity summary, the ranking model's scores, and what waits on them.
`inbox-reports-list` serves that stored ranking in one read with `view: "for_you"` and `sort: "personal"`.
The default `recommended` order serves the same ranking.
The read never builds a ranking, never calls a language model, and never gathers candidates, so it is fast.

### Parse the request

- **N**: "top 10", "my top 5", "25 things". Default to 10. Above 50, warn that the tail gets thin and ask whether the user wants a filter instead.
- **Filters**: "only error tracking", "just P0 and P1", "nothing older than a week". Pass them as list filters (`source_product`, `priority`, `search`, `created_after`) in the same call. Filters narrow the rows, and the rows that are left keep the stored order.
- **Focus**: "focus on anomaly stuff". A soft focus changes the order, so it needs a new build. See [Other routes](#other-routes).
- **Window**: add `created_after` only when the user names a window. A generic "what should I look at" request takes no window, because older reports can still need attention.

### Read the response

- **`ranker`**. `personal` means the stored ranking ordered the page.
  `priority` means no stored ranking applied, and the page is in priority order. Do not call that page personal.
- **`ranking_id`**. Keep it from the first page.
  For the next page, pass the same `view`, `sort`, filters, and `limit`, with `offset` and this `ranking_id`, so a rebuild between calls does not reorder the pages.
  The response's `next` link does not carry `ranking_id`, so do not follow it as it is.
- **Per-row `personal_tier` and `personal_reason`**.
  They are set on each report the language model ranked: `top`, `worth_a_look`, or `later`, with a short reason.
  After the ranked reports come the reports the ranking folded in, then every other report in priority order.
  A row the language model did not rank has null tier and reason, even when the stored ranking placed it.
  `inbox_merge_key` is the row's position in that combined order, from 0.

Never pass `ordering` with this call: an explicit `ordering` replaces `sort`, and you lose the stored ranking.

The stored ranking is only as new as its last build.
A report created after the build sits after the ranked reports until the next scheduled build.

### Present the list

Keep the returned order.
You can point out a row that looks done, such as an already merged pull request or `already_addressed: true`, but do not move it without saying so.

Lead with one line on the source: "From your personal ranking" when `ranker` is `personal`, else say that no personal ranking applied and the list is in priority order.
Then the list, in order.
For each report:

```text
1. [<title>](<_posthogUrl>) · P2 · 1d · ready, PR #123 open (approved)
   Why you: <personal_reason>
   Model: action 9.1x · fix 4.7x
   Next: review and merge the PR
```

- **Title link** from `_posthogUrl`. Always include it.
- **Priority, age** (from `updated_at`, or `created_at` for new ones), **state** (`status`, `work_state`, the PR and its review state, who owns it if someone else does).
- **Why you**: `personal_reason`, shortened if it is long. When it is null, say why the row is there instead: suggested reviewer, claimed by them, or waiting on their input. If none applies, say "no personal reason".
- **Model**: lifts for `action` and `fix` (or `open` when the others are missing). Say "unscored" or "stale score", never show a blank. [Ranking](ranking.md) explains the lifts.
- **Next**: one concrete action. Review a PR, answer a question, claim it, dismiss it, or just read it.

Keep each entry to three or four short lines.
Use a table when the user asks for one.
After the list, add at most three lines:

- Which rows have no personal reason, when the page holds some.
- How to adjust: "say 'focus on anomaly scoring', 'refresh my ranking', or 'only error tracking' to change the list".
- An offer to drill into any item.

Do not claim, dismiss, resolve, or run actions on a report from the list unless the user names that report.

### Other routes

Each of these costs more than the list read.
Use one only when the request or the response calls for it, and say which one you used.

| Situation                                                                            | Do                                                                                                                                                                                                                         |
| ------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ranker` is not `personal`                                                           | Show the priority order, lead with the `is_suggested_reviewer: true` rows, and say that no personal ranking exists yet. Offer `inbox-reports-for-me` with `wait_seconds` to start a build.                                 |
| The user needs a list newer than the last build ("anything new since this morning?") | `inbox-reports-for-me` with `max_age_minutes`, or `refresh: true` with `wait_seconds`. It can take up to 30 seconds.                                                                                                       |
| A soft focus ("focus on anomaly scoring")                                            | `inbox-reports-for-me` with `focus` and `wait_seconds`. For a hard filter ("only error tracking"), add the filter to the list call instead.                                                                                |
| Next steps for the top entries                                                       | `inbox-reports-for-me` returns them with each entry.                                                                                                                                                                       |
| Custom weights ("ignore the model", "weight fix chances higher")                     | Reorder the rows you hold by the fields the user names, such as `priority` or the lifts in `ranking.predictions`. Say that you built the order yourself, so the user does not take it for the ranking they see in the app. |
| "What's waiting on me"                                                               | `inbox-reports-list` with `view: "needs_input"` and `scope: "for_me"`, plus `assignee: "mine"` for their claims.                                                                                                           |
| The list is empty                                                                    | Run the setup check in the main skill before you say the inbox is empty.                                                                                                                                                   |
