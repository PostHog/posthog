import { describe, expect, test } from 'bun:test'

import { logo } from '@/brand/logo'
import { EXIT_SUCCESS } from '@/core/errors'
import { runHog, type FakeRuntimeOptions } from '@/testing'

const PERSON: FakeRuntimeOptions = { stdoutIsTTY: true }

describe('hog say', () => {
    test.each([
        ['a dark terminal gets the cream logo', 'dark'],
        ['a light terminal gets the full-color logo', 'light'],
    ] as const)('%s under the bubble, with a tail', async (_name, background) => {
        const result = await runHog(['say', 'Hello', 'there'], { ...PERSON, background })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).toContain('│ Hello there')
        expect(result.stdout).toContain('│╱\n')
        expect(result.stdout).toContain(logo(background).join('\n'))
    })

    test.each([
        ["a terminal that doesn't name its background", PERSON],
        ['a terminal with 256 colors', { ...PERSON, background: 'dark', colorDepth: 8 }],
        ['NO_COLOR', { ...PERSON, background: 'dark', env: { NO_COLOR: '1' } }],
    ] satisfies [string, FakeRuntimeOptions][])('%s gets the bubble alone', async (_name, options) => {
        const result = await runHog(['say', 'Hello', 'there'], options)

        expect(result.stdout).toBe('╭─────────────╮\n│ Hello there │\n╰─────────────╯\n')
    })

    test('wraps long text at 40 columns', async () => {
        const words = 'Your sourcemaps are uploaded, so errors from this release show the original code.'

        const result = await runHog(['say', words], PERSON)

        const widths = result.stdout
            .trimEnd()
            .split('\n')
            .map((line) => [...line].length)
        expect(widths.every((width) => width === widths[0] && width <= 44)).toBe(true)
        expect(widths.length).toBeGreaterThan(3)
    })

    test.each([
        ['agents', { env: { CLAUDECODE: '1' } }],
        ['pipes', { background: 'dark' }],
    ] satisfies [string, FakeRuntimeOptions][])('%s get the text as JSON', async (_name, options) => {
        const result = await runHog(['say', 'Hello'], options)

        expect(result.json()).toEqual({ text: 'Hello' })
    })

    test('stays out of help and hog commands', async () => {
        const help = await runHog(['help'])
        const commands = await runHog(['commands', '-o', 'json'])

        expect(help.stdout).not.toMatch(/^\s+say\b/m)
        expect(JSON.stringify(commands.json())).not.toContain('"say"')
    })
})
