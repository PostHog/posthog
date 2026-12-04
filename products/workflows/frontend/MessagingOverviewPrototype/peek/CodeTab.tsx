// PROTOTYPE (throwaway): how a code send is called, what it needs, and why some calls were rejected.
import { useState } from 'react'

import { IconWarning } from '@posthog/icons'
import { LemonSegmentedButton, LemonTag } from '@posthog/lemon-ui'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { Message, PYTHON_SNIPPET, nodeSnippet, payloadVariables, rejections, templateKey } from '../prototypeData'

export function CodeTab({ message }: { message: Message }): JSX.Element {
    const [lang, setLang] = useState<'node' | 'python'>('node')
    const variables = payloadVariables(message)
    const rejected = rejections(message)
    const python = PYTHON_SNIPPET.replace('"password-reset"', `"${templateKey(message)}"`)
    return (
        <div
            className="grid gap-6 @min-[56rem]/inspector:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"
            data-attr="messaging-code"
        >
            <section className="flex min-w-0 flex-col gap-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="m-0 text-sm font-semibold">Send it from your backend</h3>
                    <LemonSegmentedButton
                        size="xsmall"
                        value={lang}
                        onChange={setLang}
                        options={[
                            { value: 'node', label: 'Node' },
                            { value: 'python', label: 'Python' },
                        ]}
                    />
                </div>
                <div className="text-xs text-secondary">
                    Template key <code className="font-mono">{templateKey(message)}</code>. Call it when the trigger
                    happens in your app.
                </div>
                <CodeSnippet language={lang === 'node' ? Language.JavaScript : Language.Python} thing="snippet">
                    {lang === 'node' ? nodeSnippet(message) : python}
                </CodeSnippet>
                <h3 className="m-0 mt-2 text-sm font-semibold">Variables</h3>
                <table className="w-full overflow-hidden rounded-lg border text-sm">
                    <thead className="bg-surface-secondary text-left text-[11px] uppercase tracking-wide text-tertiary">
                        <tr>
                            <th className="px-3 py-2 font-semibold">Name</th>
                            <th className="px-3 py-2 font-semibold">Example</th>
                            <th className="px-3 py-2 font-semibold" />
                        </tr>
                    </thead>
                    <tbody>
                        {variables.map((v) => (
                            <tr key={v.name} className="border-t">
                                <td className="px-3 py-1.5 font-mono text-xs">{v.name}</td>
                                <td className="max-w-0 truncate px-3 py-1.5 font-mono text-xs text-secondary">
                                    {v.example}
                                </td>
                                <td className="px-3 py-1.5 text-right">
                                    <LemonTag size="small" type={v.required ? 'highlight' : 'muted'}>
                                        {v.required ? 'Required' : 'Optional'}
                                    </LemonTag>
                                </td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </section>
            <section className="flex flex-col gap-3" data-attr="messaging-rejections">
                <h3 className="m-0 text-sm font-semibold">Rejected calls</h3>
                <p className="m-0 text-xs text-secondary">
                    Calls we refused before sending, so nobody got an email. Each one comes back as an error from send.
                </p>
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {rejected.map((r) => (
                        <li key={r.reason} className="flex gap-3 rounded-lg border p-3">
                            <IconWarning className="mt-0.5 shrink-0 text-lg text-warning" />
                            <div className="min-w-0 flex-1">
                                <div className="flex items-baseline justify-between gap-2">
                                    <span className="text-sm font-medium">{r.reason}</span>
                                    <span className="text-sm font-semibold tabular-nums">{r.count}</span>
                                </div>
                                <div className="text-xs text-secondary">{r.fix}</div>
                            </div>
                        </li>
                    ))}
                </ul>
            </section>
        </div>
    )
}
