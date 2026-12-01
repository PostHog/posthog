import type { BeforeSendFn } from 'posthog-js'

import { redactStrings } from './metricVariableUrlRedaction'

// The v2 dashboard keeps picked filter values, such as a person's email, in its URL so a shared link shows the same
// view. A URL inside a param percent-encodes the separators.
const FILTER_VALUES = /((?:[?&#]|%(?:25)?(?:3F|26|23))filters(?:=|%(?:25)?3D))[^&#"\s]*/gi

export function redactDashboardV2Url(text: string): string {
    return /dashboard-v2/i.test(text) ? text.replace(FILTER_VALUES, '$1redacted') : text
}

/** Covers `$current_url` on every event, autocaptured links, and the page and request URLs that replay records. */
export const redactDashboardV2Urls: BeforeSendFn = (event) =>
    event && {
        ...event,
        properties: redactStrings(event.properties, redactDashboardV2Url),
        $set: redactStrings(event.$set, redactDashboardV2Url),
        $set_once: redactStrings(event.$set_once, redactDashboardV2Url),
    }
