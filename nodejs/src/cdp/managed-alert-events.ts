export const MANAGED_ALERT_EVENT_PATTERN =
    /^\$[a-z0-9_]+_alert_(firing|resolved|errored|auto_disabled|broken|match|incident_opened|incident_closed)$/
export const LEGACY_INSIGHT_ALERT_EVENT = '$insight_alert_firing'

export function isManagedAlertInternalEvent(eventName: unknown): boolean {
    return (
        typeof eventName === 'string' &&
        eventName !== LEGACY_INSIGHT_ALERT_EVENT &&
        MANAGED_ALERT_EVENT_PATTERN.test(eventName)
    )
}
