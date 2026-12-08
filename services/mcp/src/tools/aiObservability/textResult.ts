import { POSTHOG_APP_DATA_KEY, POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY } from '@/tools/types'

/** Sets the text a model reads. Non-enumerable, so `call --json` and the app still get only the data. */
export function withTextResult<T extends object>(result: T, text: string): T {
    return Object.defineProperty({ ...result }, POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, {
        value: text,
        enumerable: false,
    })
}

/** Gives a UI app the whole result on `_meta`, for a tool without an app whose text the response budget can cut. */
export function withAppData<T extends object>(result: T): T {
    return Object.defineProperty(result, POSTHOG_APP_DATA_KEY, { value: true, enumerable: false })
}
