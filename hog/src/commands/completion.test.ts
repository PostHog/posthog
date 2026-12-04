import { describe, expect, test } from 'bun:test'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { EXIT_SUCCESS, EXIT_USAGE } from '@/core/errors'
import { runHog } from '@/testing'

async function completions(words: string[]): Promise<{ values: string[]; files: boolean }> {
    const result = await runHog(['__complete', ...words])
    const lines = result.stdout.trimEnd().split('\n')
    return { values: lines.slice(0, -1).map((line) => line.split('\t')[0]!), files: lines.at(-1) === ':files' }
}

describe('hog completion', () => {
    test.each([
        ['the top level lists the commands that start with the word', ['e'], ['error-tracking', 'endpoints'], false],
        ['the top level lists shortcuts', ['wh'], ['whoami'], false],
        ['hidden commands are left out', ['sa'], [], false],
        ['a group alias reaches its commands', ['et', 'up'], ['upload'], false],
        ['`help` completes command names', ['help', 'end'], ['endpoints'], false],
        ['a shortcut has the options of the command it runs', ['whoami', '--d'], ['--dotenv-file', '--debug'], false],
        ['an option with choices completes its values', ['query', 'run', '-o', 'j'], ['json'], false],
        [
            'an option value is not counted as an argument',
            ['query', 'run', '--output', 'json', '--w'],
            ['--wait'],
            false,
        ],
        ['an option already given is not offered again', ['query', 'run', '--output', 'json', '--ou'], [], false],
        ['an argument with choices completes them', ['completion', ''], ['bash', 'zsh', 'fish'], false],
        [
            'an inline option value completes after the equals sign',
            ['query', 'run', '--output=j'],
            ['--output=json'],
            false,
        ],
        ['an inline option value split by bash completes', ['query', 'run', '--output', '=', 'j'], ['json'], false],
        ['words after -- are arguments, not options', ['endpoints', 'diff', '--', '--ou'], [], true],
        ['an argument that takes a path lists files', ['endpoints', 'diff', ''], [], true],
        ['a command with all its arguments offers nothing', ['completion', 'zsh', ''], [], false],
        ['an unknown command offers nothing', ['nonsense', ''], [], false],
    ])('%s', async (_name, words, values, files) => {
        expect(await completions(words)).toEqual({ values, files })
    })

    test('a Tab sends no telemetry and makes no request', async () => {
        const result = await runHog(['__complete', ''], { telemetryToken: 'phc_test' })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.requests).toEqual([])
    })

    test('prints the script for a shell, even to a pipe', async () => {
        const result = await runHog(['completion', 'fish'], { env: { CLAUDECODE: '1' } })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).toContain("complete -c hog -f -a '(__hog_complete)'")
    })

    test('names the shells it knows when given another', async () => {
        const result = await runHog(['completion', 'tcsh'])

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.stderr).toContain('bash, zsh, fish')
    })

    // The bash script splits hog's answer itself, so these run it in a real bash against hog from source.
    // Shadowing `compopt` with a failing function stands in for bash 3.2, which macOS ships without it.
    test.skipIf(!Bun.which('bash')).each([
        ['commands', '', 'et up', 'upload\n'],
        ['file names with spaces on bash 3.2', 'compopt() { return 1; }', 'endpoints diff a', 'a b.txt\n'],
    ])('the bash script completes %s', async (_name, setup, words, expected) => {
        const folder = mkdtempSync(join(tmpdir(), 'hog-completion-'))
        const hog = join(folder, 'hog')
        writeFileSync(hog, `#!/bin/sh\nexec ${process.execPath} ${join(import.meta.dir, '../index.ts')} "$@"\n`, {
            mode: 0o755,
        })
        writeFileSync(join(folder, 'a b.txt'), '')
        const script = (await runHog(['completion', 'bash'])).stdout

        const bash = Bun.spawnSync(
            [
                'bash',
                '-c',
                `${script}\n${setup}\nCOMP_WORDS=("$HOG" ${words}); COMP_CWORD=${words.split(' ').length}; _hog_complete; printf '%s\\n' "\${COMPREPLY[@]}"`,
            ],
            { cwd: folder, env: { ...process.env, HOG: hog } }
        )

        expect(bash.stdout.toString()).toBe(expected)
    })
})
