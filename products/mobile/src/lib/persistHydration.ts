/** Resolves the launch gate after either a successful read or a storage error. */
export function createPersistHydrationGate(): {
    isHydrated: () => boolean
    subscribe: (listener: () => void) => () => void
    settle: () => void
    wait: () => Promise<void>
} {
    let hydrated = false
    let resolveWait: () => void = () => undefined
    const waitPromise = new Promise<void>((resolve) => {
        resolveWait = resolve
    })
    const listeners = new Set<() => void>()
    return {
        isHydrated: () => hydrated,
        subscribe: (listener) => {
            listeners.add(listener)
            return () => listeners.delete(listener)
        },
        settle: () => {
            if (hydrated) {
                return
            }
            hydrated = true
            resolveWait()
            for (const listener of listeners) {
                listener()
            }
        },
        wait: () => waitPromise,
    }
}

/**
 * A gate for a zustand `persist` store that opens once its saved state is read, or failed to read. Zustand never calls
 * `onFinishHydration` after a storage or parse error, so the store passes `onRehydrateStorage` from here instead.
 * `after` runs first, with the read state or undefined after an error.
 */
export function persistGate<S>(after?: (state: S | undefined) => void): {
    onRehydrateStorage: () => (state: S | undefined) => void
    wait: () => Promise<void>
} {
    const gate = createPersistHydrationGate()
    return {
        onRehydrateStorage: () => (state) => {
            try {
                after?.(state)
            } finally {
                gate.settle()
            }
        },
        wait: gate.wait,
    }
}
