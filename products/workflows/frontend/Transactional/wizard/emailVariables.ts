import type { EmailTemplate } from 'scenes/hog-functions/email-templater/types'

export const LIQUID_EXPRESSION = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}/g
const VARIABLE_REFERENCE = /\bvariables\.([A-Za-z_][A-Za-z0-9_]*)/g

export function variablesInEmail(
    email: Pick<EmailTemplate, 'subject' | 'html' | 'text' | 'preheader' | 'from' | 'replyTo'>
): string[] {
    const from = typeof email.from === 'object' && email.from ? email.from : {}
    const source = [from.name, from.email, email.replyTo, email.subject, email.preheader, email.html, email.text]
        .filter(Boolean)
        .join('\n')
    const expressions = source.match(LIQUID_EXPRESSION) ?? []
    return [
        ...new Set(
            expressions.flatMap((expression) => [...expression.matchAll(VARIABLE_REFERENCE)].map((match) => match[1]))
        ),
    ]
}

export function transactionalEditorGlobals(names: string[]): { variables: Record<string, string> } {
    return { variables: Object.fromEntries(names.map((name) => [name, ''])) }
}

export function cleanVariableName(name: string): string {
    return name
        .trim()
        .replace(/[^A-Za-z0-9_]/g, '_')
        .replace(/^(\d)/, '_$1')
}
