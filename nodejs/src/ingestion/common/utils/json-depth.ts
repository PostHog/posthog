// Runs per event, so it allocates nothing per container.
export function nestsDeeperThan(value: unknown, limit: number): boolean {
    if (value === null || typeof value !== 'object') {
        return false
    }
    if (limit < 1) {
        return true
    }
    const containers: object[] = [value]
    const depths: number[] = [1]
    while (containers.length > 0) {
        const current = containers.pop()!
        const childDepth = depths.pop()! + 1
        if (Array.isArray(current)) {
            for (let i = 0; i < current.length; i++) {
                const child: unknown = current[i]
                if (child !== null && typeof child === 'object') {
                    if (childDepth > limit) {
                        return true
                    }
                    containers.push(child)
                    depths.push(childDepth)
                }
            }
        } else {
            for (const key in current) {
                const child: unknown = (current as Record<string, unknown>)[key]
                if (child !== null && typeof child === 'object') {
                    if (childDepth > limit) {
                        return true
                    }
                    containers.push(child)
                    depths.push(childDepth)
                }
            }
        }
    }
    return false
}
