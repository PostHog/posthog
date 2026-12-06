import type { Easing } from './types'

export const clamp01 = (value: number): number => (value < 0 ? 0 : value > 1 ? 1 : value)

export const lerp = (from: number, to: number, progress: number): number => from + (to - from) * progress

export const EASINGS: Record<Easing, (progress: number) => number> = {
    linear: (p) => p,
    easeIn: (p) => p * p * p,
    easeOut: (p) => 1 - (1 - p) ** 3,
    easeInOut: (p) => (p < 0.5 ? 4 * p * p * p : 1 - (-2 * p + 2) ** 3 / 2),
}

export const ease = (easing: Easing | undefined, progress: number): number =>
    EASINGS[easing ?? 'linear'](clamp01(progress))
