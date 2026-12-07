import { POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY } from '@/tools/types'

/** Sets the text a model reads. Non-enumerable, so `call --json` and the app still get only the data. */
export function withTextResult<T extends object>(result: T, text: string): T {
    return Object.defineProperty({ ...result }, POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, {
        value: text,
        enumerable: false,
    })
}
