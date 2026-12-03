import { findChild, isListed, longFlag, type Command, type CommandTree, type Group, type OptionSpec } from './command'
import { GLOBAL_OPTIONS } from './globals'

// The shell scripts call `hog __complete <words...>` on each Tab, so the suggestions always match the
// installed hog and a saved script never goes stale. `run()` answers it before anything else, so a
// Tab reads no config, checks for no update and sends no telemetry.
export const COMPLETE_ARG = '__complete'

export const SHELLS = ['bash', 'zsh', 'fish'] as const
type Shell = (typeof SHELLS)[number]

interface Candidate {
    value: string
    description: string
}

interface Completions {
    candidates: Candidate[]
    // Nothing hog knows fits, but the word is an argument, which is often a path, so the shell lists files.
    files: boolean
}

type Node = Command | Group

const NONE: Completions = { candidates: [], files: false }

function optionsOf(node: Node | undefined): Readonly<Record<string, OptionSpec>> {
    // The command's own options first, since those are the ones a person is looking for.
    const own = node?.kind === 'group' ? node.guide?.options : node?.options
    return { ...own, ...GLOBAL_OPTIONS }
}

function findOption(options: Readonly<Record<string, OptionSpec>>, token: string): OptionSpec | undefined {
    return Object.entries(options).find(
        ([name, spec]) => token === longFlag(name) || (spec.short !== undefined && token === `-${spec.short}`)
    )?.[1]
}

function startingWith(prefix: string, candidates: Candidate[]): Completions {
    return { candidates: candidates.filter(({ value }) => value.startsWith(prefix)), files: false }
}

// A value with a fixed set of choices completes them. Any other value is often a path.
function valueCompletions(current: string, choices: readonly string[] | undefined): Completions {
    return choices
        ? startingWith(
              current,
              choices.map((value) => ({ value, description: '' }))
          )
        : { candidates: [], files: true }
}

// `words` are the words after `hog`, with shortcuts already expanded, the last one being the word the
// cursor is on, often empty. `shortcuts` are listed with the top-level commands.
export function complete(
    tree: CommandTree,
    shortcuts: ReadonlyMap<string, { use: string; description: string }>,
    words: readonly string[]
): Completions {
    const current = words.at(-1) ?? ''
    let node: Node | undefined
    let positionals = 0
    // Set while the next word is the value of a string option, to the choices that value takes.
    let pendingValue: { choices?: readonly string[] } | undefined
    const used = new Set<OptionSpec>()
    // After `--`, commander reads every word as an argument, even one that starts with `-`.
    let optionsEnded = false

    for (const word of words.slice(0, -1)) {
        // bash splits `--output=json` into `--output`, `=` and `json`.
        if (pendingValue && word === '=') {
            continue
        }
        if (pendingValue) {
            pendingValue = undefined
            continue
        }
        if (!optionsEnded && word === '--') {
            optionsEnded = true
            continue
        }
        if (!optionsEnded && word.startsWith('-') && word !== '-') {
            const [flag = '', inline] = word.split(/=(.*)/s)
            const spec = findOption(optionsOf(node), flag)
            if (spec) {
                used.add(spec)
                pendingValue = spec.type === 'string' && inline === undefined ? { choices: spec.choices } : undefined
            }
            continue
        }
        if (node === undefined && word === 'help') {
            continue
        }
        const child = node === undefined || node.kind === 'group' ? findChild(node?.commands ?? tree, word) : undefined
        if (child) {
            node = child
        } else if (node === undefined || (node.kind === 'group' && !node.guide)) {
            return NONE
        } else {
            positionals += 1
        }
    }

    if (pendingValue) {
        return valueCompletions(current === '=' ? '' : current, pendingValue.choices)
    }
    if (!optionsEnded && current.startsWith('--') && current.includes('=')) {
        const [flag = ''] = current.split('=')
        const spec = findOption(optionsOf(node), flag)
        const choices = spec?.type === 'string' ? (spec.choices ?? []) : []
        return startingWith(
            current,
            choices.map((choice) => ({ value: `${flag}=${choice}`, description: '' }))
        )
    }
    if (!optionsEnded && current.startsWith('-')) {
        return startingWith(
            current,
            Object.entries(optionsOf(node))
                .filter(([, spec]) => !used.has(spec) || (spec.type === 'string' && spec.multiple === true))
                .map(([name, spec]) => ({ value: longFlag(name), description: spec.description }))
        )
    }
    if (node === undefined || (node.kind === 'group' && positionals === 0)) {
        const children = Object.entries(node?.commands ?? tree)
            .filter(([, child]) => isListed(child))
            .map(([value, child]) => ({
                value,
                description: child.description,
            }))
        const topLevel =
            node === undefined
                ? [...shortcuts].map(([value, shortcut]) => ({ value, description: shortcut.description }))
                : []
        return startingWith(current, [...children, ...topLevel])
    }
    const command = node.kind === 'group' ? node.guide : node
    const args = Object.values(command?.args ?? {})
    const arg = args[Math.min(positionals, args.length - 1)]
    if (!arg || (positionals >= args.length && !arg.variadic)) {
        return NONE
    }
    return valueCompletions(current, arg.choices)
}

// One candidate per line as `value<TAB>description`, then `:files` or `:none`. zsh and fish show the
// descriptions, and bash keeps the part before the tab.
export function formatCompletions({ candidates, files }: Completions): string {
    const lines = candidates.map(({ value, description }) => `${value}\t${description.replaceAll(/\s+/g, ' ')}`)
    return `${[...lines, files ? ':files' : ':none'].join('\n')}\n`
}

const BASH = `# hog completion for bash. Load it from ~/.bashrc:
#   eval "$(hog completion bash)"
_hog_complete() {
    local out line files=0 cur=\${COMP_WORDS[COMP_CWORD]}
    COMPREPLY=()
    out=$("\${COMP_WORDS[0]}" ${COMPLETE_ARG} "\${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null) || return 0
    while IFS= read -r line; do
        case $line in
            :files) files=1 ;;
            :*) ;;
            *)
                line=\${line%%$'\\t'*}
                # Readline replaces only the text after the last word break, such as the = in --output=j.
                [[ $cur == *=* && $COMP_WORDBREAKS == *=* ]] && line=\${line#*=}
                COMPREPLY+=("$line")
                ;;
        esac
    done <<< "$out"
    if [[ \${#COMPREPLY[@]} -eq 0 && $files -eq 1 ]]; then
        compopt -o default 2>/dev/null && return 0
        # Bash 3.2, which macOS ships, has no compopt. One name per line keeps spaces in a name, and
        # -o filenames makes readline quote it.
        [[ $cur == = ]] && cur=
        while IFS= read -r line; do
            COMPREPLY+=("$line")
        done < <(compgen -f -- "$cur")
    fi
}
complete -o filenames -F _hog_complete hog
`

const ZSH = `#compdef hog
# hog completion for zsh. Save it as _hog in a folder on your fpath, or load it from ~/.zshrc after
# compinit:
#   eval "$(hog completion zsh)"
_hog() {
    local line files=0
    local -a candidates
    for line in "\${(@f)$("\${words[1]}" ${COMPLETE_ARG} "\${(@)words[2,CURRENT]}" 2>/dev/null)}"; do
        case $line in
            :files) files=1 ;;
            :*) ;;
            *) candidates+=("\${\${line%%$'\\t'*}//:/\\\\:}:\${line#*$'\\t'}") ;;
        esac
    done
    if (( \${#candidates} )); then
        _describe command candidates
    elif (( files )); then
        _files
    fi
}
if [[ "\${funcstack[1]}" == _hog ]]; then
    _hog "$@"
else
    compdef _hog hog
fi
`

const FISH = `# hog completion for fish. Save it as ~/.config/fish/completions/hog.fish, or load it from
# ~/.config/fish/config.fish:
#   hog completion fish | source
function __hog_complete
    set -l tokens (commandline -opc)
    set -l current (commandline -ct)
    set -l candidates
    set -l files 0
    for line in ($tokens[1] ${COMPLETE_ARG} $tokens[2..-1] "$current" 2>/dev/null)
        switch $line
            case ':files'
                set files 1
            case ':*'
            case '*'
                set -a candidates $line
        end
    end
    if test (count $candidates) -gt 0
        printf '%s\\n' $candidates
    else if test $files -eq 1
        __fish_complete_path "$current"
    end
end
complete -c hog -f -a '(__hog_complete)'
`

export const COMPLETION_SCRIPTS: Readonly<Record<Shell, string>> = { bash: BASH, zsh: ZSH, fish: FISH }
