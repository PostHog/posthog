import { useState } from 'react'

import { maskSecret } from './maskSecret'

export interface RevealableSecret {
    /** The masked secret until revealed, or null when there is no secret. */
    displayedSecret: string | null
    /** The full secret, for a copy button that copies it without revealing it. */
    copyValue: string | undefined
    revealed: boolean
    toggleRevealed: () => void
    toggleLabel: string
}

/**
 * Keeps a secret masked by default, so screen shares, screenshots and agents that read the page
 * do not pick it up. Only the masked value is in the page until the user reveals it.
 */
export function useRevealableSecret(secret: string | null): RevealableSecret {
    const [revealed, setRevealed] = useState(false)

    return {
        displayedSecret: secret && (revealed ? secret : maskSecret(secret)),
        copyValue: secret ?? undefined,
        revealed,
        toggleRevealed: () => setRevealed(!revealed),
        toggleLabel: revealed ? 'Hide secret' : 'Reveal secret',
    }
}
