// A small Buffer is a view into a shared pool slab, so a long-lived view keeps the whole slab alive.
export function copyToOwnMemory(bytes: Uint8Array): Buffer {
    const copy = Buffer.allocUnsafeSlow(bytes.length)
    copy.set(bytes)
    return copy
}
