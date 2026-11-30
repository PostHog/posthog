import { longFlag, type Command, type CommandTree, type Group, type OptionSpec } from './command'
import { GLOBAL_OPTIONS } from './globals'

// The shell scripts call `hog __complete <words...>` on each Tab, so the suggestions always match the
// installed hog and a saved script never goes stale. `run()` answers it before anything else, so a
// Tab reads no config, checks for no update and sends no telemetry.
export const COMPLETE_ARG = '__complete'

export const SHELLS = ['bash', 'zsh', 'fish'] as const
type Shell = (typeof SHELLS)[number]

export interface Candidate {
    value: string
    description: string
}

export interface Completions {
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

function childOf(children: CommandTree, word: string): Node | undefined {
    if (Object.hasOwn(children, word)) {
        return children[word]
    }
    return Object.values(children).find((node) => node.kind === 'group' && node.aliases?.includes(word))
}

function startingWith(prefix: string, candidates: Candidate[]): Completions {
    return { candidates: candidates.filter(({ value }) => value.startsWith(prefix)), files: false }
}

// `words` are the words after `hog`, the last one being the word the cursor is on, often empty.
// `shortcuts` maps a top-level name, like `whoami`, to the command it runs, like `auth status`.
export function complete(
    tree: CommandTree,
    shortcuts: ReadonlyMap<string, { use: string; description: string }>,
    words: readonly string[]
): Completions {
    const current = words.at(-1) ?? ''
    let node: Node | undefined
    let positionals = 0
    let valueFor: OptionSpec | undefined
    const used = new Set<OptionSpec>()

    for (const word of words.slice(0, -1)) {
        if (valueFor) {
            valueFor = undefined
            continue
        }
        if (word.startsWith('-') && word !== '-') {
            const spec = word.includes('=') ? undefined : findOption(optionsOf(node), word)
            if (spec) {
                used.add(spec)
                valueFor = spec.type === 'string' ? spec : undefined
            }
            continue
        }
        if (node === undefined && (word === 'help' || shortcuts.has(word))) {
            for (const name of shortcuts.get(word)?.use.split(' ') ?? []) {
                node = childOf(node?.kind === 'group' ? node.commands : tree, name)
            }
            continue
        }
        const child = node === undefined || node.kind === 'group' ? childOf(node?.commands ?? tree, word) : undefined
        if (child) {
            node = child
        } else if (node === undefined || (node.kind === 'group' && !node.guide)) {
            return NONE
        } else {
            positionals += 1
        }
    }

    if (valueFor) {
        const choices = valueFor.type === 'string' ? valueFor.choices : undefined
        return choices
            ? startingWith(
                  current,
                  choices.map((value) => ({ value, description: '' }))
              )
            : { candidates: [], files: true }
    }
    if (current.startsWith('-')) {
        return startingWith(
            current,
            Object.entries(optionsOf(node))
                .filter(([, spec]) => !used.has(spec) || (spec.type === 'string' && spec.multiple === true))
                .map(([name, spec]) => ({ value: longFlag(name), description: spec.description }))
        )
    }
    if (node === undefined || (node.kind === 'group' && positionals === 0)) {
        const children = Object.entries(node?.commands ?? tree).map(([value, child]) => ({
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
    return arg.choices
        ? startingWith(
              current,
              arg.choices.map((value) => ({ value, description: '' }))
          )
        : { candidates: [], files: true }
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
    local out line files=0
    COMPREPLY=()
    out=$("\${COMP_WORDS[0]}" ${COMPLETE_ARG} "\${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null) || return 0
    while IFS= read -r line; do
        case $line in
            :files) files=1 ;;
            :*) ;;
            *) COMPREPLY+=("\${line%%$'\\t'*}") ;;
        esac
    done <<< "$out"
    if [[ \${#COMPREPLY[@]} -eq 0 && $files -eq 1 ]]; then
        compopt -o default 2>/dev/null || COMPREPLY=($(compgen -f -- "\${COMP_WORDS[COMP_CWORD]}"))
    fi
}
complete -F _hog_complete hog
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
