import { defineCommand } from '@/core/command'
import { COMPLETION_SCRIPTS, SHELLS } from '@/core/completion'
import { EXIT_USAGE, HogError } from '@/core/errors'

export default defineCommand({
    description: 'Print the script that completes hog commands and options in your shell',
    args: {
        shell: { description: `The shell: ${SHELLS.join(', ')}`, choices: SHELLS },
    },
    notes: 'The script asks hog for the suggestions on each Tab, so it stays current when hog updates.',
    examples: [
        'eval "$(hog completion bash)"',
        'hog completion zsh > "${fpath[1]}/_hog"',
        'hog completion fish > ~/.config/fish/completions/hog.fish',
    ],

    run({ args }) {
        const shell = SHELLS.find((name) => name === args.shell)
        if (!shell) {
            throw new HogError(
                'unknown_shell',
                `hog has no completion script for "${args.shell}".`,
                `Pass one of ${SHELLS.join(', ')}.`,
                EXIT_USAGE
            )
        }
        return { shell, script: COMPLETION_SCRIPTS[shell] }
    },

    // The shell reads the script from a pipe, so agents and pipes get the script too, not JSON.
    human({ result, out }) {
        out.line(result.script.trimEnd())
    },

    agent({ result, out }) {
        out.line(result.script.trimEnd())
    },
})
