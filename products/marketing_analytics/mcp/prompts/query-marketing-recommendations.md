Get paid and organic search recommendations for the project's Google Ads accounts, built from synced Google Ads and Google Search Console warehouse tables. Mirrors the recommendations in the in-product **Marketing analytics** scene.

# When to use

Use this tool when the user asks where to cut ad spend, which campaigns to scale or review, which search terms waste money, or how paid and organic search overlap.

Do not use it for attribution, conversion goals, or channel performance. Use `marketing-analytics-diagnose` when the data looks missing or wrong.

# Inputs

- `dateRange` — pass `{ "date_from": "-30d" }` unless the user asks for another period. Short ranges give few recommendations, because the rules need enough clicks and spend to compare.
- `conversionActions` — pass it only when the user names the Google Ads conversion actions that count. It has no effect when the project marks conversion goals with `use_in_recommendations`, because those PostHog conversions replace the Google Ads ones. Omit it to count the account's primary conversion actions. It takes resource names like `customers/123/conversionActions/456`, not action names. Look them up with SQL on the account's `campaign_conversion_action_stats` table: `SELECT DISTINCT segments_conversion_action, segments_conversion_action_name`. Each ad account only uses the resource names under its own customer ID.
- Leave everything else out. The tool reads every synced Google Ads and Google Search Console source in the project.

# Output

Each result has:

- `rule` — the check that produced it, for example `spend_without_conversions`, `brand_leak`, `budget_constrained`, `scale_campaign`, `review_campaign`, `brand_overlap`, `content_gap`, `keyword_gap`, `striking_distance`, `policy_limited`, `keyword_tracking`, `conversion_mismatch`, `search_settings`, `ad_copy`, `auto_apply`, `ad_assets`, `review_ad_group`, `blocked_keywords` or `existing_customers`. `keyword_tracking` means the project's Google Ads sessions arrive without `utm_term`, so PostHog conversions cannot be tied to keywords until the account passes `utm_term={keyword}`. `conversion_mismatch` means Google Ads counts at least 3 times the conversions the project's PostHog goals count in Search campaigns that hold at least 5% of spend. Google Ads may count other actions as primary, or, when PostHog counts none, the visits may arrive without the UTM parameters PostHog matches on. `search_settings` means an active Search campaign spends on search partners or the Display Network at 1.5 times or more the cost per conversion on Google Search, or can show ads to people outside its locations because it targets presence or interest. `ad_copy` means a Search ad group with at least 1% of spend has no enabled responsive search ad, has enabled keywords Google rates below average for expected click-through rate or ad relevance, or, with 1,000 or more impressions a month, fewer than 2 ads rated Good or Excellent: it suggests a second ad to test, ad strength fixes only when no ad is rated Good or better, headlines that repeat the keywords with a low expected click-through rate, and ads or ad groups that match the keywords with low ad relevance; its `subject` is the ad group name and `campaign` its campaign. `auto_apply` means a Google Ads account with spend applies at least one type of Google recommendation without review, and lists the types. `ad_assets` means an active Search campaign with at least 1% of Search spend has fewer than 4 sitelinks or 4 callouts, counting the ones linked to the whole account when the campaign has none of its own. `review_ad_group` means a Search ad group with at least 1% of spend has a cost per Google Ads conversion of 2 times or more its target CPA or, without one, the rest of its campaign; its `subject` is the ad group name and `campaign` its campaign. `blocked_keywords` means an active Search campaign has enabled keywords that one of its own negative keywords, at campaign or ad group level, blocks for searches of their own text; shared negative keyword lists are not checked. `existing_customers` means at least 5% of the account's Google Ads visits (pageviews with a gclid, matched to campaigns by utm_campaign) came from people who had already completed a conversion goal set to count as customer; its impact assumes spend follows visits within each campaign. `budget_constrained` and `scale_campaign` are skipped when a campaign's spend rose at least 10% over the previous period of the same length and each extra Google Ads conversion cost more than 1.5 times its average, or the extra spend bought none. Both periods end 7 days before the selected dates, so late conversions have arrived, and each period needs 30 conversions.
- `level` — `account`, `campaign`, `search_term` or `ad_group`. `subject` is the ad account name, the campaign name, the search term or the ad group name, and `campaign` is the campaign a search term belongs to. For `keyword_gap`, `campaign` is the campaign to add the keyword to, because the search is not bought yet.
- `action` and `reason` — what to do and the numbers behind it. Quote them instead of inventing your own advice.
- `impact` — the monthly money impact in `currency`, or null. `impactDirection` says how to read it: `save` is spend to cut, `invest` is extra budget to add, `gain` is value to win, and `keep` is spend to protect.
- `impactType` — `measured` comes straight from the data. `estimated` is a projection, so present it as an estimate.
- `minor` — true when the monthly impact is under 1% of the ad account's monthly spend. Present these after the others.
- `identity` and `key` — what a dismissal or an applied mark keys on, and its opaque id. Ignore them when you present the results.
- `steps` — how to apply the recommendation, in order. A step's `copyValue` is the exact text to paste, such as a campaign name, a keyword in match type syntax (`[term]` is exact match, `"term"` is phrase match) or a page URL. A step's `url` opens what `linkText` names: a Google Ads section for the whole account, Google Search Console, or the page on the user's site that ranks for the search. When the user asks how to make a change, walk them through these steps. Some rules have no steps yet.
- `cpa` — `value` is the subject's cost per conversion, `benchmark` is the CPA benchmark the rule compares the subject with (only rules that judge a CPA carry `cpa`), `benchmarkSource` says where that benchmark comes from (`target_cpa`: the campaign's target CPA in Google Ads, compared with the campaign's total CPA; `campaign`: the campaign's own non-brand CPA, used for its search terms once it has enough non-brand conversions; `team_target`: the target CPA the project saved for the ad account, compared with non-brand CPA; `account`: the account's non-brand CPA), and `bestCampaign` and `worstCampaign` are the lowest and highest non-brand CPAs of the account's non-brand Search campaigns. Use them to say whether to scale or cut.

When the project marks conversion goals with `use_in_recommendations` (set them with `marketing-analytics-update-conversion-goal`), campaign CPAs count those goals' PostHog conversions, attributed the same way as the Marketing analytics dashboard. Marked goals add up, and a goal that sums a value is counted by conversions. Rules that judge a search term by its conversions do not run then, because PostHog does not see search terms.

`conversionSource` says which conversions the CPAs counted for this response. `kind` is `posthog` when they count the PostHog conversions of the goals in `goalNames`, and `google_ads` when they count the conversions Google Ads reports, including when marked goals fell back. Say which one when you quote a CPA, for example "CPAs from your PostHog goals: Sign ups".

`dataGaps` lists data the rules could not read or replaced. Mention each gap's `message`: it says when CPAs count the primary conversion actions instead of the selected ones, when they fall back to Google Ads conversions because PostHog conversions are not ready or cannot be counted, when some PostHog conversions match no campaign, and when a large share of a campaign's spend has no search term in Google Ads, so search term savings can be higher than shown. For unmatched conversions, call `marketing-analytics-utm-audit` to list the unmatched `utm_campaign` values.

Totals in different currencies come from different ad accounts. Never add them together.

The results leave out recommendations that someone in the project dismissed or marked as applied in the Marketing analytics scene, and those the synced Google Ads data shows as already applied, such as a search that is now a negative keyword or a keyword. Do not suggest those again. A missing recommendation can mean someone already handled it.

Present the results as suggestions for the user to evaluate, not as instructions. Always show the response's `disclaimer` text with them. Do not change campaigns, budgets, bids or keywords on the user's behalf.

A cost per conversion is judged only from 30 conversions in the selected dates. This applies to a campaign's own CPA as a benchmark for its search terms, and to `review_campaign`, `review_ad_group`, `scale_campaign`, `budget_constrained` and `search_settings`. A campaign with no conversions at all is still judged on its spend. The account's own non-brand CPA, the benchmark for campaigns and search terms without a target CPA or enough conversions of their own, has no minimum. Small accounts may get no CPA recommendations.

Brand searches are the ones that name the brand, or that behave like brand searches in Search Console (the site ranks near the top and gets a high share of the clicks). The brand is read from the Search Console site's domain unless the project saved `brand_names` in `marketing_analytics_config`, which replace the domain and match as whole words, joined or not, ignoring case, accents and punctuation. When brand searches are counted wrong, such as a brand that differs from the domain, suggest saving `brand_names`; read them with `project-get` and change them with `project-settings-update` only when the user asks.

A project can save a target CPA per Google Ads account in `target_cpa_by_account` of `marketing_analytics_config`, keyed by customer id. Campaigns without a usable target CPA in Google Ads, which includes every campaign when PostHog conversions or selected conversion actions are in use, are then compared with it instead of the account's non-brand CPA. Each target stores the currency and the conversions it counts, and a target saved for other conversions or another currency is ignored with a `team_target_cpa_mismatch` data gap. When campaigns are judged against an account average the user disagrees with, suggest saving a target; change it with `project-settings-update` only when the user asks.

An empty result means no rule fired, or the project has no synced Google Ads `campaign` and `campaign_stats` tables. Call `marketing-analytics-data-sources` to tell the two apart.

# Example

```json
{
  "kind": "MarketingAnalyticsRecommendationsQuery",
  "dateRange": { "date_from": "-30d" }
}
```
