---
name: analyzing-survey-responses
metadata:
  audience: customer
description: 'Reads and analyzes the responses to PostHog surveys: what respondents say in open-text answers, how an NPS / CSAT / rating score moves over time, and whether a survey''s response rate or dismiss rate changed. Use when the user asks "what are people saying in this survey?", "summarize the feedback", "what are the common themes?", "did our NPS drop?", "who are the detractors?", "why did responses fall off?", "is this survey being dismissed too much?", or wants survey results compared across iterations. Covers the response tools, the two response property key schemes, counting one submission once, sample sizes for a score trend, what shown / dismissed / sent mean for each survey type, and targeting changes that resize the audience.'
---

# Analyzing survey responses

Survey responses are direct user voice. Five people who describe the same problem can matter more than a large move in an analytics chart.
A score on a small sample moves a lot by chance, so the opposite mistake is as easy: reading a trend into noise.
This skill covers how to read responses, how to measure a score, and how to tell a real change from a small sample.

For a survey that does not show or does not record responses, use `debugging-surveys`. To create one, use `creating-surveys`.

## Find the survey

Do not start with `surveys-get-all` on a busy project. One survey object can be 30 to 50 KB (questions, targeting, appearance), and a project can have more than 100 of them.

1. `surveys-global-stats`: project-wide counts for the last 30 days. If `survey sent` is zero, there are no responses to analyze.
2. Rank surveys by recent responses:

   ```sql
   SELECT
       JSONExtractString(properties, '$survey_id') AS survey_id,
       count() AS sent_count,
       max(timestamp) AS last_sent
   FROM events
   WHERE event = 'survey sent'
     AND timestamp > now() - INTERVAL 30 DAY
   GROUP BY survey_id
   ORDER BY sent_count DESC
   LIMIT 20
   ```

3. `survey-get` on the few you need: the questions with their IDs and types, the survey `type`, targeting, schedule, and `updated_at`.
4. `survey-stats {"survey_id": "<id>"}`: `survey shown`, `survey dismissed`, and `survey sent` counts with unique persons, plus `response_rate` and `dismissal_rate`.

To find a survey by name, use `surveys-get-all {"search": "..."}`.

## Read the responses

- `surveys-responses-list {"id": "<survey id>"}`: one row per response, with each answer next to its question text. Start here. Filter with `question_id`, `since` and `until`, and `score_lte` for a rating question (`score_lte: 6` on an NPS question lists the detractors). Each row has `distinct_id` and `session_id`, so you can open that person's recording or events next.
- `surveys-summarize-responses-create`: an LLM summary of the themes for one question (`question_id`), or of the whole survey when you pass no question.
- `execute-sql` for what the tools cannot do: a score per day, a count per answer, a comparison across iterations. Read [`references/response-querying.md`](references/response-querying.md) before you write any response SQL. Answers are stored under two property key schemes, and one submission can be several events. A query that misses either one returns "no responses" or counts a response twice.

## Find themes in open-text answers

Read the answers. Do not report a theme from a summary alone.

- **Convergence.** Several people name the same feature, page, or step.
- **Direction.** Keep complaints, praise, and feature requests apart. "Users said things about dashboards" is not a finding.
- **Specificity.** "It's slow" is too general. "The dashboard list is slow with more than 10 dashboards" is something a team can act on.

A theme is worth reporting when about five or more different respondents state it within about 14 days.
Three is enough when the theme matches a change the project made in the same period (see "Match a change to its cause").
One person's complaint is one person's complaint.

State the theme as a claim, and quote two or three answers that show it. Cut a long answer at a sentence boundary, and leave out anything that identifies a person.

Remove test answers before you count: `test`, `asdf`, single characters, and repeated submissions from the team's own people.

## Measure a rating score

For an NPS (0 to 10), CSAT (1 to 5), or other rating question, compute the score per day from `survey sent` events with the rating trend query in the reference.
How many responses you need depends on the survey's normal volume:

| Normal volume       | Enough to judge               | A real drop                                    | Compare with                        |
| ------------------- | ----------------------------- | ---------------------------------------------- | ----------------------------------- |
| 30 or more a week   | 30 or more in the last week   | 10% of the scale (1 point on NPS, 0.5 on CSAT) | the previous 21 days                |
| 5 to 30 a week      | 8 or more in the last 14 days | 15% of the scale                               | the survey's own previous 60 days   |
| Fewer than 5 a week | Too few for a trend           |                                                | Read the answers for themes instead |

Compare a survey with its own history first. A small survey that falls from 6.0 to 5.2 on 12 responses can matter more than a large one that moves from 32 to 31 on 400.
Check `survey-get` for `updated_at` before you compare periods. A change to the question wording makes the two periods different questions.

## Check response rate and dismiss rate

`survey shown` is an impression, `survey dismissed` is a close without an answer, and `survey sent` is a response. What they mean depends on the survey `type`, so read it from `survey-get` first:

- **`popover`**: `survey shown` fires when the popover appears by itself. A high dismiss rate means people see it and close it.
- **`widget`**: `survey shown` fires only when the person clicks the widget. A dismiss rate of 50 to 70% is common, and it means the person opened it and changed their mind.
- **`api`**: `survey shown` comes from the team's own SDK calls, so its meaning depends on their code.

The daily counts for one survey:

```sql
SELECT
    toDate(timestamp) AS day,
    countIf(event = 'survey shown') AS shown,
    countIf(event = 'survey dismissed') AS dismissed,
    countIf(event = 'survey sent') AS sent,
    dismissed / nullIf(shown, 0) AS dismiss_rate
FROM events
WHERE event IN ('survey shown', 'survey dismissed', 'survey sent')
  AND JSONExtractString(properties, '$survey_id') = '<survey_id>'
  AND timestamp > now() - INTERVAL 30 DAY
GROUP BY day
ORDER BY day
```

- **Response rate falls sharply** (for example from 8% to 0.5%): the question changed, the audience changed, or the survey now shows in a different place. Check whether the survey was edited near that day.
- **Dismiss rate jumps on a popover** (for example from 30% to 70%): it shows at a worse moment, or too often.
- **`survey shown` moves by several times, up or down**: the audience changed. See the next section.

A survey near its `schedule.end_date` gets fewer responses as it ends. That is not a regression.

## Check what changed the audience

Four settings on the survey decide who sees it. Read them from `survey-get`:

- `linked_flag_id`: the survey shows only when this feature flag is on. A change to the flag's rollout changes the audience.
- `targeting_flag_id`: the cohort and property targeting the team set.
- `linked_insight_id`: the survey shows to people who view one insight. If the insight is deleted or broken, the survey stops.
- `conditions`: a URL pattern, an event trigger, or repeated activation.

`internal_targeting_flag` is different. PostHog manages it to stop showing the survey to people who already answered or dismissed it. A change there is expected.

When one of the four changed near the day the counts moved, the audience changed and the survey did not get worse. Say that the sample is not comparable across that day.

## Compare iterations of a recurring survey

A recurring survey tags each response with `$survey_iteration`. Filter by it (the reference has the filter) to compare one iteration with the next:

- A theme that grows from one iteration to the next is a growing problem, not a new one.
- A theme that first appears in a later iteration points at a recent change.
- A score that shifts between iterations is a more durable change than a move inside one.

Name the iteration when you report a result.

## Match a change to its cause

`advanced-activity-logs-list` shows what the project changed: flag rollouts, survey edits, and other configuration. When a theme or a score drop starts in the same week as a change that fits it, say so.
The timing is a hint, not proof. Write "matches", not "caused by".

## What to tell the user

- the survey, by name and ID, and the question
- for a theme: the claim, how many different respondents, the period, and two or three quotes
- for a score: the value, the change, the number of responses behind each side, and the period compared
- for a rate: the survey type, the counts, and what changed on that day if anything did
- the iteration, for a recurring survey

## What is not a finding

- **A score change on too few responses.** See the table above.
- **A theme split evenly** between praise and complaints about the same thing.
- **One rant or one off-topic answer.**
- **Test and placeholder answers.**
- **A survey that is ending, paused, or still a draft.**
- **A high dismiss rate on a widget or an exit survey.** That is how those surveys behave.

Responses are personal data. Do not repeat names, emails, or other identifying text from an answer. Describe the theme instead.

## Tools

- `surveys-global-stats`: counts and rates across all surveys.
- `survey-stats`: one survey's shown, dismissed, and sent counts, unique persons, and rates. Accepts a date filter.
- `survey-get`: one survey's questions, type, targeting, schedule, and iteration settings.
- `surveys-get-all`: find a survey by name with `search`. Avoid a blind listing.
- `surveys-responses-list`: the responses, one row each, with question text resolved.
- `surveys-summarize-responses-create`: a theme summary for one question or the whole survey.
- `execute-sql` against `events`: score trends and counts. The reference has the queries and the property list.
- `read-data-schema` (`event_property_values`): confirm a response property exists before a heavy query.
- `advanced-activity-logs-list`: what changed in the project, to compare with the day a result moved.
