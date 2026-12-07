type AppEventSink = (event: string, properties?: Record<string, unknown>) => void

let sink: AppEventSink | null = null

/** Set by the app wrapper, so views report usage without importing the analytics SDK, which stories cannot load. */
export function setAppEventSink(next: AppEventSink | null): void {
    sink = next
}

/** Reports a usage event from a view. Does nothing until an app wrapper has set a sink. */
export function trackAppEvent(event: string, properties?: Record<string, unknown>): void {
    sink?.(event, properties)
}
