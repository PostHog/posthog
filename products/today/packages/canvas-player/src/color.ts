import { lerp } from './easing'

type Rgba = [number, number, number, number]

const cache = new Map<string, Rgba | null>()

function parse(color: string): Rgba | null {
    const hex = /^#([0-9a-f]{3,8})$/i.exec(color)
    if (hex) {
        const digits = hex[1]
        if (digits.length === 3 || digits.length === 4) {
            const [r, g, b, a = 'f'] = digits.split('')
            return [parseInt(r + r, 16), parseInt(g + g, 16), parseInt(b + b, 16), parseInt(a + a, 16) / 255]
        }
        if (digits.length === 6 || digits.length === 8) {
            const channel = (index: number): number => parseInt(digits.slice(index, index + 2), 16)
            return [channel(0), channel(2), channel(4), digits.length === 8 ? channel(6) / 255 : 1]
        }
        return null
    }
    const rgb = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,\s/]+([\d.]+))?\s*\)$/i.exec(color)
    if (rgb) {
        return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3]), rgb[4] === undefined ? 1 : Number(rgb[4])]
    }
    return null
}

export function parseColor(color: string): Rgba | null {
    let parsed = cache.get(color)
    if (parsed === undefined) {
        parsed = parse(color)
        cache.set(color, parsed)
    }
    return parsed
}

/** Blends two colours. A colour that cannot be parsed is not blendable, so the first one is kept. */
export function mixColor(from: string, to: string, progress: number): string {
    if (from === to || progress <= 0) {
        return from
    }
    const a = parseColor(from)
    const b = parseColor(to)
    if (!a || !b) {
        return from
    }
    if (progress >= 1) {
        return to
    }
    const channel = (index: number): number => Math.round(lerp(a[index], b[index], progress))
    const alpha = Math.round(lerp(a[3], b[3], progress) * 1000) / 1000
    return `rgba(${channel(0)}, ${channel(1)}, ${channel(2)}, ${alpha})`
}
