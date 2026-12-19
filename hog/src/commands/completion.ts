import { defineCommand } from '@/core/command'
import { COMPLETION_SCRIPTS, SHELLS } from '@/core/completion'
import type { Output } from '@/core/output'

function printScript({ result, out }: { result: { script: string }; out: Output }): void {
    out.line(result.script.trimEnd())
}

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

    run: ({ args }) => ({ shell: args.shell, script: COMPLETION_SCRIPTS[args.shell] }),

    human: printScript,
    // The shell reads the script from a pipe, so agents and pipes get the script too, not JSON.
    agent: printScript,
})
