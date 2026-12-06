const MASK = '••••••••'
const VISIBLE_SUFFIX_LENGTH = 4

/**
 * Masks a secret for display, keeping at most the last 4 characters so people can tell secrets
 * apart. Secrets too short to keep a suffix safely are masked completely.
 */
export function maskSecret(secret: string): string {
    if (secret.length <= VISIBLE_SUFFIX_LENGTH * 2) {
        return MASK
    }
    return `${MASK}${secret.slice(-VISIBLE_SUFFIX_LENGTH)}`
}
