/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Asks the decision model which of several code excerpts shows what a finding describes. Returns null when it is unsure. 404 when the person may not use Jev.
 * @summary Pick the code excerpt a finding describes
 */
export const todayExcerptChoiceCreateBodyFindingMax = 6000

export const todayExcerptChoiceCreateBodyExcerptsItemMax = 2000

export const todayExcerptChoiceCreateBodyExcerptsMin = 2
export const todayExcerptChoiceCreateBodyExcerptsMax = 5

export const TodayExcerptChoiceCreateBody = /* @__PURE__ */ zod.object({
    finding: zod
        .string()
        .max(todayExcerptChoiceCreateBodyFindingMax)
        .describe('The finding the code excerpts should show.'),
    excerpts: zod
        .array(zod.string().max(todayExcerptChoiceCreateBodyExcerptsItemMax))
        .min(todayExcerptChoiceCreateBodyExcerptsMin)
        .max(todayExcerptChoiceCreateBodyExcerptsMax)
        .describe('Candidate code excerpts, best scored first.'),
})

/**
 * Replaces the numbers the person keeps at the start of the key numbers, in order. Repeated keys are dropped and only the first 4 are kept. The next highlights request computes the new numbers. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person keeps
 */
export const todayPulsePinsUpdateBodyPinsItemKeyMax = 200

export const todayPulsePinsUpdateBodyPinsItemNameMax = 400

export const TodayPulsePinsUpdateBody = /* @__PURE__ */ zod.object({
    pins: zod
        .array(
            zod.object({
                key: zod
                    .string()
                    .max(todayPulsePinsUpdateBodyPinsItemKeyMax)
                    .describe(
                        'Key of the number to keep: a key metric setting such as signup_event, or insight:<short_id>.'
                    ),
                name: zod
                    .string()
                    .max(todayPulsePinsUpdateBodyPinsItemNameMax)
                    .describe('Name to show for the number until the highlights compute its value.'),
                dashboard_id: zod
                    .number()
                    .nullish()
                    .describe(
                        'For an insight pinned from a dashboard tile, the dashboard whose filters it keeps. Null otherwise.'
                    ),
            })
        )
        .describe(
            'Numbers the person keeps at the start of the key numbers, in order. Suggestions fill the free places. Only the first 4 distinct keys are kept. At most 20 entries.'
        ),
})

/**
 * Replaces the numbers the person hid from the key numbers. Suggestions skip them, so the next highlights request computes other numbers in their places. Repeated keys are dropped and only the last 50 are kept. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person hid
 */
export const todayPulsePinsHiddenUpdateBodyKeysItemMax = 200

export const todayPulsePinsHiddenUpdateBodyKeysMax = 50

export const TodayPulsePinsHiddenUpdateBody = /* @__PURE__ */ zod.object({
    keys: zod
        .array(zod.string().max(todayPulsePinsHiddenUpdateBodyKeysItemMax))
        .max(todayPulsePinsHiddenUpdateBodyKeysMax)
        .describe('Keys of every number to hide, oldest first. Replaces the hidden numbers. At most 50 keys.'),
})

/**
 * Replaces the items the person ticked in the active campaign and whether they hid the checklist. Saved per person and project, so it follows them to every device. Item keys the campaign does not have are dropped. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when the campaign is not the active one.
 * @summary Save the person's seasonal checklist progress
 */
export const todaySeasonalChecklistProgressUpdateBodyCampaignMax = 100

export const todaySeasonalChecklistProgressUpdateBodyCompletedKeysItemMax = 100

export const todaySeasonalChecklistProgressUpdateBodyCompletedKeysMax = 20

export const TodaySeasonalChecklistProgressUpdateBody = /* @__PURE__ */ zod.object({
    campaign: zod
        .string()
        .max(todaySeasonalChecklistProgressUpdateBodyCampaignMax)
        .describe('Key of the active campaign. A request for another campaign returns 404.'),
    completed_keys: zod
        .array(zod.string().max(todaySeasonalChecklistProgressUpdateBodyCompletedKeysItemMax))
        .max(todaySeasonalChecklistProgressUpdateBodyCompletedKeysMax)
        .describe(
            'Keys of every item the person ticked. Replaces the saved ticks; keys of items the campaign does not have are dropped. At most 20 keys.'
        ),
    dismissed: zod.boolean().describe('Whether the person chose not to see the checklist again.'),
})
