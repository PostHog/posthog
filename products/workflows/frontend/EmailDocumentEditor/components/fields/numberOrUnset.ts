export function numberOrUnset(value: number | undefined): number | undefined {
    return value === undefined || Number.isNaN(value) ? undefined : value
}
