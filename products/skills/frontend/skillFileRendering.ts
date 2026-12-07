import { Language } from 'lib/components/CodeSnippet/CodeSnippet'

const LANGUAGE_BY_EXTENSION: Record<string, Language> = {
    py: Language.Python,
    js: Language.JavaScript,
    jsx: Language.JavaScript,
    mjs: Language.JavaScript,
    ts: Language.TypeScript,
    tsx: Language.TypeScript,
    sh: Language.Bash,
    bash: Language.Bash,
    zsh: Language.Bash,
    json: Language.JSON,
    yaml: Language.YAML,
    yml: Language.YAML,
    html: Language.HTML,
    xml: Language.XML,
    sql: Language.SQL,
    rb: Language.Ruby,
    go: Language.Go,
    java: Language.Java,
    kt: Language.Kotlin,
    swift: Language.Swift,
    php: Language.PHP,
    dart: Language.Dart,
    cs: Language.CSharp,
    m: Language.ObjectiveC,
    ex: Language.Elixir,
    exs: Language.Elixir,
    hcl: Language.HCL,
    tf: Language.HCL,
    groovy: Language.Groovy,
}

export function isMarkdownFile(path: string, contentType?: string): boolean {
    return contentType === 'text/markdown' || path.endsWith('.md')
}

export function getFileLanguage(path: string, contentType?: string): Language | null {
    const templateStripped = path.replace(/\.(template|tmpl|j2)$/i, '')
    const ext = templateStripped.toLowerCase().split('.').pop() ?? ''
    if (ext in LANGUAGE_BY_EXTENSION) {
        return LANGUAGE_BY_EXTENSION[ext]
    }
    if (contentType?.startsWith('application/json')) {
        return Language.JSON
    }
    if (contentType === 'text/x-python') {
        return Language.Python
    }
    if (contentType === 'text/x-shellscript') {
        return Language.Bash
    }
    return null
}

// Bundled markdown files can carry their own YAML frontmatter; mirror the backend regex so it
// renders as a tidy block rather than a run-on paragraph the markdown renderer makes of it.
const BUNDLED_FRONTMATTER_RE = /^---[^\n]*\n([\s\S]*?)\n---[^\n]*\n?([\s\S]*)$/

export function splitBundledFrontmatter(text: string): { frontmatter: string; body: string } {
    const match = text.match(BUNDLED_FRONTMATTER_RE)
    if (!match) {
        return { frontmatter: '', body: text }
    }
    return { frontmatter: match[1].replace(/\s+$/, ''), body: match[2] }
}
