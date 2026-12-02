import { describe, expect, test } from 'bun:test'

import { backgroundFromColorFgBg, parseBackgroundReply } from './background'
import type { Background } from './draw'

const DA1 = '\x1b[?62;22c'

describe('terminal background', () => {
    test.each([
        ['a dark background in 16-bit channels', `\x1b]11;rgb:1d1d/1f1f/2727\x1b\\${DA1}`, true, 'dark'],
        ['a light background', `\x1b]11;rgb:fdfd/fdfd/f8f8\x07${DA1}`, true, 'light'],
        ['8-bit channels', `\x1b]11;rgb:ff/ff/ff\x07${DA1}`, true, 'light'],
        ["a terminal that only answers DA1, so it doesn't support the question", DA1, true, undefined],
        ['an answer that is still arriving', '\x1b]11;rgb:1d1d/1f1f', false, undefined],
    ] satisfies [string, string, boolean, Background | undefined][])('%s', (_name, reply, done, background) => {
        expect(parseBackgroundReply(reply)).toEqual({ done, background, typed: '', interrupted: false })
    })

    test.each([
        ['keys typed around the answers', `ls\x1b]11;rgb:ffff/ffff/ffff\x07 -la${DA1}\r`, 'ls -la\r', false],
        ['Ctrl-C before the answers arrive', 'ab\x03', 'ab\x03', true],
    ])('%s are kept apart from them', (_name, reply, typed, interrupted) => {
        expect(parseBackgroundReply(reply)).toMatchObject({ typed, interrupted })
    })

    test.each([
        ['15;0', 'dark'],
        ['0;15', 'light'],
        ['0;default;7', 'light'],
        ['default', undefined],
        [undefined, undefined],
    ] satisfies [string | undefined, Background | undefined][])(
        'COLORFGBG %p names a %p background',
        (value, background) => {
            expect(backgroundFromColorFgBg(value)).toBe(background)
        }
    )
})
