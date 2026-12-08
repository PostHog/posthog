import { dayjs } from 'lib/dayjs'

/** `keep` leaves an edited key's expiry as it is. The day counts start when the form is saved. */
export type KeyExpirationOption = 'keep' | 'never' | '1' | '7' | '30' | '90' | '365'

export function isExpired(expiresAt: string | null | undefined, now: dayjs.Dayjs = dayjs()): boolean {
    return !!expiresAt && !dayjs(expiresAt).isAfter(now)
}

/** The `expires_at` to send for the chosen option, or undefined to leave it unchanged. */
export function expiresAtForOption(
    expiration: KeyExpirationOption | undefined,
    now: dayjs.Dayjs = dayjs()
): string | null | undefined {
    switch (expiration) {
        case undefined:
        case 'keep':
            return undefined
        case 'never':
            return null
        default:
            return now.add(Number(expiration), 'day').toISOString()
    }
}
