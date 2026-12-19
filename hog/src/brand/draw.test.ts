import { describe, expect, test } from 'bun:test'

import { type Background, spinnerFrames, strip } from './draw'

describe('spinner frames', () => {
    test.each(['dark', 'light', undefined] satisfies (Background | undefined)[])(
        'start with the same four colors as the strip, on a %p terminal',
        (background) => {
            expect(spinnerFrames('strip', 24, background)[0]).toBe(strip(24, background))
        }
    )
})
